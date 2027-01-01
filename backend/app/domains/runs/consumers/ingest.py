"""The ingest consumer: turns an uploaded tarball into runs on the bound workspaces.

An EventBridge rule on the artifacts bucket's `Object Created` events under
`ingest/` stamps `config_ingested` on the message. The object key names an upload
id, and everything this consumer trusts about the upload, the repository, the
event, the branch, the pull request and the commit, comes from the ingest record
the webhook consumer wrote under that id from a signed GitHub App delivery. Nothing
is read from the object's metadata, and a key with no record is dropped.

Delivery is at least once, and a rewritten object fires again, so one key can fire
twice. Every id this writes is derived from the upload id and the workspace id,
so a redelivery finds its own config version and its own run already there and
does nothing new.

Every upload that reaches the workspaces is reported to GitHub, so the aggregate
`webbpulse-terraform` check can be required. Runs report themselves through the
runs table's stream. An upload that starts none, because no workspace matched or
every matched one was skipped for its configuration, is reported from here, and a
skip is also written onto each run the upload did start so the aggregate keeps
failing.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import logging
import re
import tarfile
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

import boto3
from boto3.dynamodb.conditions import Attr, Key
from webbpulse.dynamodb import ConditionFailed
from webbpulse.pagination import iter_all

from app.common import provenance
from app.common.composition.settings import Settings, get_settings
from app.common.db import repositories
from app.common.db.tables import RUNS_BY_WORKSPACE_INDEX
from app.common.workspaces import readme as workspace_readme
from app.common.workspaces import reads as workspace_reads
from app.common.workspaces import vcs as workspace_vcs
from app.domains.runs import reporting, service
from app.domains.runs.vcs import PULL_REQUEST_EVENT, PUSH_EVENT, UPLOAD_ID_PATTERN, crockford

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

_log = logging.getLogger(__name__)

INGEST_KIND = "config_ingested"
"""The `kind` the EventBridge rule's input transformer stamps on the message."""

CHANGED_PATHS_MEMBER = ".webbpulse/changed-paths.txt"
"""Where the paths the commit changed are written, one per line. A `*`
line, or no such file, means every path."""

MAX_CHANGED_PATHS_BYTES = 5_000_000
EVERYTHING = "*"

_INGEST_KEY = re.compile(rf"^ingest/(?P<upload_id>{UPLOAD_ID_PATTERN})\.tar\.gz$")

SOURCE_PUSH = "vcs_push"
SOURCE_PR = "vcs_pr"

RUN_ROLE_ARN = re.compile(r"^arn:aws[\w-]*:iam::\d{12}:role/[\w+=,.@/-]+$")
NO_RUN_ROLE_REASON = "The workspace has no run role, so the runner has nothing to assume."
BAD_RUN_ROLE_REASON = "The workspace's run role is not an IAM role ARN, so the runner cannot assume it."

SUPERSEDE_CANCEL_STATUSES = frozenset({"pending"})
SUPERSEDE_DISCARD_STATUSES = frozenset({"planned", "awaiting_confirmation"})
SUPERSEDE_PLAN_CANCEL_STATUSES = frozenset({"pending", "planning"})
"""A pull request plan an outdated commit started is cancelled while queued or planning,
as HCP Terraform cancels plan only runs triggered by outdated commits."""


class MalformedIngestError(Exception):
    """The message body is not an object created event this consumer can read."""


def parse_body(record: Mapping[str, Any]) -> tuple[str, str, int]:
    """The bucket, key and size one queue record carries.

    Raises:
        MalformedIngestError: The body is not JSON, not a `config_ingested`, or lacks a
            bucket, key or size, so it parks on the dead letter queue.
    """
    raw = record.get("body")
    if not isinstance(raw, str) or not raw.strip():
        msg = "The record carries no body."
        raise MalformedIngestError(msg)
    try:
        body = json.loads(raw)
    except ValueError as error:
        msg = "The body is not JSON."
        raise MalformedIngestError(msg) from error
    if not isinstance(body, Mapping):
        msg = "The body is not a JSON object."
        raise MalformedIngestError(msg)
    kind = str(body.get("kind", ""))
    if kind != INGEST_KIND:
        msg = f"The body is a {kind or 'kindless'} message, not a {INGEST_KIND}."
        raise MalformedIngestError(msg)
    bucket = body.get("bucket")
    key = body.get("key")
    size = body.get("size")
    if not isinstance(bucket, str) or not isinstance(key, str) or not isinstance(size, int):
        msg = "The body lacks a bucket, a key or a size."
        raise MalformedIngestError(msg)
    return bucket, key, size


def upload_millis(upload: Mapping[str, Any]) -> int:
    """When the upload was recorded, in epoch milliseconds."""
    if upload.get("created_at_ms") is not None:
        return int(upload["created_at_ms"])
    return int(datetime.fromisoformat(str(upload["created_at"])).timestamp() * 1000)


def deterministic_id(prefix: str, millis: int, seed: str) -> str:
    """A ULID shaped id whose time is the upload's and whose rest is derived from `seed`.

    The same upload and workspace always get the same id, which is what makes a
    redelivery idempotent, and ids still sort by upload time, which is what the
    supersede check compares.
    """
    millis &= (1 << 48) - 1
    randomness = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:10], "big")
    value = (millis << 80) | randomness
    return prefix + crockford((value << 6).to_bytes(17, "big"))


def _s3(settings: Settings) -> S3Client:
    """An S3 client. Imported late so nothing connects at import."""
    return boto3.client("s3", region_name=settings.AWS_REGION_NAME or None, endpoint_url=settings.s3_endpoint_url)


def read_changed_paths(bucket: str, key: str, *, settings: Settings) -> list[str] | None:
    """The changed paths the tarball's `.webbpulse/changed-paths.txt` lists.

    Streams the archive and stops at that member. `None` means every path: the
    file is absent, too large, or holds a `*` line.
    """
    body = _s3(settings).get_object(Bucket=bucket, Key=key)["Body"]
    try:
        with tarfile.open(fileobj=body, mode="r|gz") as archive:
            for member in archive:
                if member.name.removeprefix("./") != CHANGED_PATHS_MEMBER:
                    continue
                if not member.isfile() or member.size > MAX_CHANGED_PATHS_BYTES:
                    return None
                handle = archive.extractfile(member)
                if handle is None:
                    return None
                lines = handle.read().decode("utf-8", errors="replace").splitlines()
                paths = [line.strip().removeprefix("./") for line in lines if line.strip()]
                return None if EVERYTHING in paths else paths
    except (tarfile.TarError, EOFError, OSError):
        return None
    finally:
        body.close()
    return None


def trigger_patterns(workspace: Mapping[str, Any]) -> list[str]:
    """The workspace's patterns, or everything under its working directory."""
    patterns = [str(pattern) for pattern in workspace.get("trigger_patterns") or [] if str(pattern).strip()]
    if patterns:
        return patterns
    directory = str(workspace.get("working_directory", "") or "").strip().strip("/").removeprefix("./")
    return [f"{directory}/**"] if directory else ["**"]


def always_triggers(workspace: Mapping[str, Any]) -> bool:
    """Whether the workspace runs on every upload, whatever paths it changed.

    HCP Terraform's "Always trigger runs": `file_triggers_enabled` set to false.
    """
    return workspace.get("file_triggers_enabled", True) is False


def paths_match(patterns: Iterable[str], paths: list[str] | None) -> bool:
    """Whether any changed path matches any pattern. `None` paths match everything."""
    if paths is None:
        return True
    compiled = [
        re.compile(glob.translate(pattern.strip().lstrip("/"), recursive=True, include_hidden=True))
        for pattern in patterns
    ]
    return any(regex.match(path) for regex in compiled for path in paths)


def _eligible(workspace: Mapping[str, Any], upload: Mapping[str, Any]) -> bool:
    """Whether this upload's event is one this workspace runs on.

    A re-run of one workspace's check (`rerun_workspace`) runs on that workspace alone.
    """
    scoped = upload.get("rerun_workspace")
    if scoped and str(workspace.get("name", workspace.get("workspace_id"))) != str(scoped):
        return False
    if upload["event"] == PUSH_EVENT:
        tracked = workspace.get("tracked_branch")
        return bool(tracked) and str(tracked) == str(upload.get("branch", ""))
    if upload["event"] == PULL_REQUEST_EVENT:
        return bool(workspace.get("speculative_plans", True)) and targets_base(workspace, upload)
    return False


def plans_every_pull_request(workspace: Mapping[str, Any], upload: Mapping[str, Any]) -> bool:
    """Whether a pull request upload plans this workspace whatever paths it changed.

    Set by the workspace's `pr_plans_ignore_triggers`, so a required check always
    reflects a real plan. A push never qualifies, so the trigger patterns alone still
    decide what applies.

    Args:
        workspace: The bound workspace row.
        upload: The ingest record.

    Returns:
        True when the upload is a pull request the workspace plans and the flag is set.
    """
    return (
        upload["event"] == PULL_REQUEST_EVENT
        and workspace.get("pr_plans_ignore_triggers", False) is True
        and _eligible(workspace, upload)
    )


def triggered(workspace: Mapping[str, Any], upload: Mapping[str, Any], paths: list[str] | None) -> bool:
    """Whether the upload's changed paths start a run on a workspace it is eligible for.

    Args:
        workspace: The bound workspace row.
        upload: The ingest record.
        paths: The changed paths, or `None` for every path.

    Returns:
        True when the workspace always triggers, plans every pull request, or a
        changed path matches its trigger patterns.
    """
    return (
        always_triggers(workspace)
        or plans_every_pull_request(workspace, upload)
        or paths_match(trigger_patterns(workspace), paths)
    )


def targets_base(workspace: Mapping[str, Any], upload: Mapping[str, Any]) -> bool:
    """Whether a pull request upload's plan base is the branch the workspace tracks.

    The plan base is the branch a stacked pull request's stack targets (`plan_base`),
    otherwise its own base branch. A workspace with no tracked branch tracks the
    repository's default branch. An upload that names no base branch, or a workspace
    whose branch cannot be told, keeps planning, so an older record never loses its plans.
    """
    base = plan_base(upload)
    target = str(workspace.get("tracked_branch") or upload.get("default_branch") or "")
    return not base or not target or base == target


def plan_base(upload: Mapping[str, Any]) -> str:
    """The branch a pull request upload plans against: its stack's base, else its own base branch.

    Args:
        upload: The ingest record.

    Returns:
        The branch, or an empty string when the upload names none.
    """
    return str(upload.get("plan_base") or upload.get("base_branch") or "")


def skip_reason(workspace: Mapping[str, Any]) -> str | None:
    """Why a matched workspace cannot run, or `None` when it can."""
    role_arn = str(workspace.get("run_role_arn", "") or "").strip()
    if not role_arn:
        return NO_RUN_ROLE_REASON
    if not RUN_ROLE_ARN.match(role_arn):
        return BAD_RUN_ROLE_REASON
    return None


def _skip(workspace: Mapping[str, Any], reason: str) -> dict[str, str]:
    """The skip record the reports and the runs carry for one workspace."""
    workspace_id = str(workspace["workspace_id"])
    return {
        "workspace_id": workspace_id,
        "workspace_name": str(workspace.get("name") or workspace_id),
        "reason": reason,
    }


def _readme(upload: Mapping[str, Any], working_directory: str, *, settings: Settings) -> dict[str, Any]:
    """The README row attributes for this upload, read once at ingest.

    Best effort: a README that cannot be read is left for the workspaces function to
    read on first view, so it never holds up a run.
    """
    try:
        found = workspace_readme.read_config_readme(
            settings.ARTIFACTS_BUCKET, str(upload["key"]), working_directory, settings=settings
        )
    except Exception:  # noqa: BLE001
        _log.warning(
            "Could not read the README from an ingested tarball.",
            extra={"event": "runs.ingest.readme_failed", "upload_id": upload.get("upload_id")},
        )
        return {}
    return workspace_readme.readme_fields(found)


def _upload_provenance(upload: Mapping[str, Any]) -> provenance.Provenance:
    """Who pushed or opened the pull request an upload came from, and what brought it.

    A webhook's upload is named by its GitHub delivery id; one the upload workflow
    wrote has no delivery and is named by its upload id.
    """
    actor = str(upload.get("actor") or "")
    if upload.get("delivery"):
        return provenance.system(actor, "github_webhook", str(upload["delivery"]))
    return provenance.system(actor, "github_workflow", str(upload["upload_id"]))


def _ensure_config_version(
    workspace: Mapping[str, Any],
    config_version_id: str,
    upload: Mapping[str, Any],
    *,
    settings: Settings,
) -> None:
    """Copy the tarball to the workspace's config key and record it `uploaded`.

    The row is written after the copy, so an `uploaded` row always has its object,
    and an existing row means both are already done. The row also carries the
    commit it came from and the README for the workspace's working directory, so
    the overview shows it without reopening the tarball or calling GitHub, and
    `created_by` names the GitHub user and delivery behind it. A pull
    request's version is `vcs_pr` and speculative, a push's `vcs_push`, so no run can
    later apply a pull request's code through the API.
    """
    workspace_id = str(workspace["workspace_id"])
    is_pr = upload["event"] == PULL_REQUEST_EVENT
    table = repositories.config_versions(settings)
    if table.get({"config_version_id": config_version_id}, consistent=True):
        return
    key = workspace_reads.config_key(workspace_id, config_version_id)
    _s3(settings).copy_object(
        Bucket=settings.ARTIFACTS_BUCKET,
        Key=key,
        CopySource={"Bucket": settings.ARTIFACTS_BUCKET, "Key": str(upload["key"])},
        ContentType="application/gzip",
        MetadataDirective="REPLACE",
    )
    item = {
        "config_version_id": config_version_id,
        "workspace_id": workspace_id,
        "key": key,
        "status": "uploaded",
        "size_bytes": int(upload["size_bytes"]),
        "source": SOURCE_PR if is_pr else SOURCE_PUSH,
        "speculative": is_pr,
        "upload_id": str(upload["upload_id"]),
        provenance.PROVENANCE_FIELD: dict(_upload_provenance(upload)),
        "created_at": str(upload["created_at"]),
        "vcs": {
            "repo": str(upload["repo"]),
            "repository_id": str(upload["repository_id"]),
            "sha": str(upload["sha"]),
            "branch": upload.get("branch") or None,
            "pr_number": int(upload["pr_number"]) if upload.get("pr_number") else None,
        },
        **_readme(upload, str(workspace.get("working_directory", "") or ""), settings=settings),
    }
    with contextlib.suppress(ConditionFailed):
        table.put(item, condition=Attr("config_version_id").not_exists())


def _same_source(run: Mapping[str, Any], source: str, upload: Mapping[str, Any]) -> bool:
    """Whether an existing run came from the same stream of uploads as this one.

    That is pushes to the same branch, or the same pull request of the same repository.
    """
    if str(run.get("source", "api")) != source:
        return False
    vcs = run.get("vcs") or {}
    if str(vcs.get("repository_id", "")) != str(upload["repository_id"]):
        return False
    if source == SOURCE_PR:
        return int(vcs.get("pr_number", 0) or 0) == int(upload.get("pr_number", 0) or 0)
    return str(vcs.get("branch", "")) == str(upload.get("branch", ""))


def _supersede_plan(run: Mapping[str, Any], run_id: str, upload: Mapping[str, Any], *, settings: Settings) -> None:
    """Mark an older pull request plan superseded by `run_id`, cancelling it if still queued or planning.

    Only plan only runs are touched, so an apply or a held run is never ended here.
    """
    if not bool(run.get("plan_only", False)):
        return
    other = str(run["run_id"])
    head = str(upload.get("head_sha") or upload["sha"])
    marked = service.mark_superseded(other, run_id, head, settings=settings)
    status = str(run.get("status", ""))
    cancelled = False
    if status in SUPERSEDE_PLAN_CANCEL_STATUSES:
        try:
            service.cancel_run(other, settings=settings)
            cancelled = True
        except (service.RunNotFoundError, service.RunNotCancellableError):
            pass
    if marked or cancelled:
        _log.info(
            "Superseded an older pull request plan.",
            extra={
                "event": "runs.ingest.plan_superseded",
                "run_id": other,
                "by": run_id,
                "status": status,
                "cancelled": cancelled,
            },
        )


def retire_base_plans(workspace_id: str, upload: Mapping[str, Any], *, settings: Settings) -> list[str]:
    """Retire the pull request's plans on a workspace its new base no longer plans.

    Each plan only run of the pull request on the workspace is marked retired by the
    new base, so it never reports to GitHub again, and cancelled while queued or
    planning. The mark comes first, so the cancellation's own report already finds it.

    Args:
        workspace_id: A bound workspace the pull request's new base does not plan.
        upload: The pull request's ingest record, naming its new base and its head.
        settings: The environment's settings.

    Returns:
        The ids of the runs this call retired.
    """
    base = plan_base(upload)
    head = str(upload.get("head_sha") or upload["sha"])
    retired: list[str] = []
    runs = repositories.runs(settings)
    for run in iter_all(
        runs.query_pages(Key("workspace_id").eq(workspace_id), index_name=RUNS_BY_WORKSPACE_INDEX), reason="bulk-edit"
    ):
        if not bool(run.get("plan_only", False)) or not _same_source(run, SOURCE_PR, upload):
            continue
        other = str(run["run_id"])
        if not service.mark_base_retired(other, base, head, settings=settings):
            continue
        retired.append(other)
        status = str(run.get("status", ""))
        if status in SUPERSEDE_PLAN_CANCEL_STATUSES:
            with contextlib.suppress(service.RunNotFoundError, service.RunNotCancellableError):
                service.cancel_run(other, settings=settings)
        _log.info(
            "Retired a plan against a pull request's old base.",
            extra={"event": "runs.ingest.base_retired", "run_id": other, "base_branch": base, "status": status},
        )
    return retired


def _supersede(workspace_id: str, run_id: str, source: str, upload: Mapping[str, Any], *, settings: Settings) -> bool:
    """End the older runs this upload replaces. Returns False when a newer one exists.

    An older pull request plan is marked superseded and cancelled while queued or
    planning. Otherwise an older pending run is cancelled and an older run that is
    planned or awaiting confirmation is discarded. A run that already moved on is
    left alone, and one that a concurrent path ended first is not an error.
    """
    runs = repositories.runs(settings)
    for run in iter_all(
        runs.query_pages(Key("workspace_id").eq(workspace_id), index_name=RUNS_BY_WORKSPACE_INDEX), reason="bulk-edit"
    ):
        other = str(run.get("run_id", ""))
        if other == run_id or not _same_source(run, source, upload):
            continue
        if other > run_id:
            return False
        if source == SOURCE_PR:
            _supersede_plan(run, run_id, upload, settings=settings)
            continue
        status = str(run.get("status", ""))
        try:
            if status in SUPERSEDE_CANCEL_STATUSES:
                service.cancel_run(other, settings=settings)
            elif status in SUPERSEDE_DISCARD_STATUSES:
                service.discard_run(other, settings=settings)
            else:
                continue
        except (service.RunNotFoundError, service.RunNotCancellableError, service.RunNotDiscardableError):
            continue
        _log.info(
            "Superseded an older VCS run.",
            extra={"event": "runs.ingest.superseded", "run_id": other, "by": run_id, "status": status},
        )
    return True


def _resume(run_id: str, *, settings: Settings) -> None:
    """Start a run a previous delivery stored but never started."""
    run = service.get_run(run_id, settings=settings)
    if str(run.get("status", "")) == "pending" and not run.get("execution_arn") and not run.get("queued_behind"):
        service.start_run(run_id, settings=settings)


def _run_for_workspace(
    workspace: Mapping[str, Any],
    upload: Mapping[str, Any],
    *,
    skipped: list[dict[str, str]],
    settings: Settings,
) -> str | None:
    """Create, or find already created, this upload's run on one workspace.

    The run's `vcs` block keeps `skipped`, the upload's other matched workspaces
    that could not run.
    """
    workspace_id = str(workspace["workspace_id"])
    seed = f"{upload['upload_id']}:{workspace_id}"
    millis = upload_millis(upload)
    config_version_id = deterministic_id("cv-", millis, f"cv:{seed}")
    run_id = deterministic_id(service.RUN_ID_PREFIX, millis, f"run:{seed}")
    is_pr = upload["event"] == PULL_REQUEST_EVENT
    source = SOURCE_PR if is_pr else SOURCE_PUSH

    try:
        service.get_run(run_id, settings=settings)
    except service.RunNotFoundError:
        pass
    else:
        _resume(run_id, settings=settings)
        return run_id

    _ensure_config_version(workspace, config_version_id, upload, settings=settings)
    if not _supersede(workspace_id, run_id, source, upload, settings=settings):
        _log.info(
            "Skipped an upload a newer one already superseded.",
            extra={"event": "runs.ingest.stale", "workspace_id": workspace_id, "upload_id": upload["upload_id"]},
        )
        return None

    sha = str(upload["sha"])
    if is_pr:
        shown = str(upload.get("head_sha") or sha)[:7]
        message = f"Pull request #{upload['pr_number']} at {shown}"
    else:
        message = f"Push of {sha[:7]} to {upload['branch']}"
    vcs = {
        "repo": upload["repo"],
        "repository_id": upload["repository_id"],
        "sha": sha,
        "ref": upload["ref"],
        "branch": upload.get("branch"),
        "pr_number": upload.get("pr_number"),
        "head_sha": upload.get("head_sha"),
        "base_sha": upload.get("base_sha"),
        "skipped": list(skipped) or None,
    }
    actor = {"kind": "vcs", "id": f"github:{upload['actor']}", "display_name": str(upload["actor"])}
    try:
        service.create_run(
            {
                "workspace_id": workspace_id,
                "config_version_id": config_version_id,
                "plan_only": is_pr,
                "refresh": not is_pr,
                "message": message,
            },
            actor=actor,
            run_id=run_id,
            source=source,
            vcs=vcs,
            created_by=_upload_provenance(upload),
            may_apply=not is_pr,
            settings=settings,
        )
    except ConditionFailed:
        _resume(run_id, settings=settings)
    return run_id


def handle_record(record: Mapping[str, Any], *, settings: Settings | None = None) -> list[str]:  # noqa: PLR0912, C901
    """Start this upload's runs on every bound workspace it triggers. Returns the run ids.

    A foreign bucket, a key outside the upload id shape, an expired or absent
    record and a size the record does not declare are logged and dropped. A
    matched workspace whose configuration keeps it from running is skipped rather
    than failing its siblings, and the skip is reported as a failure. An upload that
    starts no run and was not superseded is reported from here. A push whose run the
    control plane refuses to let apply, as when the workspace's tracked branch moved
    after the match, is skipped with the refusal as its reason rather than retried.

    Raises:
        MalformedIngestError: The body is not a usable object created event.
    """
    resolved = settings or get_settings()
    bucket, key, size = parse_body(record)
    match = _INGEST_KEY.match(key)
    if bucket != resolved.ARTIFACTS_BUCKET or match is None:
        _log.warning(
            "Ignoring an object outside the ingest key shape.",
            extra={"event": "runs.ingest.ignored", "bucket": bucket, "key": key},
        )
        return []
    upload_id = match.group("upload_id")
    upload = repositories.vcs_uploads(resolved).get({"upload_id": upload_id}, consistent=True)
    if upload is None:
        _log.warning(
            "Ignoring an upload with no ingest record.",
            extra={"event": "runs.ingest.unrecorded", "upload_id": upload_id},
        )
        return []
    if int(upload.get("size_bytes", -1)) != size:
        _log.warning(
            "Ignoring an object whose size the ingest record does not declare.",
            extra={"event": "runs.ingest.size_mismatch", "upload_id": upload_id, "size": size},
        )
        return []

    workspaces = [
        workspace
        for workspace in workspace_vcs.bound_workspaces(
            str(upload["repo"]), str(upload["repository_id"]), settings=resolved
        )
        if _eligible(workspace, upload)
    ]
    matched: list[Mapping[str, Any]] = []
    if workspaces:
        paths = read_changed_paths(bucket, key, settings=resolved)
        matched = [workspace for workspace in workspaces if triggered(workspace, upload, paths)]
    if not matched:
        _log.info(
            "No bound workspace runs on this upload.", extra={"event": "runs.ingest.no_match", "upload_id": upload_id}
        )

    skipped: list[dict[str, str]] = []
    runnable: list[Mapping[str, Any]] = []
    for workspace in matched:
        reason = skip_reason(workspace)
        if reason is None:
            runnable.append(workspace)
            continue
        skipped.append(_skip(workspace, reason))
        _log.info(
            "Skipped a workspace that cannot run.",
            extra={
                "event": "runs.ingest.skipped",
                "workspace_id": str(workspace["workspace_id"]),
                "upload_id": upload_id,
                "reason": reason,
            },
        )

    started: list[str] = []
    superseded = False
    for workspace in runnable:
        try:
            run_id = _run_for_workspace(workspace, upload, skipped=skipped, settings=resolved)
        except workspace_reads.RunRoleMissingError:
            skipped.append(_skip(workspace, NO_RUN_ROLE_REASON))
            continue
        except service.ConfigVersionPlanOnlyError as error:
            skipped.append(_skip(workspace, str(error)))
            _log.warning(
                "Skipped a workspace whose run on this upload could only plan.",
                extra={
                    "event": "runs.ingest.plan_only",
                    "workspace_id": str(workspace["workspace_id"]),
                    "upload_id": upload_id,
                },
            )
            continue
        if run_id is None:
            superseded = True
        else:
            started.append(run_id)
    if not started and not superseded:
        reporting.report_upload(upload, skipped, settings=resolved)
    _log.info(
        "Handled a VCS upload.",
        extra={"event": "runs.ingest.handled", "upload_id": upload_id, "runs": started, "skipped": len(skipped)},
    )
    return started


__all__ = [
    "CHANGED_PATHS_MEMBER",
    "INGEST_KIND",
    "MalformedIngestError",
    "always_triggers",
    "deterministic_id",
    "handle_record",
    "parse_body",
    "paths_match",
    "plan_base",
    "plans_every_pull_request",
    "read_changed_paths",
    "retire_base_plans",
    "skip_reason",
    "targets_base",
    "trigger_patterns",
    "triggered",
]
