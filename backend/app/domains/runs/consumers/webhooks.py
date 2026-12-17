"""Turning a verified GitHub App delivery into an ingest upload.

The github function checked the signature and queued a compact message. This
consumer does what the Actions workflow used to do on a runner: it resolves the
commit, works out the changed paths, fetches the repository at that commit through
the App's installation token and writes the same ingest record and the same
`ingest/<upload id>.tar.gz` object. From there the existing ingest consumer starts
the runs and the existing reporting posts the checks, so nothing downstream can
tell a webhook upload from a workflow one.

A pull request only plans on the workspaces whose tracked branch, or the
repository's default branch when none is set, is the pull request's base branch,
as HCP Terraform does, so a pull request into `staging` never plans a workspace
tracking `main`.

A delivery no bound workspace would run on never fetches anything. A push to a
branch that some bound workspace tracks, and every pull request, has its record
written and is reported straight away as "No runs needed". A push to a branch no
bound workspace tracks posts no check at all, as HCP Terraform does, since the pull
request delivery owns the aggregate on a pull request's head commit.

A pull request is planned against GitHub's merge commit, exactly as the workflow's
`refs/pull/<n>/merge` checkout was. GitHub computes that commit after the event, so
the pull request is read until its merge state settles; a request whose head has
moved on is left to the newer delivery, and one that cannot merge is dropped.

A workspace that plans every pull request (`pr_plans_ignore_triggers`) may carry a
required check, so a pull request delivery it would plan is never dropped silently.
One that cannot merge, whose archive the repack refuses, or that fails its last
receive before the dead letter queue gets a failing check on its head for each such
workspace, and a failing aggregate, rather than leaving the check "expected".

A pull request whose base branch no bound workspace plans, but which is the branch
of another open pull request, is a stacked pull request. It plans on the branch its
whole stack targets, recorded on the upload as `plan_base`: the native stack's base
GitHub sends as `stack_base` when a bound workspace plans that branch, otherwise the
end of its base chain, walked through the open pull requests below it up to
`MAX_STACK_DEPTH`, when a bound workspace plans that end. What it plans is still its
own merge commit, its head merged into its own base, which already carries the pull
requests below it, with its own changed paths, reported on its own head. A chain
that ends nowhere planned, runs too deep or loops, or cannot be read is recorded on
the upload instead, so reporting concludes its aggregate neutral, naming the chain,
rather than a green "No runs needed" that reads like a passed plan.

A pull request moved to another base branch is planned again like a new push to it,
and every bound workspace the new base no longer plans has its check on the head
replaced by a neutral one saying so, so no result planned against the old base is
left standing.

A re-run of one of the App's checks arrives as a pull request message naming the
check. It plans the head again on a fresh upload, scoped to one workspace when a
workspace check was re-run, and the older plans of that head are superseded the way a
new commit supersedes them. A head the pull request has moved past is not planned:
the re-run check concludes neutral, naming the new head.

The upload id is derived from the delivery id, so a redelivered message lands on
the same record and the same key, and one already written is not written again.
"""

from __future__ import annotations

import hashlib
import io
import logging
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError
from webbpulse.dynamodb import ConditionFailed
from webbpulse.integrations.github import CheckRunOutput, GitHubError, PullRequest

from app.common.composition.settings import Settings, get_settings
from app.common.db import repositories
from app.common.github import repack as shared_repack
from app.common.github.archive import TarballUnavailableError, download_tarball
from app.common.github.repack import ArchiveRejectedError
from app.common.github.webhooks import PUSH, WEBHOOK_KIND, parse_message
from app.common.workspaces import vcs as workspace_vcs
from app.domains.runs import reporting
from app.domains.runs.vcs import (
    INGEST_CONTENT_TYPE,
    PULL_REQUEST_EVENT,
    RECORD_TTL,
    UPLOAD_ID_PREFIX,
    crockford,
    ingest_key,
)

from . import ingest

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

_log = logging.getLogger(__name__)

KIND: Final = WEBHOOK_KIND

MAX_TARBALL_BYTES: Final = 200_000_000
"""The largest repository archive fetched, so the download and the repack both fit
in the function's temporary storage."""

MAX_RECEIVES: Final = 5
"""The webhooks queue's `max_receive_count` in `terraform/github_webhooks.tf`: a delivery
that fails this receive parks on the dead letter queue."""

UNMERGEABLE_REASON: Final = "The pull request cannot merge into its base branch, so there is no merge commit to plan."
REJECTED_REASON: Final = "The repository archive was refused before planning: {reason}"
EXHAUSTED_REASON: Final = "The delivery failed on every attempt ({error}) and was set aside without a plan."

MERGEABLE_ATTEMPTS: Final = 4
MERGEABLE_WAIT_SECONDS: Final = 2.0

MAX_STACK_DEPTH: Final = 10
"""How many open pull requests below one the base chain walk follows before giving up."""

RESERVED_PARTS: Final = frozenset({".webbpulse"})
"""Top level directories the repack writes itself, so a repository's own are left out."""

BASE_CHANGED_OUTPUT: Final = CheckRunOutput(
    title="Base branch changed",
    summary=(
        "The pull request moved to a base branch this workspace does not plan, "
        "so the result planned against the old base no longer applies."
    ),
)
"""What a workspace's check says once the pull request's new base no longer plans it."""

MOVED_ON_TITLE: Final = "Pull request has moved on"
"""What a re-run check says when its commit is no longer the pull request's head."""

sleep: Callable[[float], None] = time.sleep
"""How the merge state wait pauses. The seam the tests replace."""


class MergeStatePendingError(Exception):
    """GitHub has not computed the pull request's merge commit yet, so the message is retried."""


class UnmergeableError(Exception):
    """The pull request conflicts with its base, so GitHub has no merge commit to plan."""


def upload_id_for(delivery: str) -> str:
    """The upload id one delivery gets, the same on every redelivery of the message."""
    return UPLOAD_ID_PREFIX + crockford(hashlib.sha256(f"webhook:{delivery}".encode()).digest())


def _record(upload_id: str, message: Mapping[str, Any], resolved: Mapping[str, Any]) -> dict[str, Any]:
    """The ingest record one delivery writes, shaped like the workflow's."""
    now = datetime.now(UTC)
    received = int(message.get("received_at_ms") or now.timestamp() * 1000)
    item: dict[str, Any] = {
        "upload_id": upload_id,
        "key": ingest_key(upload_id),
        "source": "webhook",
        "delivery": str(message["delivery"]),
        "repo": str(message["repo"]),
        "repository_id": str(message["repository_id"]),
        "repository_owner": str(message["repo"]).split("/", 1)[0],
        "event": str(message["event"]),
        "ref": str(message["ref"]),
        "sha": str(resolved["sha"]),
        "actor": str(message["actor"]),
        "installation_id": int(message["installation_id"]),
        "size_bytes": 0,
        "created_at": datetime.fromtimestamp(received / 1000, UTC).isoformat(),
        "created_at_ms": received,
        "expires_at": int((now + RECORD_TTL).timestamp()),
    }
    if message["event"] == PUSH:
        item["branch"] = str(message["branch"])
    else:
        item["pr_number"] = int(message["pr_number"])
        item["head_sha"] = str(resolved["head_sha"])
        for field in ("base_sha", "base_branch", "default_branch", "rerun_check", "rerun_workspace"):
            if message.get(field):
                item[field] = str(message[field])
    return item


def _settled_pull(reader: reporting.GitHubReader, message: Mapping[str, Any]) -> PullRequest | None:
    """The pull request once its merge state has settled, or `None` when this delivery is moot.

    Raises:
        MergeStatePendingError: GitHub is still computing the merge commit.
        UnmergeableError: The pull request conflicts with its base.
    """
    number = int(message["pr_number"])
    for attempt in range(MERGEABLE_ATTEMPTS):
        pull = reader.client.get_pull_request(reader.repository, number, installation_id=reader.installation)
        if pull.head_sha != str(message["head_sha"]):
            return None
        if (pull.state or "open") != "open":
            return None
        if pull.mergeable is False:
            msg = f"pull request {number} cannot merge"
            raise UnmergeableError(msg)
        if pull.mergeable is True and pull.merge_commit_sha:
            return pull
        if attempt + 1 < MERGEABLE_ATTEMPTS:
            sleep(MERGEABLE_WAIT_SECONDS)
    msg = f"pull request {number} has no merge commit yet"
    raise MergeStatePendingError(msg)


def _pull_paths(reader: reporting.GitHubReader, number: int) -> list[str] | None:
    """The paths a pull request changes, or `None` for every path once the listing is capped."""
    files = reader.client.list_pull_request_files(
        reader.repository, number, max_pages=reporting.MAX_PAGES, installation_id=reader.installation
    )
    if len(files) >= reporting.PAGE_SIZE * reporting.MAX_PAGES:
        return None
    paths: set[str] = set()
    for item in files:
        paths.add(item.filename)
        if item.previous_filename:
            paths.add(item.previous_filename)
    return sorted(path for path in paths if path)


def resolve(reader: reporting.GitHubReader, message: Mapping[str, Any]) -> dict[str, Any] | None:
    """The commit to plan, the head it reports on and the changed paths, or `None` to drop the delivery.

    Raises:
        MergeStatePendingError: GitHub is still computing the pull request's merge commit.
        UnmergeableError: The pull request conflicts with its base.
    """
    if message["event"] == PUSH:
        return {"sha": str(message["sha"]), "head_sha": None, "paths": message.get("paths")}
    pull = _settled_pull(reader, message)
    if pull is None:
        return None
    return {
        "sha": str(pull.merge_commit_sha),
        "head_sha": str(message["head_sha"]),
        "paths": _pull_paths(reader, int(message["pr_number"])),
    }


def _runs_on(workspace: Mapping[str, Any], upload: Mapping[str, Any], paths: list[str] | None) -> bool:
    """Whether a bound workspace would run on this upload, by the ingest consumer's own rules."""
    return ingest._eligible(workspace, upload) and ingest.triggered(  # noqa: SLF001
        workspace, upload, paths
    )


def _matched(workspaces: Iterable[Mapping[str, Any]], upload: Mapping[str, Any], paths: list[str] | None) -> bool:
    """Whether any bound workspace would run on this upload, by the ingest consumer's own rules."""
    return any(_runs_on(workspace, upload, paths) for workspace in workspaces)


def _plans_into(workspaces: Iterable[Mapping[str, Any]], upload: Mapping[str, Any], branch: str) -> bool:
    """Whether any bound workspace plans a pull request into `branch`, by the ingest consumer's own rules."""
    retargeted = {**upload, "plan_base": branch}
    return any(
        ingest._eligible(workspace, retargeted)  # noqa: SLF001
        for workspace in workspaces
    )


def _open_pull_with_head(reader: reporting.GitHubReader, branch: str) -> PullRequest | None:
    """The open pull request whose head is `branch` in the reader's repository, or `None` when there is none.

    The branch's tip commit belongs to that pull request, so the pull requests GitHub
    lists for the tip are searched for an open one headed by the branch.

    Raises:
        GitHubError: GitHub refused a read.
        ValueError: The branch is not a name GitHub can be asked about.
    """
    tip = reader.client.get_commit(reader.repository, branch, installation_id=reader.installation)
    listed = reader.client.list_commit_pull_requests(
        reader.repository, tip.sha, max_pages=1, installation_id=reader.installation
    )
    return next((pull for pull in listed if pull.state == "open" and pull.head_ref == branch), None)


def stack_below(
    reader: reporting.GitHubReader, workspaces: Iterable[Mapping[str, Any]], upload: Mapping[str, Any]
) -> reporting.PullRequestStack | None:
    """The base chain of a pull request no bound workspace plans, or `None` when it is not stacked.

    From the pull request's base branch, each branch that is an open pull request's
    head is followed to that pull request's base, until a branch some bound workspace
    plans, a branch no open pull request is headed by, `MAX_STACK_DEPTH` hops or a
    loop. A GitHub refusal ends the walk as unreadable rather than as not stacked, so
    a stack is never reported as needing no runs because a read failed.

    Args:
        reader: The App reader on the pull request's repository.
        workspaces: The workspaces bound to the repository.
        upload: The pull request's ingest record, naming its number and base branch.

    Returns:
        The chain, or `None` for a push, an unbound repository, a base some workspace
        plans, or a base that is no open pull request's branch.
    """
    bound = list(workspaces)
    branch = str(upload.get("base_branch") or "")
    if upload.get("event") != PULL_REQUEST_EVENT or not bound or not branch or _plans_into(bound, upload, branch):
        return None
    below: list[reporting.StackLink] = []
    seen = {int(upload["pr_number"])}
    for _ in range(MAX_STACK_DEPTH):
        try:
            pull = _open_pull_with_head(reader, branch)
        except (GitHubError, ValueError) as error:
            _log.warning(
                "Could not read a pull request's base chain.",
                extra={"event": "runs.webhook.stack_unreadable", "branch": branch, "error_type": type(error).__name__},
            )
            return {"below": below, "ends_at": branch, "outcome": "unreadable"}
        if pull is None:
            return {"below": below, "ends_at": branch, "outcome": "untracked"} if below else None
        if pull.number in seen:
            return {"below": below, "ends_at": branch, "outcome": "too_deep"}
        seen.add(pull.number)
        below.append({"number": pull.number, "branch": branch})
        branch = pull.base_ref
        if _plans_into(bound, upload, branch):
            return {"below": below, "ends_at": branch, "outcome": "tracked"}
    return {"below": below, "ends_at": branch, "outcome": "too_deep"}


def plan_on_stack(
    reader: reporting.GitHubReader,
    workspaces: Iterable[Mapping[str, Any]],
    upload: dict[str, Any],
    stack_base: str | None,
) -> None:
    """Point a stacked pull request's upload at the branch its stack targets, or record why it cannot plan.

    A native stack's base wins when a bound workspace plans it, and costs no read.
    Otherwise the base chain is walked: one ending at a branch a bound workspace plans
    sets `plan_base` to it, and any other ending is recorded as `stack` for the neutral
    aggregate. A pull request whose own base some workspace plans is left alone.

    Args:
        reader: The App reader on the pull request's repository.
        workspaces: The workspaces bound to the repository.
        upload: The pull request's ingest record, updated in place.
        stack_base: The branch GitHub says the pull request's native stack targets, if any.
    """
    bound = list(workspaces)
    if upload.get("event") != PULL_REQUEST_EVENT:
        return
    base = str(upload.get("base_branch") or "")
    if stack_base and stack_base != base and _plans_into(bound, upload, stack_base):
        upload["plan_base"] = stack_base
        return
    stack = stack_below(reader, bound, upload)
    if stack is None:
        return
    if stack["outcome"] == "tracked":
        upload["plan_base"] = stack["ends_at"]
        return
    upload["stack"] = stack


def retire_old_base_plans(
    workspaces: Iterable[Mapping[str, Any]],
    upload: Mapping[str, Any],
    paths: list[str] | None,
    *,
    settings: Settings,
) -> list[str]:
    """Retire the pull request's plans on every bound workspace its new base no longer plans.

    A plan the old base started would otherwise finish later and post its check and an
    aggregate built from the old base's runs onto the head, over what the new base reports.

    Args:
        workspaces: The workspaces bound to the repository.
        upload: The pull request's ingest record, naming its new base and its head.
        paths: The paths the pull request changes, or `None` for every path.
        settings: The environment's settings.

    Returns:
        The ids of the runs retired.
    """
    retired: list[str] = []
    for workspace in workspaces:
        if not _runs_on(workspace, upload, paths):
            retired.extend(ingest.retire_base_plans(str(workspace["workspace_id"]), upload, settings=settings))
    return retired


def retire_unplanned(
    reader: reporting.GitHubReader,
    workspaces: Iterable[Mapping[str, Any]],
    upload: Mapping[str, Any],
    paths: list[str] | None,
) -> list[str]:
    """Conclude neutral the check of every bound workspace a pull request's new base no longer plans.

    GitHub never reopens a completed check run, so a new completed check of the same
    name carries the neutral conclusion and the old one is retired to point at it, as
    reporting does. A workspace with no check on the head has nothing to retire.
    Best effort: a GitHub refusal is logged and the delivery still plans.

    Args:
        reader: The App reader on the pull request's repository.
        workspaces: The workspaces bound to the repository.
        upload: The pull request's ingest record, naming its new base and its head.
        paths: The paths the pull request changes, or `None` for every path.

    Returns:
        The names of the checks concluded neutral.
    """
    head = str(upload["head_sha"])
    retired: list[str] = []
    for workspace in workspaces:
        if _runs_on(workspace, upload, paths):
            continue
        name = f"{reporting.CHECK_NAME}/{workspace.get('name', workspace['workspace_id'])}"
        try:
            existing = reporting.find_check_run(reader, head, name, None)
            if existing is None:
                continue
            reader.client.create_check_run(
                reader.repository,
                name=name,
                head_sha=head,
                status="completed",
                conclusion="neutral",
                output=BASE_CHANGED_OUTPUT,
                installation_id=reader.installation,
            )
        except GitHubError as error:
            _log.warning(
                "Could not retire a check the new base no longer plans.",
                extra={"event": "runs.webhook.retire_failed", "check_name": name, "error_type": type(error).__name__},
            )
            continue
        reporting.retire_check_run(reader, existing[0])
        retired.append(name)
    return retired


def report_moved_on(reader: reporting.GitHubReader, message: Mapping[str, Any]) -> bool:
    """Conclude a re-run check neutral when its commit is no longer the open pull request's head.

    GitHub never reopens a completed check run, so a new completed check of the same
    name carries the neutral conclusion and the one re-run is retired to point at it.
    A closed pull request, or one whose head is still the commit, is left alone.

    Args:
        reader: The App reader on the pull request's repository.
        message: The parsed re-run delivery, naming the check and the commit it ran on.

    Returns:
        True when the check was concluded neutral.

    Raises:
        GitHubError: GitHub refused a read or a write, so SQS retries.
    """
    head = str(message["head_sha"])
    name = str(message["rerun_check"])
    pull = reader.client.get_pull_request(
        reader.repository, int(message["pr_number"]), installation_id=reader.installation
    )
    if (pull.state or "open") != "open" or pull.head_sha == head:
        return False
    existing = reporting.find_check_run(reader, head, name, None)
    reader.client.create_check_run(
        reader.repository,
        name=name,
        head_sha=head,
        status="completed",
        conclusion="neutral",
        output=CheckRunOutput(
            title=MOVED_ON_TITLE,
            summary=(
                f"Pull request #{message['pr_number']} has moved on to {pull.head_sha[:7]}, "
                f"so {head[:7]} is not planned again. Its checks on the new head are the ones that count."
            ),
        ),
        installation_id=reader.installation,
    )
    if existing is not None:
        reporting.retire_check_run(reader, existing[0])
    return True


def _pull_request_upload(upload_id: str, message: Mapping[str, Any]) -> dict[str, Any]:
    """The upload a pull request delivery names before any commit is resolved, reporting on its head."""
    upload: dict[str, Any] = {
        "upload_id": upload_id,
        "repo": str(message["repo"]),
        "repository_id": str(message["repository_id"]),
        "event": str(message["event"]),
        "pr_number": int(message["pr_number"]),
        "head_sha": str(message["head_sha"]),
    }
    for field in ("base_branch", "default_branch"):
        if message.get(field):
            upload[field] = str(message[field])
    if message.get("stack_base"):
        upload["plan_base"] = str(message["stack_base"])
    return upload


def report_dropped(upload_id: str, message: Mapping[str, Any], reason: str, *, settings: Settings) -> list[str]:
    """Fail the checks of every workspace that plans every pull request on a delivery that will not plan.

    A push is never reported, since the flag only covers pull requests, and a
    pull request no such workspace would plan posts nothing, as before.

    Args:
        upload_id: The delivery's upload id.
        message: The parsed delivery.
        reason: Why the delivery will not be planned, shown on each failing check.
        settings: The environment.

    Returns:
        The names of the workspaces reported.
    """
    if message["event"] == PUSH:
        return []
    upload = _pull_request_upload(upload_id, message)
    bound = workspace_vcs.bound_workspaces(str(message["repo"]), str(message["repository_id"]), settings=settings)
    flagged = [workspace for workspace in bound if ingest.plans_every_pull_request(workspace, upload)]
    if not flagged:
        return []
    skipped = [
        {
            "workspace_id": str(workspace["workspace_id"]),
            "workspace_name": str(workspace.get("name") or workspace["workspace_id"]),
            "reason": reason,
        }
        for workspace in flagged
    ]
    reporting.report_dropped(upload, skipped, settings=settings)
    names = [item["workspace_name"] for item in skipped]
    _log.warning(
        "Failed the checks of a pull request delivery that will not plan.",
        extra={
            "event": "runs.webhook.dropped_reported",
            "upload_id": upload_id,
            "delivery": message["delivery"],
            "workspaces": names,
        },
    )
    return names


def final_receive(record: Mapping[str, Any]) -> bool:
    """Whether this is the queue's last receive of the record before the dead letter queue.

    A record with no receive count, as a direct call sends, is never the last.
    """
    attributes = record.get("attributes")
    if not isinstance(attributes, Mapping):
        return False
    try:
        count = int(str(attributes.get("ApproximateReceiveCount", "0")))
    except ValueError:
        return False
    return count >= MAX_RECEIVES


def _tracked(workspaces: Iterable[Mapping[str, Any]], branch: str) -> bool:
    """Whether any bound workspace tracks `branch`."""
    return any(str(workspace.get("tracked_branch") or "") == branch for workspace in workspaces if branch)


def repack(source: Path, target: Path, paths: list[str] | None) -> None:
    """Rewrite GitHub's archive into the layout the runner unpacks.

    The top level `owner-repo-sha/` directory is stripped so the configuration sits
    at the root, links are left out since the runner refuses them, and
    `.webbpulse/changed-paths.txt` is added, `*` meaning every path. The member
    count and unpacked size limits are the registry's.

    Raises:
        ArchiveRejectedError: A path escapes the root or a limit is passed.
    """
    listing = ("*\n" if paths is None else "".join(f"{path}\n" for path in paths)).encode()
    shared_repack.repack(
        source,
        target,
        reserved=RESERVED_PARTS,
        prelude=[
            (shared_repack.entry(".webbpulse", directory=True), None),
            (shared_repack.entry(ingest.CHANGED_PATHS_MEMBER, size=len(listing)), io.BytesIO(listing)),
        ],
    )


def _s3(settings: Settings) -> S3Client:
    """An S3 client. Imported late so nothing connects at import."""
    return boto3.client("s3", region_name=settings.AWS_REGION_NAME or None, endpoint_url=settings.s3_endpoint_url)


def _object_exists(key: str, settings: Settings) -> bool:
    """Whether the ingest object is already in the artifacts bucket."""
    try:
        _s3(settings).head_object(Bucket=settings.ARTIFACTS_BUCKET, Key=key)
    except ClientError:
        return False
    return True


def _put_record(item: Mapping[str, Any], settings: Settings) -> bool:
    """Write the ingest record once. Returns False when an earlier delivery already did."""
    try:
        repositories.vcs_uploads(settings).put(dict(item), condition=Attr("upload_id").not_exists())
    except ConditionFailed:
        return False
    return True


def _ingest(reader: reporting.GitHubReader, item: dict[str, Any], paths: list[str] | None, settings: Settings) -> None:
    """Fetch, repack and upload the configuration, then write the record the ingest consumer reads.

    The record goes in before the object, since the object's arrival is what starts
    the ingest consumer and it reads the record by the upload id in the key.
    """
    with tempfile.TemporaryDirectory() as scratch:
        downloaded = Path(scratch) / "github.tar.gz"
        packed = Path(scratch) / "configuration.tar.gz"
        download_tarball(
            reader.client,
            installation_id=reader.installation,
            repository=reader.repository,
            ref=str(item["sha"]),
            target=downloaded,
            max_bytes=MAX_TARBALL_BYTES,
        )
        repack(downloaded, packed, paths)
        downloaded.unlink()
        item["size_bytes"] = packed.stat().st_size
        uploads = repositories.vcs_uploads(settings)
        if not _put_record(item, settings):
            uploads.update(
                {"upload_id": item["upload_id"]},
                update_expression="SET size_bytes = :size",
                expression_values={":size": item["size_bytes"]},
            )
        _s3(settings).upload_file(
            str(packed),
            settings.ARTIFACTS_BUCKET,
            str(item["key"]),
            ExtraArgs={"ContentType": INGEST_CONTENT_TYPE},
        )


def _bound_workspaces(message: Mapping[str, Any], settings: Settings) -> list[dict[str, Any]]:
    """The workspaces bound to the delivery's repository, recording its id on any that lack it."""
    bound = workspace_vcs.bound_workspaces(str(message["repo"]), str(message["repository_id"]), settings=settings)
    for workspace in bound:
        if workspace.get("vcs_repository_id") is None:
            workspace_vcs.record_repository_id(
                str(workspace["workspace_id"]), str(message["repository_id"]), settings=settings
            )
    return bound


def handle_record(record: Mapping[str, Any], *, settings: Settings | None = None) -> str | None:
    """Ingest one queued delivery. Returns the upload id, or `None` when it was dropped.

    On the queue's last receive a failure first fails the checks of every workspace
    that plans every pull request, then raises so the delivery still parks on the
    dead letter queue.

    Raises:
        MalformedDeliveryError: The body is not a usable `github_webhook` message.
        MergeStatePendingError: A pull request's merge commit is not ready, so SQS retries.
        TarballUnavailableError: The archive could not be fetched, so SQS retries.
        GitHubError: GitHub failed a read, so SQS retries.
    """
    resolved_settings = settings or get_settings()
    message = parse_message(record)
    upload_id = upload_id_for(str(message["delivery"]))
    try:
        return _handle(message, upload_id, resolved_settings)
    except Exception as error:
        if final_receive(record):
            report_dropped(
                upload_id, message, EXHAUSTED_REASON.format(error=type(error).__name__), settings=resolved_settings
            )
        raise


def _handle(message: Mapping[str, Any], upload_id: str, resolved_settings: Settings) -> str | None:  # noqa: PLR0911, C901
    """Ingest one parsed delivery. Returns the upload id, or `None` when it was dropped.

    Raises:
        MergeStatePendingError: A pull request's merge commit is not ready, so SQS retries.
        TarballUnavailableError: The archive could not be fetched, so SQS retries.
        GitHubError: GitHub failed a read, so SQS retries.
    """
    extra: dict[str, Any] = {"upload_id": upload_id, "delivery": message["delivery"], "repository": message["repo"]}
    existing = repositories.vcs_uploads(resolved_settings).get({"upload_id": upload_id}, consistent=True)
    if existing is not None and (
        existing.get("report_only") or _object_exists(ingest_key(upload_id), resolved_settings)
    ):
        _log.info("Skipped a delivery already ingested.", extra={"event": "runs.webhook.duplicate", **extra})
        return upload_id
    with reporting.app_reader(str(message["repo"]), resolved_settings) as reader:
        if reader is None:
            _log.warning("No GitHub App to fetch a delivery through.", extra={"event": "runs.webhook.no_app", **extra})
            return None
        try:
            resolved = resolve(reader, message)
        except UnmergeableError:
            report_dropped(upload_id, message, UNMERGEABLE_REASON, settings=resolved_settings)
            _log.info("Dropped a pull request that cannot merge.", extra={"event": "runs.webhook.unmergeable", **extra})
            return None
        if resolved is None:
            if message.get("rerun_check") and report_moved_on(reader, message):
                _log.info(
                    "Refused a re-run of a commit the pull request has moved past.",
                    extra={"event": "runs.webhook.rerun_moved_on", "check_name": message["rerun_check"], **extra},
                )
                return None
            _log.info("Dropped a delivery GitHub has moved past.", extra={"event": "runs.webhook.moot", **extra})
            return None
        item = _record(upload_id, message, resolved)
        bound = _bound_workspaces(message, resolved_settings)
        plan_on_stack(reader, bound, item, str(message.get("stack_base") or "") or None)
        if message.get("base_changed"):
            cancelled = retire_old_base_plans(bound, item, resolved["paths"], settings=resolved_settings)
            retired = retire_unplanned(reader, bound, item, resolved["paths"])
            _log.info(
                "Re-planned a pull request moved to another base branch.",
                extra={"event": "runs.webhook.base_changed", "retired": retired, "runs": cancelled, **extra},
            )
        if message["event"] == PUSH and not _tracked(bound, str(message["branch"])):
            _log.info(
                "Dropped a push to a branch no workspace tracks.", extra={"event": "runs.webhook.untracked", **extra}
            )
            return None
        if item.get("rerun_workspace") and not _matched(bound, item, resolved["paths"]):
            _log.info(
                "Dropped a re-run of a workspace the pull request no longer plans.",
                extra={"event": "runs.webhook.rerun_unmatched", "workspace": item["rerun_workspace"], **extra},
            )
            return None
        if not _matched(bound, item, resolved["paths"]):
            item["report_only"] = True
            if _put_record(item, resolved_settings):
                reporting.report_upload(item, [], settings=resolved_settings)
            _log.info("No bound workspace runs on a delivery.", extra={"event": "runs.webhook.no_match", **extra})
            return upload_id
        try:
            _ingest(reader, item, resolved["paths"], resolved_settings)
        except ArchiveRejectedError as error:
            report_dropped(upload_id, message, REJECTED_REASON.format(reason=error), settings=resolved_settings)
            _log.warning(
                "Dropped a delivery whose archive the repack refused.",
                extra={"event": "runs.webhook.rejected", "reason": str(error), **extra},
            )
            return None
    _log.info(
        "Ingested a delivery.",
        extra={"event": "runs.webhook.ingested", "vcs_event": message["event"], "size": item["size_bytes"], **extra},
    )
    return upload_id


__all__ = [
    "BASE_CHANGED_OUTPUT",
    "KIND",
    "MAX_RECEIVES",
    "MAX_STACK_DEPTH",
    "MAX_TARBALL_BYTES",
    "MOVED_ON_TITLE",
    "ArchiveRejectedError",
    "MergeStatePendingError",
    "TarballUnavailableError",
    "UnmergeableError",
    "final_receive",
    "handle_record",
    "plan_on_stack",
    "repack",
    "report_dropped",
    "report_moved_on",
    "resolve",
    "retire_old_base_plans",
    "retire_unplanned",
    "stack_below",
    "upload_id_for",
]
