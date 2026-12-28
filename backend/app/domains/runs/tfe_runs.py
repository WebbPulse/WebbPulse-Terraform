"""Runs, plans and applies rendered as HCP's `tfe.v2` resources, and their streamed logs.

The cloud backend drives a remote run by polling: it reads the run until it leaves
`pending`, streams the plan's log through go-tfe's `LogReader` until the plan reads
as done, then reads the run again to decide whether to ask for a confirmation. So a
plan here only reads as `finished` once its run can be confirmed or has moved on;
reading it finished while the confirmation token is still on its way would let the
CLI decide the run is not confirmable and exit.

Log URLs are what HCP calls archivist URLs: go-tfe fetches them with no
Authorization header and rewrites their query to `limit` and `offset` on every
read, so the credential is an HMAC in the path. It reads while its phase runs and stops
shortly after the phase ends.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import itertools
import time
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from botocore.exceptions import ClientError

from app.common.core import variable_cipher
from app.common.core.auth import RUNS_APPLY, RUNS_WRITE
from app.common.tfe.jsonapi import linkage, resource, timestamp
from app.common.workspaces import reads as workspace_reads

from . import service

if TYPE_CHECKING:
    from app.common.composition.settings import Settings

    from .schemas.run import Phase

STX: Final = b"\x02"
"""The byte go-tfe's log reader expects first, so it knows the stream supports an end marker."""

ETX: Final = b"\x03"
"""The byte that ends a log, sent only once its phase is over."""

LOG_URL_TTL_SECONDS: Final = 12 * 3600
"""The longest a log URL can read, whatever its phase does. The CLI fetches it once and
streams from it for the whole phase, so it outlives the longest apply plus its wait in
the queue. `log_token_in_window` closes it sooner, once the phase is over."""

LOG_URL_FINISHED_TTL_SECONDS: Final = 15 * 60
"""How long a log URL issued after its phase ended reads."""

LOG_URL_GRACE_SECONDS: Final = 2 * 60
"""How long after its phase ends a log URL issued before then still reads, so the CLI can
fetch the last of the log and its end marker."""

LATE_BATCH_SECONDS: Final = 5
"""How long CloudWatch gets to show a batch written ahead of one that is already readable.
go-tfe gives up on a finished phase that sends nothing new for 10 reads, about 11 seconds
after its last progress, so a wait has to end well before that."""

LOG_KEY_PURPOSE: Final = "tfe-log-read"
"""The HKDF purpose of the key that signs log URLs."""

APPLY_LOG_PREAMBLE: Final = "WebbPulse Terraform apply\nThe plan's version and platform are shown above.\n\n"
"""Three lines the cloud backend skips: it drops the first three lines of every apply log,
which on HCP repeat the engine's version banner."""

TERMINAL: Final = service.TERMINAL_STATUSES

RUN_STATUSES: Final[Mapping[str, str]] = {
    "pending": "pending",
    "planning": "planning",
    "applying": "applying",
    "applied": "applied",
    "planned_and_finished": "planned_and_finished",
    "errored": "errored",
    "cancelled": "canceled",
    "discarded": "discarded",
}
"""Stored run statuses under HCP's names. `planned` and `awaiting_confirmation` are
decided by `run_status`, since they depend on the confirmation token, and a saved plan
waiting for its `terraform apply` reads `planned_and_saved`."""

RunOperation = Literal["plan_and_apply", "plan_only", "save_plan", "refresh_only", "destroy"]
"""The HCP run operations a run here can be, as go-tfe's `RunOperation` names them."""

CANCELABLE: Final = frozenset({"pending", "planning", "planned", "applying"})
"""Statuses HCP offers a cancel in; a plan awaiting a decision is discarded instead."""


def default_config_version_id(workspace_id: str) -> str | None:
    """The configuration version a run that names none uses: the workspace's latest that may apply.

    `service.apply_refusal` decides which may, so a speculative version, a pull
    request's, another branch's or repository's, and an upload to a workspace bound to a
    repository are all passed over. The empty starter Quick setup writes to verify a role
    is passed over too, since applying it would destroy whatever the state holds.

    Args:
        workspace_id: The workspace the run is for.

    Returns:
        The configuration version's id, or `None` when the workspace has none to use.

    Raises:
        WorkspaceNotFoundError: No workspace with this id.
    """
    workspace = workspace_reads.get_workspace(workspace_id)

    def usable(config_version: Mapping[str, Any]) -> bool:
        """Whether an apply-capable run may use this version and somebody wrote it."""
        return (
            config_version.get("source") != workspace_reads.CONFIG_SOURCE_AWS_CONNECT
            and service.apply_refusal(config_version, workspace) is None
        )

    latest = workspace_reads.latest_config_version(workspace_id, accepts=usable)
    return None if latest is None else str(latest["config_version_id"])


def plan_id(run_id: str) -> str:
    """The `plan-` id of a run's plan, which has no row of its own."""
    return "plan-" + run_id.removeprefix(service.RUN_ID_PREFIX)


def apply_id(run_id: str) -> str:
    """The `apply-` id of a run's apply."""
    return "apply-" + run_id.removeprefix(service.RUN_ID_PREFIX)


def run_id_of(phase_id: str) -> str:
    """The run a `plan-` or `apply-` id belongs to."""
    return service.RUN_ID_PREFIX + phase_id.split("-", 1)[1]


def _confirmable(run: Mapping[str, Any]) -> bool:
    """Whether a person can confirm the run now: it holds the state machine's task token."""
    return str(run.get("status", "")) in service.CONFIRMABLE_STATUSES and bool(run.get("confirm_task_token"))


def _confirmed(run: Mapping[str, Any]) -> bool:
    """Whether the run's plan was confirmed, by a person or by auto-apply."""
    decided = run.get("decision")
    return isinstance(decided, Mapping) and decided.get("action") == "confirmed"


def commit_sha(run: Mapping[str, Any]) -> str | None:
    """The commit a VCS run is for, as HCP's ingress `commit-sha` names it.

    A pull request's run plans a merge commit but reports on the pull request's head,
    so its head is the commit it is for; a push's run is for the pushed commit.

    Args:
        run: A stored run row.

    Returns:
        The commit SHA, or `None` for a run that no commit triggered.
    """
    vcs = run.get("vcs")
    if not isinstance(vcs, Mapping):
        return None
    sha = vcs.get("head_sha") or vcs.get("sha")
    return str(sha) if sha else None


def run_operation(run: Mapping[str, Any]) -> RunOperation:
    """The run's HCP operation, the value `filter[operation]` matches.

    Args:
        run: A stored run row.

    Returns:
        `plan_only` for a speculative run, `save_plan`, `refresh_only` and `destroy` for
        those runs, otherwise `plan_and_apply`.
    """
    if run.get("plan_only"):
        return "plan_only"
    if run.get("save_plan"):
        return "save_plan"
    if run.get("refresh_only"):
        return "refresh_only"
    if run.get("is_destroy"):
        return "destroy"
    return "plan_and_apply"


def run_status(run: Mapping[str, Any]) -> str:
    """The run's HCP status. A plan waiting on its confirmation token still reads `planning`."""
    status = str(run.get("status", ""))
    if status in ("planned", "awaiting_confirmation"):
        if not _confirmable(run):
            return "planning"
        return "planned_and_saved" if run.get("save_plan") else "planned"
    return RUN_STATUSES.get(status, status)


def plan_status(run: Mapping[str, Any]) -> str:
    """The plan's HCP status: `running` until the run can be confirmed or has moved past its plan."""
    status = str(run.get("status", ""))
    if status == "pending":
        return "pending"
    if status == "planning" or (status in ("planned", "awaiting_confirmation") and not _confirmable(run)):
        return "running"
    if status in ("errored", "cancelled") and not _confirmed(run):
        return "errored" if status == "errored" else "canceled"
    return "finished"


def apply_status(run: Mapping[str, Any]) -> str:
    """The apply's HCP status, `unreachable` for a run that ended without one."""
    status = str(run.get("status", ""))
    if _confirmed(run):
        return {"applying": "running", "applied": "finished", "errored": "errored", "cancelled": "canceled"}.get(
            status, "running"
        )
    return "unreachable" if status in TERMINAL else "pending"


def phase_done(run: Mapping[str, Any], phase: Phase) -> bool:
    """Whether the phase's log is complete, which is when it gets its end marker."""
    current = plan_status(run) if phase == "plan" else apply_status(run)
    return current not in ("pending", "running")


def _counts(changes: object) -> dict[str, int]:
    """The add, change and destroy counts of a stored `changes` block."""
    block = changes if isinstance(changes, Mapping) else {}
    return {field: int(block.get(field, 0) or 0) for field in ("add", "change", "destroy")}


def has_changes(run: Mapping[str, Any]) -> bool:
    """Whether the run's plan found anything to do, a change to an output included."""
    return bool(run.get("has_changes")) or any(_counts(run.get("changes")).values())


def _phase_attributes(changes: object, status: str, log_url: str) -> dict[str, Any]:
    """The attributes a plan and an apply share."""
    counts = _counts(changes)
    return {
        "log-read-url": log_url,
        "resource-additions": counts["add"],
        "resource-changes": counts["change"],
        "resource-destructions": counts["destroy"],
        "resource-imports": 0,
        "status": status,
    }


def plan_resource(run: Mapping[str, Any], log_url: str) -> dict[str, Any]:
    """The run's plan as HCP's `plans` resource."""
    attributes = _phase_attributes(run.get("changes"), plan_status(run), log_url)
    attributes["has-changes"] = has_changes(run)
    attributes["generated-configuration"] = False
    identifier = plan_id(str(run["run_id"]))
    return resource("plans", identifier, attributes, links={"self": f"/api/v2/plans/{identifier}"})


def apply_resource(run: Mapping[str, Any], log_url: str) -> dict[str, Any]:
    """The run's apply as HCP's `applies` resource, counting what the apply did."""
    attributes = _phase_attributes(run.get("apply_changes"), apply_status(run), log_url)
    identifier = apply_id(str(run["run_id"]))
    return resource("applies", identifier, attributes, links={"self": f"/api/v2/applies/{identifier}"})


def run_resource(run: Mapping[str, Any], held: Iterable[str]) -> dict[str, Any]:
    """One stored run as HCP's `runs` resource."""
    scopes = set(held)
    run_id = str(run["run_id"])
    status = str(run.get("status", ""))
    confirmable = _confirmable(run)
    attributes = {
        "actions": {
            "is-cancelable": status in CANCELABLE,
            "is-confirmable": confirmable,
            "is-discardable": confirmable,
            "is-force-cancelable": False,
        },
        "allow-empty-apply": False,
        "auto-apply": bool(run.get("auto_apply", False)),
        "commit-sha": commit_sha(run),
        "created-at": timestamp(run.get("created_at")),
        "error-message": str(run.get("error") or "") or None,
        "has-changes": has_changes(run),
        "is-destroy": bool(run.get("is_destroy", False)),
        "message": str(run.get("message") or ""),
        "permissions": {
            "can-apply": RUNS_APPLY in scopes,
            "can-cancel": RUNS_WRITE in scopes,
            "can-discard": RUNS_WRITE in scopes,
            "can-force-cancel": False,
            "can-force-execute": False,
        },
        "plan-only": bool(run.get("plan_only", False)),
        "position-in-queue": 0,
        "refresh": bool(run.get("refresh", True)),
        "refresh-only": bool(run.get("refresh_only", False)),
        "save-plan": bool(run.get("save_plan", False)),
        "replace-addrs": [str(address) for address in run.get("replace_addrs") or []],
        "source": "tfe-api",
        "status": run_status(run),
        "target-addrs": [str(address) for address in run.get("target_addrs") or []],
        "terraform-version": "",
        "trigger-reason": "manual",
        "variables": [{"key": str(key)} for key in run.get("run_variable_keys") or []],
    }
    relationships = {
        "apply": linkage("applies", apply_id(run_id)),
        "configuration-version": linkage("configuration-versions", str(run.get("config_version_id") or "") or None),
        "cost-estimate": linkage("cost-estimates", None),
        "plan": linkage("plans", plan_id(run_id)),
        "policy-checks": {"data": []},
        "run-events": {"data": []},
        "task-stages": {"data": []},
        "tf-policy-evaluations": {"data": []},
        "workspace": linkage("workspaces", str(run["workspace_id"])),
    }
    return resource("runs", run_id, attributes, relationships=relationships, links={"self": f"/api/v2/runs/{run_id}"})


def _mac(phase_identifier: str, expires: int, settings: Settings) -> str:
    """The URL safe HMAC binding one phase id to an expiry."""
    key = variable_cipher.derive_key(LOG_KEY_PURPOSE, settings)
    digest = hmac.new(key, f"{phase_identifier}:{expires}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def log_token(phase_identifier: str, settings: Settings, *, now: float | None = None) -> str:
    """A path token reading one phase's log until it expires."""
    expires = int(now if now is not None else time.time()) + LOG_URL_TTL_SECONDS
    return f"{expires}.{_mac(phase_identifier, expires, settings)}"


def verify_log_token(phase_identifier: str, token: str, settings: Settings, *, now: float | None = None) -> bool:
    """Whether a path token was signed for this phase and is within `LOG_URL_TTL_SECONDS`.

    This needs no stored run, so a forged token costs no read. A token that passes must
    also pass `log_token_in_window`, which holds it to the phase's own lifetime.

    Args:
        phase_identifier: The `plan-` or `apply-` id in the path.
        token: The path token.
        settings: The settings holding the signing key.
        now: The current Unix time, for the suite.

    Returns:
        Whether the signature matches and the token has not expired.
    """
    expires_text, _, signature = token.partition(".")
    if not expires_text.isdigit() or not signature:
        return False
    expires = int(expires_text)
    if expires < int(now if now is not None else time.time()):
        return False
    try:
        expected = _mac(phase_identifier, expires, settings)
    except variable_cipher.MasterKeyUnavailableError:
        return False
    return hmac.compare_digest(expected, signature)


def _phase_ended_at(run: Mapping[str, Any], phase: Phase, settings: Settings) -> float | None:
    """When a phase that is over ended, as a Unix time.

    An apply ends with its run. A plan can end long before its run does, and no field
    of the run says when, so its end is when the runner uploaded its transcript, the
    last thing it does before reporting the plan. A plan that left no transcript failed
    or was cancelled, which ended its run too.

    Args:
        run: The stored run, whose `phase` is over.
        phase: The phase to date.
        settings: The settings naming the artifacts bucket.

    Returns:
        The end time, or None for a run the state machine ended moments ago, which has
        no `finished_at` until its stream record is settled.
    """
    if phase == "plan" and (uploaded := _transcript_uploaded_at(str(run["run_id"]), phase, settings)) is not None:
        return uploaded
    ended = run.get("finished_at")
    if not ended and str(run.get("status", "")) not in TERMINAL:
        ended = run.get("updated_at")
    return datetime.fromisoformat(str(ended)).timestamp() if ended else None


def log_token_in_window(
    token: str, run: Mapping[str, Any], phase: Phase, settings: Settings, *, now: float | None = None
) -> bool:
    """Whether a token `verify_log_token` accepted may still read, given where its phase is.

    A token reads for as long as its phase is waiting or running. Once the phase is over,
    a token issued before the end reads for `LOG_URL_GRACE_SECONDS` more, and one issued
    after it, to read a finished log, for `LOG_URL_FINISHED_TTL_SECONDS` from its issue.

    Args:
        token: A path token whose signature has been verified.
        run: The stored run the token's phase belongs to.
        phase: The phase the token was signed for.
        settings: The settings naming the artifacts bucket.
        now: The current Unix time, for the suite.

    Returns:
        Whether the token reads the phase's log now.
    """
    if not phase_done(run, phase):
        return True
    ended = _phase_ended_at(run, phase, settings)
    if ended is None:
        return True
    issued = int(token.partition(".")[0]) - LOG_URL_TTL_SECONDS
    deadline = issued + LOG_URL_FINISHED_TTL_SECONDS if issued >= ended else ended + LOG_URL_GRACE_SECONDS
    return (now if now is not None else time.time()) <= deadline


class _PhaseLog(NamedTuple):
    """A phase's log as far as it can be served."""

    text: str
    """The log so far."""

    complete: bool
    """Whether nothing can follow `text`, so the stream may end."""


def _cloudwatch_events(run_id: str, phase: Phase, settings: Settings) -> list[dict[str, Any]]:
    """Every event CloudWatch shows on the phase's stream."""
    events: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        page = service.run_logs(run_id, phase, after, limit=10_000, settings=settings)
        events.extend(page["events"])
        following = page["next_after"]
        if not page["events"] or not following or following == after:
            break
        after = following
    return events


def _event_text(events: Iterable[Mapping[str, Any]]) -> str:
    """The log as the runner's transcript reads, rebuilt from its CloudWatch events."""
    return "".join(f"{_blank_if_space(str(event['message']))}\n" for event in events)


def _blank_if_space(line: str) -> str:
    """The line as CloudWatch can tell it: the runner sends an empty one as a single space."""
    return "" if line == " " else line


def _stored_log(key: str, settings: Settings) -> str | None:
    """The log object the runner uploaded at `key`, or None without one."""
    if not settings.ARTIFACTS_BUCKET:
        return None

    try:
        response = service._s3(settings).get_object(Bucket=settings.ARTIFACTS_BUCKET, Key=key)  # noqa: SLF001
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise
    return response["Body"].read().decode("utf-8", errors="replace")


def _phase_log(run: Mapping[str, Any], phase: Phase, settings: Settings) -> _PhaseLog:
    """The phase's log so far, always an extension of what an earlier read returned.

    CloudWatch can show a batch of events before the batch written ahead of it, which
    moves every later byte, so it is read only for a phase that is over and stored no
    transcript.

    Args:
        run: The stored run.
        phase: The phase whose log is read.
        settings: The settings naming the artifacts bucket and the log group.

    Returns:
        The log, empty for a running phase that has stored nothing yet.
    """
    run_id = str(run["run_id"])
    live_key = service.live_log_key(run_id, phase)
    if not phase_done(run, phase):
        return _PhaseLog(_stored_log(live_key, settings) or "", complete=False)
    transcript = _stored_log(service.log_key(run_id, phase), settings)
    if transcript:
        return _PhaseLog(transcript, complete=True)
    live = _stored_log(live_key, settings) or ""
    return _extended_live_log(run, live, _cloudwatch_events(run_id, phase, settings))


def _extended_live_log(run: Mapping[str, Any], live: str, events: list[dict[str, Any]]) -> _PhaseLog:
    """The live copy of a phase that is over, plus what CloudWatch holds past the end of it.

    A runner whose token was revoked, or that was killed, stops storing its live copy
    while its events carry on. An event is served once it, and every event ahead of
    it, was ingested `LATE_BATCH_SECONDS` ago, so a batch that turns up late is not
    inserted in front of bytes already sent. Until then the log is incomplete, and so
    is that of a run cancelled within that time, whose last events may not show yet.

    Args:
        run: The stored run, whose phase is over.
        live: The live copy, empty when the runner stored none.
        events: What CloudWatch shows of the phase.

    Returns:
        The live copy byte for byte, extended when CloudWatch's text starts with it.
    """
    cutoff = time.time() - LATE_BATCH_SECONDS
    settled = list(itertools.takewhile(lambda event: event["ingested_at"] <= cutoff * 1000, events))
    stored = "\n".join(_blank_if_space(line) for line in live.split("\n"))
    delivered = _event_text(events)
    tail = _event_text(settled)[len(stored) :] if delivered.startswith(stored) else ""
    complete = len(settled) == len(events) or stored.startswith(delivered)
    if (live or events) and str(run.get("status", "")) == "cancelled" and (ended := run.get("finished_at")):
        complete = complete and datetime.fromisoformat(str(ended)).timestamp() <= cutoff
    return _PhaseLog(live + tail, complete=complete)


def _transcript_uploaded_at(run_id: str, phase: Phase, settings: Settings) -> float | None:
    """When the runner uploaded the phase's transcript, as a Unix time, or None without one."""
    if not settings.ARTIFACTS_BUCKET:
        return None

    try:
        head = service._s3(settings).head_object(  # noqa: SLF001
            Bucket=settings.ARTIFACTS_BUCKET, Key=service.log_key(run_id, phase)
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "NotFound", "404"):
            return None
        raise
    return head["LastModified"].timestamp()


def failure_summary(run: Mapping[str, Any], phase: Phase) -> str | None:
    """The run's error as a log line, when `phase` is the one that errored and the run says why.

    Args:
        run: The stored run.
        phase: The phase whose log is being read.

    Returns:
        `Error: <the run's error>` on one line, or None when the phase did not error
        or the run carries no error.
    """
    current = plan_status(run) if phase == "plan" else apply_status(run)
    error = " ".join(str(run.get("error") or "").split())
    if current != "errored" or not error:
        return None
    return f"Error: {error}"


def _with_failure(text: str, summary: str | None) -> str:
    """The log text ending in the failure summary, unless it is absent or already there."""
    if not summary or summary in text:
        return text
    separator = "" if not text or text.endswith("\n") else "\n"
    return f"{text}{separator}{summary}\n"


def log_window(run: Mapping[str, Any], phase: Phase, offset: int, limit: int, settings: Settings) -> bytes:
    """`limit` bytes of the phase's log stream from `offset`, framed by STX and, once complete, ETX.

    A running phase is read from the live copy of its log, which the runner only ever
    extends. A finished one is read from its uploaded transcript, which starts with every
    live copy, so an offset the CLI already holds names the same byte across the switch.
    A phase that ended without a transcript keeps its live copy, and whatever CloudWatch
    holds past the end of it, whose last events are held back for a moment along with the
    end marker in case an earlier batch is still to show. An errored phase ends with the
    run's error, so a phase that failed before the engine wrote anything, or whose task
    was killed, still says why.
    """
    text, complete = _phase_log(run, phase, settings)
    if complete:
        text = _with_failure(text, failure_summary(run, phase))
    if phase == "apply" and (text or complete):
        text = APPLY_LOG_PREAMBLE + text
    stream = STX + text.encode("utf-8") + (ETX if complete else b"")
    return stream[max(0, offset) : max(0, offset) + max(0, limit)]
