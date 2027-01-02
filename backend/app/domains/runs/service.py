"""Runs: creation, serialisation, the state transitions, logs and the runner bundle.

Two rules drive most of this module.

Runs that can apply are serial on their workspace. A create either starts a state
machine execution or, when that workspace already has an applying run in flight,
stores the new run `pending` with `queued_behind` set and starts nothing. The run
ahead of it starts it when it finishes, and `dispatch_sweep` starts one that promotion
missed. A plan only run is speculative, as on HCP Terraform: it reads state
without the lock and never blocks an applying run. By default it never queues
either, so only the semaphore limits it. A workspace that sets
`max_concurrent_speculative_plans` caps how many execute at once through a slot
row of its own, and plans past the cap queue in a separate FIFO that only plan
endings and plan creates move, so applies never wait on it.
A saved plan (`terraform plan -out`) holds the queue only while it plans. Parked
awaiting its apply it blocks nothing, and it records the state serial and lineage
it planned against, so an apply after the state moved on is refused as stale.

A run token is minted when an execution starts and revoked when the run finishes.
It is a `wpk_` key whose subject is the run id and whose only scope is `runner`,
so it opens the runner routes for one run and nothing else. Revoking it on
every terminal transition is what keeps a leaked token from outliving its run.

The environment wide concurrency semaphore lives in this table too, as one row
keyed `run-semaphore` whose `holders` string set the state machine adds to on
`AcquireSemaphore` and removes from on its release states. Any path that ends a
run without letting the execution reach a release state has to drop the holder
itself, and every create prunes stale holders, so the semaphore cannot leak a
slot permanently.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from collections.abc import Iterator, Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Any, ClassVar, Final

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError
from webbpulse.dynamodb import ConditionFailed, Repository, new_ulid, now_iso
from webbpulse.pagination import iter_all
from webbpulse.storage import presigned_get, presigned_put

from app.common import provenance
from app.common.composition.settings import Settings, get_settings
from app.common.core.auth import revoke_run_key
from app.common.db import repositories
from app.common.db.tables import RUNS_BY_RECENCY_INDEX, RUNS_BY_WORKSPACE_INDEX, RUNS_COLLECTION, SEMAPHORE_RUN_ID
from app.common.policies import results as policy_results
from app.common.policies.run_policies import bundle_policy_sets
from app.common.policies.sets import effective_policy_sets
from app.common.runs import session_policy
from app.common.runs.workspace_runs import TERMINAL_RUN_STATUSES, reported_status
from app.common.workspaces import aws_connect, run_role_check
from app.common.workspaces import reads as workspace_reads
from app.common.workspaces import vcs as workspace_vcs
from app.common.workspaces.projects import project_of, project_workspace_ids

from . import api_credentials, registry_credentials, run_options, vending

if TYPE_CHECKING:
    from mypy_boto3_ecs.client import ECSClient
    from mypy_boto3_logs.client import CloudWatchLogsClient
    from mypy_boto3_s3.client import S3Client
    from mypy_boto3_stepfunctions.client import SFNClient

    from .schemas.run import Phase

_log = logging.getLogger(__name__)

RUN_ID_PREFIX: Final = "run-"

SPECULATIVE_SLOTS_PREFIX: Final = "speculative-slots#"
"""The key prefix of a workspace's speculative plan slot row in the runs table. The row
carries no `workspace_id` or `collection`, so no index ever returns it as a run."""

RUN_TRIGGER_SLOT_PREFIX: Final = "run-trigger-slot#"
"""The key prefix of a downstream workspace's triggered run slot row in the runs table,
naming the one triggered run that may wait there. Like the speculative slot row it
carries no `workspace_id` or `collection`."""

SPECULATIVE_CAP_ATTRIBUTE: Final = "max_concurrent_speculative_plans"
"""The workspace attribute capping how many plan only runs execute at once. Absent means no cap."""

RUNNER_TASK_ATTRIBUTE: Final = "runner_task_id"
"""Where the token exchange records the ECS task running the run's current phase."""

DEFAULT_RUN_PAGE_SIZE: Final = 50
"""How many runs a cross-workspace page holds when the caller names no limit."""

MAX_RUN_PAGE_SIZE: Final = 200
"""The largest cross-workspace page a caller may ask for."""

EXECUTING_STATUSES: Final = frozenset({"planning", "planned", "awaiting_confirmation", "applying"})
"""A run in one of these has an execution and may hold the state lock. `planned` is
included: a run on its way to `awaiting_confirmation` has state locked."""

ACTIVE_STATUSES: Final = frozenset({"pending"}) | EXECUTING_STATUSES
"""An applying run in one of these occupies its workspace's slot, queued runs
included, so a new run queues behind the whole queue rather than racing its head."""

TERMINAL_STATUSES: Final = TERMINAL_RUN_STATUSES
"""A run in one of these is finished, so its token is dead and the next queued run
on its workspace may start."""

NON_TERMINAL_STATUSES: Final = ACTIVE_STATUSES
"""The statuses a run may still be finished from, which is every status that is not
terminal. `finish_run` guards on this so the first ending a run reaches is the one
that stands and nothing arriving later can relabel it."""

CONFIRMABLE_STATUSES: Final = frozenset({"awaiting_confirmation"})
"""Only a run holding a confirm task token can be confirmed."""

PARKABLE_STATUSES: Final = frozenset({"planned", "awaiting_confirmation"})
"""Where a run must be for its confirm task token to land. `planned` is where a plan
with changes waits for the token. `awaiting_confirmation` is included so a redelivered
token is stored again rather than parked on the dead letter queue."""

DISCARDABLE_STATUSES: Final = frozenset({"planned", "awaiting_confirmation"})
"""A discard drops a plan that was never applied. Earlier than this there is no
plan to drop and a cancel is the right verb; later the apply already ran."""

AUTO_APPLY_ACTOR: Final = {"kind": "system", "id": "auto-apply", "display_name": "Auto-apply"}
"""Who an auto-applied run's confirmation is recorded as: the control plane, never a person."""

STALE_PLAN_ACTOR: Final = {"kind": "system", "id": "stale-plan", "display_name": "Stale plan check"}
"""Who a saved plan discarded for being stale is recorded as."""

STALE_PLAN_COMMENT: Final = (
    "The state changed after this plan was created, so it can no longer be applied. Run terraform plan again."
)
"""The comment on a stale saved plan's discard, in Terraform's own wording."""

SAVED_PLAN_STALE_MESSAGE: Final = (
    "Saved plan is stale: the state changed after this plan was created, so it can no longer be applied. "
    "Run terraform plan again."
)
"""What a refused apply of a stale saved plan says, after Terraform's own message."""

WORKSPACE_BUSY_MESSAGE: Final = "Another run is in progress on this workspace. Apply the saved plan once it finishes."
"""What a refused apply of a saved plan says while another run executes on its workspace."""

STATE_READ_CEILING: Final = 64 * 1024 * 1024
"""The largest state body read to lift its serial and lineage; a larger one is compared by version id."""

AUTO_APPLY_EVENT: Final = "runs.run.auto_applied"
"""The log event an auto-apply confirmation is recorded under."""

AUTO_APPLY_OVERRIDE_ATTRIBUTE: Final = "auto_apply_override"
"""Set on a run whose creator chose `auto_apply` itself, so the workspace setting no longer decides."""

AUTO_APPLY_AUTHORIZED_ATTRIBUTE: Final = "auto_apply_authorized"
"""Whether the run's creator held the power to apply, recorded at create. A run whose creator did not
never applies on its own, whatever its workspace's setting is then or later."""

AUTO_APPLY_SOURCES: Final = frozenset({"api", "vcs_push"})
"""The sources whose runs may auto-apply. A pull request plan and a Quick setup
verification are plan only by nature and never apply."""

VCS_CONFIG_SOURCES: Final = workspace_reads.VCS_CONFIG_SOURCES
"""The config version sources ingest writes from a signed GitHub delivery."""

DESTROY_PLAN_NOT_ALLOWED_CODE: Final = "DESTROY_PLAN_NOT_ALLOWED"
"""The code a destroy run carries when its workspace has `allow_destroy_plan` off."""

CONFIG_VERSION_PLAN_ONLY_CODE: Final = "CONFIG_VERSION_PLAN_ONLY"
"""The code a run that could apply carries when its config version may only be planned."""

APPLY_REFUSED_EVENT: Final = "runs.run.apply_refused"
"""The log event a refused apply-capable run on a plan only config version is recorded under."""

RUN_TOKEN_TTL: Final = timedelta(hours=4)
"""Just past the apply timeout of two hours plus the plan's thirty minutes, so a
token never expires underneath a run that is still legitimately working."""

ARTIFACT_URL_TTL: Final = 3600
"""One hour on the bundle's presigned URLs. The runner uses them immediately; the
apply phase re-fetches its bundle rather than reusing the plan phase's."""

PLAN_CHANGES_EXIT: Final = 2
"""Terraform plans under `-detailed-exitcode`, where 2 means a successful plan
with changes. The runner reports 0 for it, so this only catches a runner that
reports the raw code."""

PLAN_CONTENT_TYPE: Final = "application/octet-stream"
PLAN_JSON_CONTENT_TYPE: Final = "application/json"
MAX_PLAN_BYTES: Final = 500_000_000

CONSUMED_TOKEN_ERRORS: Final = frozenset({"TaskTimedOut", "TaskDoesNotExist"})
"""Step Functions' two answers for a token that is no longer live.

Both mean the state has already left the wait, by the runner reporting first or by
the heartbeat expiring, so a failure arriving afterwards has nothing to do."""

ERROR_MAX_LENGTH: Final = 256
CAUSE_MAX_LENGTH: Final = 32768
"""What `SendTaskFailure` accepts on `error` and on `cause`. A stopped reason is far
shorter than either, but truncating here means an unusually long one fails the run
rather than failing the call that was meant to fail the run."""

LOG_CONTENT_TYPE: Final = "text/plain"
MAX_LOG_BYTES: Final = 50_000_000
MAX_OUTPUTS_BYTES: Final = 10_000_000
MAX_POLICY_RESULTS_BYTES: Final = 10_000_000
WORKDIR_CONTENT_TYPE: Final = "application/gzip"
"""A phase transcript is text, so fifty megabytes is far past any real run and
still small enough that a signed URL cannot be used to park a large object."""


class RunNotFoundError(Exception):
    """No run with that id."""


class PlanNotFoundError(Exception):
    """The run exists but has not uploaded its plan JSON yet."""


class ConfigVersionNotReadyError(Exception):
    """The config version exists but its tarball was never uploaded."""


class PendingRunRoleMissingError(Exception):
    """A run role check was asked for on a workspace with no staged role."""


class ArtifactTooLargeError(Exception):
    """The requested upload is above that artifact's byte ceiling."""


class StateKmsKeyMissingError(Exception):
    """The stack set no state KMS key ARN, so the backend block would be invalid."""


class ConfigVersionPlanOnlyError(Exception):
    """The config version may only be planned, so a run on it that could apply is refused.

    The message says why, in words a person can act on.
    """

    code: ClassVar[str] = CONFIG_VERSION_PLAN_ONLY_CODE


class DestroyPlanNotAllowedError(Exception):
    """A destroy run was asked for on a workspace with `allow_destroy_plan` off."""

    code: ClassVar[str] = DESTROY_PLAN_NOT_ALLOWED_CODE

    def __init__(self) -> None:
        """Carry the message both APIs show the caller."""
        super().__init__(
            "This workspace does not allow destroy plans. An admin has to turn on "
            "allow_destroy_plan before a destroy run can be created."
        )


class AutoApplyNotPermittedError(Exception):
    """The caller asked for a run that applies on its own without holding the power to apply."""


class RunNotConfirmableError(Exception):
    """The run is not waiting for a confirmation."""


class SavedPlanStaleError(RunNotConfirmableError):
    """The saved plan was made against a state that has since changed, so it was discarded."""


class WorkspaceBusyError(RunNotConfirmableError):
    """Another run is executing on the workspace, so a saved plan cannot apply yet."""


class RunNotCancellableError(Exception):
    """The run already finished, so there is nothing to stop."""


class RunNotDiscardableError(Exception):
    """The run is not at a point where a plan can be dropped."""


class PhaseMismatchError(Exception):
    """The reported phase is not the phase the run is in."""


def state_key(workspace_id: str) -> str:
    """The state object key for one workspace, which is why a rename is refused."""
    return f"workspaces/{workspace_id}/terraform.tfstate"


def plan_key(run_id: str) -> str:
    """The binary plan key for one run."""
    return f"runs/{run_id}/plan.tfplan"


def workdir_key(run_id: str) -> str:
    """The planned working directory archive for one run, which its apply restores."""
    return f"runs/{run_id}/workdir.tar.gz"


def plan_json_key(run_id: str) -> str:
    """The JSON plan key for one run."""
    return f"runs/{run_id}/plan.json"


def outputs_key(run_id: str) -> str:
    """The applied outputs key for one run, written once its apply succeeds."""
    return f"runs/{run_id}/outputs.json"


def policy_results_key(run_id: str) -> str:
    """The key of what the attached policy sets made of one run's plan."""
    return f"runs/{run_id}/policy-results.json"


def log_key(run_id: str, phase: Phase) -> str:
    """The uploaded transcript key for one phase of one run."""
    return f"runs/{run_id}/{phase}.log"


def live_log_key(run_id: str, phase: Phase) -> str:
    """The key of the growing copy of one phase's log, which the runner replaces while the phase runs."""
    return f"runs/{run_id}/{phase}.live.log"


def log_stream_name(run_id: str, phase: Phase) -> str:
    """The runner log stream for one phase of one run."""
    return f"{run_id}/{phase}"


def _runs(settings: Settings) -> Repository:
    """The runs table."""
    return repositories.runs(settings)


def _stepfunctions(settings: Settings) -> SFNClient:
    """A Step Functions client. Imported late so nothing connects at import."""
    return boto3.client("stepfunctions", region_name=settings.AWS_REGION_NAME or None)


def _logs(settings: Settings) -> CloudWatchLogsClient:
    """A CloudWatch Logs client. Imported late so nothing connects at import."""
    return boto3.client("logs", region_name=settings.AWS_REGION_NAME or None)


def _is_run_row(item: dict[str, Any]) -> bool:
    """Whether a row read from the runs table is a run rather than the semaphore.

    Every query in this module goes through the `by_workspace` GSI, and the
    semaphore row carries no `workspace_id`, so DynamoDB leaves it out of that
    index and it cannot be returned by any of them. This is the belt on top of
    that: if anything ever stamps a `workspace_id` onto the semaphore row it
    would appear in a workspace's list as a run with no status, and this keeps it
    out of every read path regardless. A speculative or triggered run slot row is kept
    out the same way.
    """
    run_id = str(item.get("run_id", ""))
    return run_id != SEMAPHORE_RUN_ID and not run_id.startswith((SPECULATIVE_SLOTS_PREFIX, RUN_TRIGGER_SLOT_PREFIX))


def semaphore_holders(*, settings: Settings | None = None) -> set[str]:
    """The run ids currently holding a concurrency slot, empty when the row is absent.

    The row is created by the state machine's first `AcquireSemaphore`, so a fresh
    environment has no row at all and that is not an error.
    """
    resolved = settings or get_settings()
    item = _runs(resolved).get({"run_id": SEMAPHORE_RUN_ID})
    if not item:
        return set()
    holders = item.get("holders")
    if not holders:
        return set()
    return {str(holder) for holder in holders}


def release_semaphore(run_id: str, *, settings: Settings | None = None) -> None:
    """Drop `run_id` from the concurrency semaphore's `holders` set.

    The mirror of the state machine's `ReleaseSemaphore`, for the paths that end a
    run without the execution reaching one: `StopExecution` kills the execution
    where it stands, so the release state never runs and the slot would be held
    forever. Unconditional and idempotent, so releasing a run that never held a
    slot, or releasing twice, is a no-op rather than a failure.
    """
    resolved = settings or get_settings()
    _runs(resolved).update(
        {"run_id": SEMAPHORE_RUN_ID},
        update_expression="DELETE holders :holder",
        expression_values={":holder": {run_id}},
    )


def prune_semaphore(*, settings: Settings | None = None) -> list[str]:
    """Drop every holder whose run is finished or gone, returning the ids dropped.

    The self healing pass. A holder leaks whenever a run ends without its execution
    reaching a release state, from a stopped execution, a lost execution or a
    partial failure, and a leaked holder costs a slot for good. Run before every
    start, so a stuck semaphore is fixed by starting any run.

    Cheap by construction: `holders` never exceeds the concurrency cap, so this is
    one read plus at most one write, and the per holder reads are point gets.
    """
    resolved = settings or get_settings()
    holders = semaphore_holders(settings=resolved)
    if not holders:
        return []

    stale: set[str] = set()
    for holder in holders:
        try:
            run = get_run(holder, settings=resolved)
        except RunNotFoundError:
            stale.add(holder)
            continue
        if str(run.get("status", "")) in TERMINAL_STATUSES:
            stale.add(holder)

    if not stale:
        return []

    _runs(resolved).update(
        {"run_id": SEMAPHORE_RUN_ID},
        update_expression="DELETE holders :holder",
        expression_values={":holder": stale},
    )
    _log.info(
        "Pruned stale concurrency semaphore holders.",
        extra={"event": "runs.semaphore.pruned", "run_ids": sorted(stale)},
    )
    return sorted(stale)


def is_plan_only(run: Mapping[str, Any]) -> bool:
    """Whether a run is speculative, so it never queues behind or blocks an applying run."""
    return bool(run.get("plan_only", False))


def speculative_slots_key(workspace_id: str) -> str:
    """The runs table key of `workspace_id`'s speculative plan slot row."""
    return f"{SPECULATIVE_SLOTS_PREFIX}{workspace_id}"


def speculative_cap(workspace: Mapping[str, Any]) -> int | None:
    """How many plan only runs may execute on this workspace at once, or `None` for no cap."""
    raw = workspace.get(SPECULATIVE_CAP_ATTRIBUTE)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        cap = int(raw)
    except (TypeError, ValueError):
        return None
    return cap if cap >= 1 else None


def speculative_slot_holders(workspace_id: str, *, settings: Settings | None = None) -> set[str]:
    """The plan only runs holding one of `workspace_id`'s speculative slots, empty when there is no row."""
    resolved = settings or get_settings()
    item = _runs(resolved).get({"run_id": speculative_slots_key(workspace_id)}, consistent=True)
    holders = (item or {}).get("holders")
    if not holders:
        return set()
    return {str(holder) for holder in holders}


def _acquire_speculative_slot(workspace_id: str, run_id: str, cap: int, *, settings: Settings) -> bool:
    """Take a speculative slot for `run_id` if one is free, returning whether it holds one.

    One conditional `ADD`, so two creates racing for the last slot cannot both win. A
    run that already holds a slot passes the condition again, which makes a retry safe.
    """
    try:
        _runs(settings).update(
            {"run_id": speculative_slots_key(workspace_id)},
            update_expression="ADD holders :holder",
            expression_values={":holder": {run_id}},
            condition=Attr("holders").not_exists() | Attr("holders").size().lt(cap) | Attr("holders").contains(run_id),
        )
    except ConditionFailed:
        return False
    return True


def release_speculative_slot(workspace_id: str, run_id: str, *, settings: Settings | None = None) -> None:
    """Free `run_id`'s speculative slot on `workspace_id`, if the workspace has a slot row.

    Idempotent, and conditional on the row existing, so ending a plan on a workspace
    that never set a cap writes nothing.
    """
    resolved = settings or get_settings()
    with contextlib.suppress(ConditionFailed):
        _runs(resolved).update(
            {"run_id": speculative_slots_key(workspace_id)},
            update_expression="DELETE holders :holder",
            expression_values={":holder": {run_id}},
            condition=Attr("run_id").exists(),
        )


def _prune_speculative_slots(workspace_id: str, *, settings: Settings) -> None:
    """Drop every speculative slot holder whose run is finished or gone.

    The slot row's own self healing pass, as `prune_semaphore` is for the semaphore:
    a holder leaks when a run ends without reaching `_after_ending`, and a leaked
    holder would cost the workspace a plan slot for good.
    """
    stale: set[str] = set()
    for holder in speculative_slot_holders(workspace_id, settings=settings):
        try:
            run = get_run(holder, consistent=True, settings=settings)
        except RunNotFoundError:
            stale.add(holder)
            continue
        if str(run.get("status", "")) in TERMINAL_STATUSES:
            stale.add(holder)
    if stale:
        _runs(settings).update(
            {"run_id": speculative_slots_key(workspace_id)},
            update_expression="DELETE holders :holder",
            expression_values={":holder": stale},
        )


def is_parked_saved_plan(run: Mapping[str, Any]) -> bool:
    """Whether a run is a saved plan waiting for its apply, which holds neither the queue nor the lock."""
    return bool(run.get("save_plan", False)) and str(run.get("status", "")) in CONFIRMABLE_STATUSES


def active_run(
    workspace_id: str,
    *,
    statuses: frozenset[str] = ACTIVE_STATUSES,
    settings: Settings | None = None,
) -> dict[str, Any] | None:
    """The run currently holding `workspace_id`'s slot, if any.

    Reads newest first and returns the first matching row, so a workspace with a
    long history costs one page rather than a full partition scan. A plan only run
    and a parked saved plan never hold the slot, so both are passed over.

    `statuses` defaults to every status that occupies the slot, which is what a new
    run asks about. Promotion passes `EXECUTING_STATUSES` instead, because the runs
    it is choosing between are themselves `pending`.
    """
    resolved = settings or get_settings()
    for run in _slot_holders(workspace_id, settings=resolved):
        if str(run.get("status", "")) in statuses:
            return run
    return None


def _holds_slot(run: Mapping[str, Any]) -> bool:
    """Whether a run occupies its workspace's one applying slot, waiting for it included.

    Args:
        run: A row read from the runs table.

    Returns:
        True for a run that can apply, has not ended and is not a parked saved plan.
    """
    return (
        str(run.get("status", "")) in ACTIVE_STATUSES and not is_plan_only(dict(run)) and not is_parked_saved_plan(run)
    )


def _slot_holders(workspace_id: str, *, settings: Settings) -> Iterator[dict[str, Any]]:
    """The runs holding or queued for the workspace's applying slot, newest first.

    The index is eventually consistent, so it can still show a run that ended a moment
    ago as executing. Trusting it there would skip the promotion that ending owes the
    queue, and nothing else would start the queued run. Each match is therefore read
    again strongly and dropped when it no longer holds the slot. A terminal status is
    final, so a row the index already shows ended needs no second read.

    Args:
        workspace_id: The workspace whose runs to read.
        settings: The settings the reads use.

    Yields:
        Each run's current row.
    """
    for item in iter_all(
        _runs(settings).query_pages(
            Key("workspace_id").eq(workspace_id),
            index_name=RUNS_BY_WORKSPACE_INDEX,
            ascending=False,
        ),
        reason="lookup-without-index",
    ):
        if not _is_run_row(item) or not _holds_slot(item):
            continue
        with contextlib.suppress(RunNotFoundError):
            current = get_run(str(item["run_id"]), consistent=True, settings=settings)
            if _holds_slot(current):
                yield current


def _queued_runs(workspace_id: str, *, settings: Settings) -> list[dict[str, Any]]:
    """The workspace's `pending` queued runs, oldest first, so the queue is FIFO."""
    return [
        item
        for item in iter_all(
            _runs(settings).query_pages(
                Key("workspace_id").eq(workspace_id),
                index_name=RUNS_BY_WORKSPACE_INDEX,
                ascending=True,
            ),
            reason="completeness-check",
        )
        if _is_run_row(item) and str(item.get("status", "")) == "pending" and item.get("queued_behind")
    ]


def _workspace_for_run(workspace_id: str, *, is_destroy: bool, settings: Settings) -> dict[str, Any]:
    """The workspace a new run is created on, refusing a destroy run it does not allow.

    Args:
        workspace_id: The workspace the run names.
        is_destroy: Whether the run destroys the whole workspace. The read is then consistent.
        settings: The resolved deployment settings.

    Returns:
        The stored workspace row.

    Raises:
        WorkspaceNotFoundError: No such workspace.
        DestroyPlanNotAllowedError: A destroy run on a workspace that does not allow them.
    """
    workspace = workspace_reads.get_workspace(workspace_id, settings=settings, consistent=is_destroy)
    if is_destroy and not workspace_reads.allows_destroy_plan(workspace):
        raise DestroyPlanNotAllowedError
    return workspace


def create_run(  # noqa: PLR0913, C901
    payload: dict[str, Any],
    *,
    actor: Mapping[str, Any] | None,
    run_id: str | None = None,
    source: str = "api",
    vcs: Mapping[str, Any] | None = None,
    triggered_by: Mapping[str, Any] | None = None,
    created_by: provenance.Provenance | None = None,
    may_apply: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Create a run, starting it or queueing it behind the workspace's active one.

    A plan only run never queues: it starts at once, limited only by the semaphore.

    Validates the workspace and the config version before writing anything, so a
    run never exists against a config version that was never uploaded.

    The config version is read through `app.common.workspaces.reads`, which never
    writes: this function runs under the runs role, whose grant on the workspaces,
    variables and config-versions tables is read only by design, so the
    reconciliation against the bucket must not write the `uploaded` flip back. The
    workspaces domain owns that write and persists it on its own reads.

    The run keeps the role ARN it was created with, so the run role check can tell
    which role a run's AssumeRole outcome belongs to. A `run_role_check` run takes
    the workspace's staged `pending_run_role_arn` instead, is always plan only, and
    is the one run that assumes that role before the workspace switches to it.

    A destroy run, plan only or not, is refused while the workspace has
    `allow_destroy_plan` off. That workspace read is consistent, so a guard turned on a
    moment ago already holds.

    Returns the stored run.

    Args:
        payload: The validated create body.
        actor: Who triggered this run, derived from the request's claims by the
            route, or `None` when the claims named no subject, which stores no
            actor rather than inventing one.
        run_id: The id to store under, for a caller that needs the create to be
            idempotent. A fresh ULID otherwise. The put is conditional, so a
            second create with the same id raises `ConditionFailed`.
        source: What started the run, `api`, `vcs_push`, `vcs_pr` or `run_trigger`.
        vcs: The commit a VCS run came from, stored as the run's `vcs` block.
        triggered_by: For a `run_trigger` run, the upstream applies that queued it, by upstream run id.
        created_by: The principal and credential id that created the run, stored as `created_by`.
            Only ids are kept, never a secret or anything derived from one.
        may_apply: Whether the creator may apply: a request's caller holding `runs:apply`, or a
            signed push to the tracked branch. Without it the run never applies on its own, so
            a workspace that auto-applies leaves it waiting for a confirmation.
        settings: Overrides the resolved settings, for the suite.

    Raises:
        WorkspaceNotFoundError: No such workspace.
        DestroyPlanNotAllowedError: A destroy run on a workspace that does not allow them.
        AutoApplyNotPermittedError: The payload asks to auto-apply and `may_apply` is false.
        RunRoleMissingError: The workspace has no run role, so nothing could be assumed.
        PendingRunRoleMissingError: A run role check on a workspace with no staged role.
        ConfigVersionNotFoundError: No such config version on that workspace.
        ConfigVersionNotReadyError: The tarball was never uploaded.
        InvalidRunOptionsError: A target, replacement, refresh flag or run variable is malformed.
        ConfigVersionPlanOnlyError: The run is not plan only and its config version may only
            be planned, as `apply_refusal` decides.
    """
    resolved = settings or get_settings()
    workspace_id = str(payload["workspace_id"])
    config_version_id = str(payload["config_version_id"])

    role_check = bool(payload.get("run_role_check", False))
    options = {} if role_check else run_options.parse(payload)
    is_destroy = not role_check and bool(payload.get("is_destroy", False))
    workspace = _workspace_for_run(workspace_id, is_destroy=is_destroy, settings=resolved)
    auto_apply = _authorized_auto_apply(payload, workspace, may_apply=may_apply)
    role_arn = str(workspace.get("pending_run_role_arn" if role_check else "run_role_arn", "") or "")
    if not role_arn and role_check:
        raise PendingRunRoleMissingError(workspace_id)
    if not role_arn:
        raise workspace_reads.RunRoleMissingError(workspace_id)
    config_version = workspace_reads.get_config_version(
        workspace_id,
        config_version_id,
        settings=resolved,
    )
    if str(config_version.get("status", "")) != "uploaded":
        raise ConfigVersionNotReadyError(config_version_id)

    run_id = run_id or f"{RUN_ID_PREFIX}{new_ulid()}"
    timestamp = now_iso()
    plan_only = role_check or bool(payload.get("plan_only", False))
    if not plan_only:
        _refuse_unapplicable(config_version, workspace, actor=actor)
    blocking = None if plan_only else active_run(workspace_id, settings=resolved)
    cap = speculative_cap(workspace) if plan_only else None
    save_plan = not plan_only and bool(payload.get("save_plan", False))
    item: dict[str, Any] = {
        "run_id": run_id,
        "workspace_id": workspace_id,
        "config_version_id": config_version_id,
        "collection": RUNS_COLLECTION,
        "status": "pending",
        "plan_only": plan_only,
        "auto_apply": auto_apply
        and not plan_only
        and not save_plan
        and not role_check
        and source in AUTO_APPLY_SOURCES,
        AUTO_APPLY_AUTHORIZED_ATTRIBUTE: may_apply,
        "is_destroy": is_destroy,
        "message": str(payload.get("message", "")),
        "run_role_arn": role_arn,
        "source": source,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    plan_role_arn = (
        aws_connect.staged_plan_role(workspace, role_arn)
        if role_check
        else str(workspace.get(aws_connect.PLAN_ROLE_ATTRIBUTE) or "")
    )
    if plan_role_arn:
        item["plan_role_arn"] = plan_role_arn
    item.update(run_options.stored(options, workspace_id=workspace_id, run_id=run_id, settings=resolved))
    if role_check:
        item["run_role_check"] = True
    if not role_check and (isinstance(payload.get("auto_apply"), bool) or save_plan):
        item[AUTO_APPLY_OVERRIDE_ATTRIBUTE] = True
    if save_plan:
        item["save_plan"] = True
    if vcs is not None:
        item["vcs"] = {key: value for key, value in vcs.items() if value is not None}
    item.update(
        {name: dict(value) for name, value in (("actor", actor), ("triggered_by", triggered_by)) if value is not None}
    )
    if created_by is not None:
        item[provenance.PROVENANCE_FIELD] = dict(created_by)
    if blocking is not None:
        item["queued_behind"] = str(blocking["run_id"])

    _runs(resolved).put(item, condition=Attr("run_id").not_exists())

    if blocking is not None:
        return _start_if_unblocked(item, str(blocking["run_id"]), settings=resolved)
    return _start_or_queue_speculative(item, cap, settings=resolved)


def _start_if_unblocked(item: dict[str, Any], blocking_id: str, *, settings: Settings) -> dict[str, Any]:
    """Dispatch a run just stored as queued when the run it queued behind has already ended.

    The blocker can end between the check that found it and the put that stored this
    run. Its ending then promoted a queue this run was not in yet, and no later ending
    would start it. Reading the blocker again after the put closes that gap: an ending
    before this read is seen here, and one after it finds this run in the queue.

    Args:
        item: The run as it was stored, with `queued_behind` set.
        blocking_id: The run it was queued behind.
        settings: The settings the reads and writes use.

    Returns:
        The stored run, started when nothing is ahead of it any more.
    """
    try:
        if _holds_slot(get_run(blocking_id, consistent=True, settings=settings)):
            return item
    except RunNotFoundError:
        pass
    return dispatch_pending_run(str(item["run_id"]), settings=settings)


def dispatch_pending_run(run_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    """Start a pending run unless something is legitimately ahead of it.

    Safe to call on any run at any time. One that already left `pending` is returned
    untouched, and one that still has to wait keeps waiting. A run that can apply waits
    for any executing applying run and for every older pending one, and its
    `queued_behind` is refreshed to name the run it is really behind. A plan only run
    waits only when its workspace's speculative cap has no slot left.

    Args:
        run_id: The run to dispatch.
        settings: Overrides the resolved settings, for the suite.

    Returns:
        The run as it now stands, still `pending` when it has to wait.

    Raises:
        RunNotFoundError: No such run.
        ClientError: Step Functions refused the start.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, consistent=True, settings=resolved)
    if str(run.get("status", "")) != "pending":
        return run
    workspace_id = str(run["workspace_id"])
    if is_plan_only(run):
        return _dispatch_speculative(run, settings=resolved)
    ahead = next(
        (
            str(other["run_id"])
            for other in _slot_holders(workspace_id, settings=resolved)
            if str(other["run_id"]) != run_id
            and (str(other["status"]) in EXECUTING_STATUSES or str(other["run_id"]) < run_id)
        ),
        None,
    )
    if ahead is None:
        return start_run(run_id, settings=resolved)
    if run.get("queued_behind") != ahead:
        with contextlib.suppress(RunNotFoundError):
            return _update_run(
                run_id, {"queued_behind": ahead}, settings=resolved, expected_statuses=frozenset({"pending"})
            )
        return get_run(run_id, consistent=True, settings=resolved)
    return run


def _dispatch_speculative(run: dict[str, Any], *, settings: Settings) -> dict[str, Any]:
    """Start a pending plan only run when its workspace's speculative cap allows one more.

    Args:
        run: The pending run's current row.
        settings: The settings the reads and writes use.

    Returns:
        The run as it now stands, still `pending` when no slot is free.
    """
    workspace_id = str(run["workspace_id"])
    run_id = str(run["run_id"])
    cap = _current_speculative_cap(workspace_id, settings=settings)
    if cap is None:
        return start_run(run_id, settings=settings)
    _prune_speculative_slots(workspace_id, settings=settings)
    if not _acquire_speculative_slot(workspace_id, run_id, cap, settings=settings):
        return run
    try:
        return start_run(run_id, settings=settings)
    except Exception:
        release_speculative_slot(workspace_id, run_id, settings=settings)
        raise


def _start_or_queue_speculative(item: dict[str, Any], cap: int | None, *, settings: Settings) -> dict[str, Any]:
    """Start a stored run that queues behind no applying run, or queue a plan only one past its cap.

    With no cap, which is every applying run and a plan on an uncapped workspace, the
    run simply starts. On a capped workspace the run is stored before it asks for a
    slot, so a plan that ends while this one is deciding already sees it pending. A run
    that finds no slot is marked queued and then asks the queue to move, which covers a
    slot that freed between its ask and the mark. A run waiting behind earlier queued
    plans queues too, so the queue stays FIFO.
    """
    workspace_id = str(item["workspace_id"])
    run_id = str(item["run_id"])
    if cap is None:
        return start_run(run_id, settings=settings)
    _prune_speculative_slots(workspace_id, settings=settings)
    waiting = [run for run in _queued_runs(workspace_id, settings=settings) if is_plan_only(run)]
    if not waiting and _acquire_speculative_slot(workspace_id, run_id, cap, settings=settings):
        return start_run(run_id, settings=settings)
    holders = speculative_slot_holders(workspace_id, settings=settings)
    ahead = max(holders) if holders else str(waiting[-1]["run_id"]) if waiting else speculative_slots_key(workspace_id)
    with contextlib.suppress(RunNotFoundError):
        _update_run(run_id, {"queued_behind": ahead}, settings=settings, expected_statuses=frozenset({"pending"}))
    _promote_speculative_queue(workspace_id, settings=settings)
    return get_run(run_id, consistent=True, settings=settings)


def _vcs_block(config_version: Mapping[str, Any]) -> Mapping[str, Any]:
    """The commit block a VCS config version carries, empty for an uploaded one.

    Args:
        config_version: The stored config version row.

    Returns:
        The row's `vcs` mapping, or an empty mapping when it has none.
    """
    vcs = config_version.get("vcs")
    if isinstance(vcs, Mapping):
        return vcs
    return {}


def _other_repository(vcs: Mapping[str, Any], workspace: Mapping[str, Any]) -> str | None:
    """The repository a VCS config version came from when it is not the workspace's, else `None`.

    The GitHub repository id decides when both the version and the workspace record
    one, so a renamed repository still matches and a new one taking over the old
    name does not. Otherwise the names are compared, ignoring case. A version that
    records no repository name to compare counts as another repository's, since
    nothing shows it came from the workspace's.

    Args:
        vcs: The config version's commit block.
        workspace: The workspace the run is for.

    Returns:
        The version's repository name, its id when it records no name, or `(unknown)`
        when it records neither, unless it matches the workspace's binding; `None`
        when it matches.
    """
    repository_id = str(vcs.get("repository_id") or "")
    repository = str(vcs.get("repo") or "")
    bound_id = str(workspace.get("vcs_repository_id") or "")
    if repository_id and bound_id:
        return None if repository_id == bound_id else repository or repository_id
    if not repository:
        return repository_id or "(unknown)"
    if workspace_vcs.repo_key(repository) == workspace_vcs.repo_key(str(workspace.get("vcs_repo") or "")):
        return None
    return repository


def apply_refusal(config_version: Mapping[str, Any], workspace: Mapping[str, Any]) -> str | None:  # noqa: PLR0911
    """Why a run that could apply may not use this config version, or `None` when it may.

    Only code that reached the workspace's tracked branch of the workspace's own
    repository may apply. A speculative config version, one ingested from a pull
    request, one ingested from another repository, one that records no repository, one
    ingested from a push to any other branch, and one uploaded through the API to a workspace bound to a repository
    can only be planned, whatever the caller asks for and through whichever API it
    asks.

    Args:
        config_version: The stored config version row the run names.
        workspace: The workspace the run is for.

    Returns:
        The message a refusal carries, or `None` when an apply-capable run may use it.
    """
    if bool(config_version.get("speculative", False)):
        return "That configuration version is speculative, so a run on it can only plan."
    vcs = _vcs_block(config_version)
    pr_number = vcs.get("pr_number")
    if pr_number:
        return (
            f"That configuration version came from pull request #{pr_number}, so a run on it can only plan. "
            "Merge the pull request to apply it."
        )
    source = str(config_version.get("source", ""))
    if source == workspace_reads.CONFIG_SOURCE_VCS_PR:
        return (
            "That configuration version came from a pull request, so a run on it can only plan. "
            "Merge the pull request to apply it."
        )
    if source not in VCS_CONFIG_SOURCES and not vcs:
        if workspace.get("vcs_repo"):
            return (
                "That configuration version was uploaded, and this workspace applies only what its "
                "repository's tracked branch holds, so a run on it can only plan."
            )
        return None
    repository = _other_repository(vcs, workspace)
    if repository is not None:
        return (
            f"That configuration version came from repository {repository}, not the workspace's repository "
            f"{workspace.get('vcs_repo') or '(none)'}, so a run on it can only plan."
        )
    branch = str(vcs.get("branch") or "")
    tracked = str(workspace.get("tracked_branch") or "")
    if branch and branch == tracked:
        return None
    return (
        f"That configuration version came from branch {branch or '(unknown)'}, not the workspace's tracked "
        f"branch {tracked or '(none)'}, so a run on it can only plan."
    )


def _refuse_unapplicable(
    config_version: Mapping[str, Any],
    workspace: Mapping[str, Any],
    *,
    actor: Mapping[str, Any] | None,
) -> None:
    """Raise when an apply-capable run names a config version that may only be planned.

    Args:
        config_version: The stored config version row the run names.
        workspace: The workspace the run is for.
        actor: Who asked for the run, recorded on the refusal's log line.

    Raises:
        ConfigVersionPlanOnlyError: `apply_refusal` gave a reason.
    """
    refusal = apply_refusal(config_version, workspace)
    if refusal is None:
        return
    _log.warning(
        "Refused an apply-capable run on a plan only config version.",
        extra={
            "event": APPLY_REFUSED_EVENT,
            "workspace_id": str(workspace.get("workspace_id", "")),
            "config_version_id": str(config_version.get("config_version_id", "")),
            "actor_id": str((actor or {}).get("id", "")),
        },
    )
    raise ConfigVersionPlanOnlyError(refusal)


def _refuse_unconfirmable(
    run: Mapping[str, Any],
    *,
    actor: Mapping[str, Any] | None,
    settings: Settings,
) -> None:
    """Raise when confirming this run would apply a config version that may only be planned.

    A config version or workspace that can no longer be read is refused too, since
    nothing then shows the code is the tracked branch's.

    Args:
        run: The stored run row about to be confirmed.
        actor: Who asked for the confirmation, recorded on the refusal's log line.
        settings: The settings the reads use.

    Raises:
        ConfigVersionPlanOnlyError: The config version may only be planned, or is gone.
    """
    workspace_id = str(run.get("workspace_id", ""))
    config_version_id = str(run.get("config_version_id", ""))
    try:
        workspace = workspace_reads.get_workspace(workspace_id, settings=settings)
        config_version = workspace_reads.get_config_version(workspace_id, config_version_id, settings=settings)
    except (workspace_reads.WorkspaceNotFoundError, workspace_reads.ConfigVersionNotFoundError) as error:
        msg = "That run's configuration version can no longer be read, so it cannot be applied."
        raise ConfigVersionPlanOnlyError(msg) from error
    _refuse_unapplicable(config_version, workspace, actor=actor)


def _requested_auto_apply(payload: Mapping[str, Any], workspace: Mapping[str, Any]) -> bool:
    """Whether the run asks to apply on its own: the payload's own choice, else the workspace's.

    The cloud block sends `auto-apply` with every run, true for `-auto-approve`, and
    on HCP that choice overrides the workspace, so a prompted `terraform apply` on an
    auto-apply workspace still waits for its answer.
    """
    requested = payload.get("auto_apply")
    if isinstance(requested, bool):
        return requested
    return bool(workspace.get("auto_apply", False))


def _authorized_auto_apply(payload: Mapping[str, Any], workspace: Mapping[str, Any], *, may_apply: bool) -> bool:
    """Whether the run applies on its own, once its creator's power to apply is counted.

    Args:
        payload: The create body.
        workspace: The workspace the run is for.
        may_apply: Whether the creator may apply.

    Returns:
        The request's choice or else the workspace's setting, and always false for a creator
        who may not apply.

    Raises:
        AutoApplyNotPermittedError: The payload itself asks to auto-apply and the creator may not apply.
    """
    if not _requested_auto_apply(payload, workspace):
        return False
    if not may_apply and payload.get("auto_apply") is True:
        msg = "Auto-approving a run needs the runs:apply scope."
        raise AutoApplyNotPermittedError(msg)
    return may_apply


def _creator_could_apply(run: Mapping[str, Any]) -> bool:
    """Whether the run's creator held the power to apply when they created it.

    A run stored before this was recorded counts only when a push created it, since no
    request can create one of those. Any other such run waits for a person.

    Args:
        run: The stored run row.

    Returns:
        Whether the run may be applied on its creator's authority.
    """
    recorded = run.get(AUTO_APPLY_AUTHORIZED_ATTRIBUTE)
    if recorded is None:
        return str(run.get("source", "api")) == "vcs_push"
    return bool(recorded)


def start_run(run_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    """Start this run's execution and move it to `planning`.

    A run that already carries an `execution_arn` is returned untouched, since
    starting it again would hit `ExecutionAlreadyExists` on the name, which is
    the run id.

    No run token is minted here. A token on the execution input would be
    written into the execution history, so the runner task instead trades its
    signed task identity for one at `POST /runs/{id}/runner-token`
    (`runner_tokens.exchange`), which stores its hash on the row.

    The semaphore is pruned immediately before the start, so a slot leaked by any
    cause heals itself the next time someone starts a run rather than sitting in
    `AcquireSemaphore` retrying for an hour. It runs before rather than after
    because this run is about to contend for a slot itself.

    The read is strongly consistent because `create_run` calls this straight
    after its put, which an eventually consistent read can miss.

    Only a `pending` run starts, and the write that moves it to `planning` is
    conditional on that too. The run can be cancelled, or its execution can fail and
    mark it errored, between the read and the write. Writing `planning` over that
    ending would leave a run that never ends and holds its workspace's queue.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, consistent=True, settings=resolved)
    if run.get("execution_arn") or str(run.get("status", "")) != "pending":
        return run

    execution_arn = ""
    if resolved.RUN_STATE_MACHINE_ARN:
        prune_semaphore(settings=resolved)
        started = _stepfunctions(resolved).start_execution(
            stateMachineArn=resolved.RUN_STATE_MACHINE_ARN,
            name=run_id,
            input=json.dumps(
                {
                    "run_id": run_id,
                    "workspace_id": str(run["workspace_id"]),
                    "plan_only": bool(run.get("plan_only", False)),
                }
            ),
        )
        execution_arn = str(started.get("executionArn", ""))

    try:
        return _update_run(
            run_id,
            {
                "status": "planning",
                "started_at": now_iso(),
                "execution_arn": execution_arn,
                "queued_behind": None,
            },
            settings=resolved,
            expected_statuses=frozenset({"pending"}),
        )
    except RunNotFoundError:
        return _start_overtaken(run_id, execution_arn, settings=resolved)


def _start_overtaken(run_id: str, execution_arn: str, *, settings: Settings) -> dict[str, Any]:
    """Settle a start whose run left `pending` before the start was recorded.

    A concurrent start used the same execution name, so it reached the same execution
    and there is nothing to undo. A cancel saw no execution to stop, so the one just
    started is stopped here and any semaphore slot it took is released.

    Args:
        run_id: The run that was being started.
        execution_arn: The execution the start returned, empty when none is configured.
        settings: The settings the calls use.

    Returns:
        The run as it now stands.
    """
    current = get_run(run_id, consistent=True, settings=settings)
    if execution_arn and str(current.get("status", "")) == "cancelled" and not current.get("execution_arn"):
        _stepfunctions(settings).stop_execution(
            executionArn=execution_arn,
            error="RunCancelled",
            cause=f"{run_id} was cancelled while it was starting.",
        )
        release_semaphore(run_id, settings=settings)
    return current


def _update_run(
    run_id: str,
    changes: dict[str, Any],
    *,
    settings: Settings,
    expected_statuses: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Apply `changes` to one run, optionally only from an expected status.

    A `None` value removes the attribute, which is how `queued_behind` clears when
    a queued run starts. The status guard makes every transition a conditional
    write, so two concurrent confirms cannot both advance the same run.

    The placeholders carry a `set_`/`:s` prefix because boto3 serialises the
    `ConditionExpression` into the same name and value maps as this
    `UpdateExpression`, numbering its own from `#n0` and `:v0`. A bare `:v0` here
    is silently overwritten by the condition's, which writes the guard's status
    string into whichever attribute sorted first.
    """
    sets: list[str] = []
    removes: list[str] = []
    values: dict[str, Any] = {}
    names: dict[str, str] = {}
    for index, (field, value) in enumerate(sorted(changes.items())):
        placeholder = f"#set_{index}"
        names[placeholder] = field
        if value is None:
            removes.append(placeholder)
            continue
        sets.append(f"{placeholder} = :s{index}")
        values[f":s{index}"] = value

    names["#set_updated"] = "updated_at"
    sets.append("#set_updated = :s_updated")
    values[":s_updated"] = now_iso()

    expression = "SET " + ", ".join(sets)
    if removes:
        expression += " REMOVE " + ", ".join(removes)

    condition: Any = Attr("run_id").exists()
    if expected_statuses is not None:
        ordered = sorted(expected_statuses)
        allowed: Any = Attr("status").eq(ordered[0])
        for status in ordered[1:]:
            allowed = allowed | Attr("status").eq(status)
        condition = condition & allowed

    try:
        result = _runs(settings).update(
            {"run_id": run_id},
            update_expression=expression,
            expression_values=values,
            expression_names=names,
            condition=condition,
            return_values="ALL_NEW",
        )
    except ConditionFailed as error:
        raise RunNotFoundError(run_id) from error
    return dict(result or {})


def get_run(run_id: str, *, consistent: bool = False, settings: Settings | None = None) -> dict[str, Any]:
    """One run by id.

    The concurrency semaphore shares this table under the reserved `run-semaphore`
    key, so asking for it is a 404 rather than a row that would be rendered as a
    run with no workspace or status. The route's path pattern already rejects the
    id, and this makes the service itself safe to call from anywhere.

    `consistent` asks for a strongly consistent read, for a caller that reads a
    row it has just written, which an eventually consistent read can miss.

    Raises:
        RunNotFoundError: No such run, or the reserved semaphore or slot key.
    """
    resolved = settings or get_settings()
    if run_id == SEMAPHORE_RUN_ID or run_id.startswith(SPECULATIVE_SLOTS_PREFIX):
        raise RunNotFoundError(run_id)
    item = _runs(resolved).get({"run_id": run_id}, consistent=consistent)
    if not item:
        raise RunNotFoundError(run_id)
    return dict(item)


def list_runs(workspace_id: str, *, settings: Settings | None = None) -> list[dict[str, Any]]:
    """One workspace's runs, newest first, never the semaphore row.

    Raises:
        WorkspaceNotFoundError: No such workspace, which is a 404 rather than an empty list.
    """
    resolved = settings or get_settings()
    workspace_reads.get_workspace(workspace_id, settings=resolved)
    return [
        dict(item)
        for item in iter_all(
            _runs(resolved).query_pages(
                Key("workspace_id").eq(workspace_id),
                index_name=RUNS_BY_WORKSPACE_INDEX,
                ascending=False,
            ),
            reason="lookup-without-index",
        )
        if _is_run_row(item)
    ]


def list_project_runs(
    project_id: str,
    *,
    limit: int = DEFAULT_RUN_PAGE_SIZE,
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """The newest runs across one project's workspaces, newest first, at most `limit`.

    One bounded read per workspace in the project, merged by creation. A project
    that holds nothing, or does not exist, has no runs.
    """
    resolved = settings or get_settings()
    merged: list[dict[str, Any]] = []
    for workspace_id in project_workspace_ids(project_id, settings=resolved):
        page = _runs(resolved).query(
            Key("workspace_id").eq(workspace_id),
            index_name=RUNS_BY_WORKSPACE_INDEX,
            limit=limit + 1,
            ascending=False,
        )
        merged.extend(dict(item) for item in page.items if _is_run_row(item))
    merged.sort(key=lambda item: (str(item.get("created_at", "")), str(item.get("run_id", ""))), reverse=True)
    return merged[:limit]


def list_all_runs(
    *,
    limit: int = DEFAULT_RUN_PAGE_SIZE,
    cursor: str | None = None,
    settings: Settings | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """One page of every workspace's runs, newest first, off `by_recency`.

    The cursor is the `run_id` of the last run on the previous page. The partition
    is fixed here and never read from the cursor, so a cursor can only position a
    read inside this list.

    Returns:
        The page's runs and the cursor continuing it, `None` on the last page.
    """
    resolved = settings or get_settings()
    start_key = None if cursor is None else {"collection": RUNS_COLLECTION, "run_id": cursor}
    page = _runs(resolved).query(
        Key("collection").eq(RUNS_COLLECTION),
        index_name=RUNS_BY_RECENCY_INDEX,
        limit=limit,
        start_key=start_key,
        ascending=False,
    )
    items = [dict(item) for item in page.items if _is_run_row(item)]
    last = page.last_evaluated_key
    return items, None if last is None else str(last["run_id"])


def _moved_by(status: str, who: provenance.Provenance | None) -> dict[str, Any]:
    """The `status_moved_by` change for a status move a signed-in request made, empty for none.

    Args:
        status: The status the request moves the run to.
        who: The request's provenance, or `None` when no request made the move.

    Returns:
        The attribute to write in the same update as the status, or nothing.
    """
    if who is None:
        return {}
    return {provenance.MOVED_BY_FIELD: dict(provenance.moved_by(status, who))}


def decision(action: str, actor: Mapping[str, Any] | None, comment: str) -> dict[str, Any]:
    """The record of who confirmed or discarded a run, when, and what they said.

    Stored once on the run as `decision`, which the run page's timeline renders the
    way HCP Terraform shows a confirmation or discard with its comment.
    """
    recorded: dict[str, Any] = {"action": action, "at": now_iso()}
    if actor is not None:
        recorded["actor"] = dict(actor)
    if comment.strip():
        recorded["comment"] = comment.strip()
    return recorded


def confirm_run(
    run_id: str,
    *,
    actor: Mapping[str, Any] | None = None,
    comment: str = "",
    moved_by: provenance.Provenance | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Confirm a planned run, releasing the state machine's confirmation wait.

    The status moves first, conditionally, and `SendTaskSuccess` follows. Doing it
    in that order means a duplicate confirm loses the conditional write and never
    reaches Step Functions, which would otherwise reject the second token anyway
    but only after the caller was told it succeeded. The decision, with its actor
    and optional comment, is written in the same conditional update.

    A saved plan is checked first: one whose state moved on is discarded, and one
    whose workspace has another run executing waits for it.

    The config version is checked again with `apply_refusal`, so a run created before
    that check existed, or whose workspace has since been bound to a repository or
    moved its tracked branch, never applies code that may only be planned.

    `moved_by`, the confirming request's provenance, is stored as `status_moved_by`
    in the same update, so the status change's audit event names the credential.

    Raises:
        RunNotFoundError: No such run.
        RunNotConfirmableError: The run is not awaiting a confirmation.
        ConfigVersionPlanOnlyError: The run's config version may only be planned.
        SavedPlanStaleError: The saved plan's state changed, so it was discarded.
        WorkspaceBusyError: Another run is executing on the saved plan's workspace.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, settings=resolved)
    if str(run.get("status", "")) not in CONFIRMABLE_STATUSES:
        raise RunNotConfirmableError(run_id)
    token = str(run.get("confirm_task_token", ""))
    if not token:
        raise RunNotConfirmableError(run_id)
    _refuse_unconfirmable(run, actor=actor, settings=resolved)
    if is_parked_saved_plan(run):
        if discard_if_stale(run, settings=resolved) is not None:
            raise SavedPlanStaleError(run_id)
        if active_run(str(run["workspace_id"]), statuses=EXECUTING_STATUSES, settings=resolved) is not None:
            raise WorkspaceBusyError(run_id)

    changes: dict[str, Any] = {
        "status": "applying",
        "confirm_task_token": None,
        "decision": decision("confirmed", actor, comment),
    }
    changes.update(_moved_by("applying", moved_by))
    try:
        updated = _update_run(
            run_id,
            changes,
            settings=resolved,
            expected_statuses=frozenset(CONFIRMABLE_STATUSES),
        )
    except RunNotFoundError as error:
        raise RunNotConfirmableError(run_id) from error

    _stepfunctions(resolved).send_task_success(
        taskToken=token,
        output=json.dumps({"run_id": run_id, "confirmed": True}),
    )
    return updated


def _destroys_resources(run: Mapping[str, Any]) -> bool:
    """Whether applying the run would destroy anything.

    Args:
        run: The stored run, with the counts its plan reported.

    Returns:
        True for a destroy run, and for any run whose plan counted a destroy, which a
        replacement does.
    """
    changes = run.get("changes") or {}
    return bool(run.get("is_destroy", False)) or int(changes.get("destroy", 0) or 0) > 0


def auto_apply_eligible(run: Mapping[str, Any], *, settings: Settings | None = None) -> bool:  # noqa: PLR0911
    """Whether the control plane may confirm this run itself.

    The run must have been created to auto-apply, which already excludes plan only,
    pull request and role check runs, must still be one of those sources and not
    plan only, and must be waiting on a confirmation, which an errored plan never
    reaches. The workspace must still have auto-apply on, so turning it off stops a
    run that is planning now from applying, unless the run's creator chose
    auto-apply itself, as `terraform apply -auto-approve` does. A workspace with
    `auto_apply_hold_destroys` on leaves a run that destroys anything for a person, with
    the same exception. The run's creator must have held the power to apply, so no later
    change to the run or its workspace turns `runs:write` into an apply.
    """
    if not bool(run.get("auto_apply", False)) or not _creator_could_apply(run):
        return False
    if bool(run.get("plan_only", False)) or bool(run.get("run_role_check", False)):
        return False
    if str(run.get("source", "api")) not in AUTO_APPLY_SOURCES:
        return False
    if str(run.get("status", "")) not in CONFIRMABLE_STATUSES:
        return False
    if bool(run.get(AUTO_APPLY_OVERRIDE_ATTRIBUTE, False)):
        return True
    try:
        workspace = workspace_reads.get_workspace(str(run["workspace_id"]), settings=settings or get_settings())
    except workspace_reads.WorkspaceNotFoundError:
        return False
    if bool(workspace.get("auto_apply_hold_destroys", False)) and _destroys_resources(run):
        return False
    return bool(workspace.get("auto_apply", False))


def auto_confirm_run(run_id: str, *, settings: Settings | None = None) -> dict[str, Any] | None:
    """Confirm a run as the system when its workspace auto-applies, or leave it for a person.

    Called once the confirmation task token has landed, since there is nothing to
    confirm before. The decision names `AUTO_APPLY_ACTOR`, and the confirmation is
    logged under `runs.run.auto_applied`.

    A run that is not eligible is returned untouched as `None`. If Step Functions
    refuses the confirmation, the run goes back to awaiting a person with its token
    and with `auto_apply` cleared, so it shows as held rather than applying.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, consistent=True, settings=resolved)
    if not auto_apply_eligible(run, settings=resolved):
        if bool(run.get("auto_apply", False)) and str(run.get("status", "")) in CONFIRMABLE_STATUSES:
            _update_run(
                run_id,
                {"auto_apply": False},
                settings=resolved,
                expected_statuses=frozenset(CONFIRMABLE_STATUSES),
            )
        return None
    token = str(run.get("confirm_task_token", ""))
    try:
        confirmed = confirm_run(run_id, actor=AUTO_APPLY_ACTOR, settings=resolved)
    except RunNotConfirmableError:
        return None
    except ConfigVersionPlanOnlyError:
        _update_run(
            run_id,
            {"auto_apply": False},
            settings=resolved,
            expected_statuses=frozenset(CONFIRMABLE_STATUSES),
        )
        return None
    except Exception:  # noqa: BLE001
        _log.exception(
            "Could not auto-apply a run, leaving it for a person.",
            extra={"event": "runs.run.auto_apply_failed", "run_id": run_id},
        )
        _update_run(
            run_id,
            {
                "status": "awaiting_confirmation",
                "confirm_task_token": token,
                "auto_apply": False,
                "decision": None,
            },
            settings=resolved,
            expected_statuses=frozenset({"applying"}),
        )
        return None
    _log.info(
        "Auto-applied a run.",
        extra={
            "event": AUTO_APPLY_EVENT,
            "run_id": run_id,
            "workspace_id": str(run.get("workspace_id", "")),
            "actor": AUTO_APPLY_ACTOR["id"],
        },
    )
    return confirmed


def cancel_run(
    run_id: str,
    *,
    moved_by: provenance.Provenance | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Cancel a run, stopping its execution if it has one.

    `moved_by` is the cancelling request's provenance, stored as `status_moved_by`
    with the ending. A consumer cancelling a superseded run passes none.

    A queued run has no execution, so cancelling it is a status write and a queue
    promotion. A running one is stopped and marked here rather than waiting for
    the execution's own terminal handler, so the caller sees the new state.

    `StopExecution` kills the execution where it stands, so neither release state
    runs and the run would hold its concurrency slot forever. That is why the
    semaphore is released here explicitly, right after the stop. A queued run
    never held a slot and the release is idempotent, so it is unconditional.

    A phase task runs under `waitForTaskToken`, which `StopExecution` does not reach,
    so a planning run's runner task is stopped here too, or it would keep planning
    against the run's providers after the run reads cancelled. Only a plan is
    stopped this way: an apply is left to finish its write rather than be killed
    part way through it. A task that never exchanged for a token has no id yet, and
    the exchange it attempts next is refused because the run left `planning`.

    Raises:
        RunNotFoundError: No such run.
        RunNotCancellableError: The run already finished.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, settings=resolved)
    status = str(run.get("status", ""))
    if status in TERMINAL_STATUSES:
        raise RunNotCancellableError(run_id)

    execution_arn = str(run.get("execution_arn", ""))
    if execution_arn:
        _stepfunctions(resolved).stop_execution(
            executionArn=execution_arn,
            error="RunCancelled",
            cause=f"Cancelled through the API for {run_id}.",
        )
    if status == "planning":
        _stop_runner_task(run, settings=resolved)

    release_semaphore(run_id, settings=resolved)
    return finish_run(run_id, "cancelled", extra=_moved_by("cancelled", moved_by), settings=resolved)


def discard_run(
    run_id: str,
    *,
    actor: Mapping[str, Any] | None = None,
    comment: str = "",
    moved_by: provenance.Provenance | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Discard a planned run, ending its execution through a task failure.

    A discard is not a cancel. The execution is waiting on the confirmation task
    token, so failing that token lets the state machine run its own terminal
    path and release the semaphore, which `StopExecution` would skip. That is why
    this sends `SendTaskFailure` rather than stopping the execution, and why this
    path deliberately does not call `release_semaphore`: `ReleaseSemaphoreAfterDiscard`
    drops the holder on its own, and a second delete here would be harmless but
    would hide the fact that the state machine is the one releasing it.

    The error name is load bearing. `AwaitConfirmation` catches `RunDiscarded`
    ahead of its `States.ALL` entry and routes it to a release that does not mark
    the run, so the discarded status written here survives. Any other failure on
    that wait, a confirmation nobody answered included, still reaches `MarkErrored`.

    The status moves first, conditionally on `DISCARDABLE_STATUSES`, and only then is
    the execution told. A confirm that lands first therefore wins: the discard is
    refused and the execution carries on to its apply.

    A run read before its token landed has none to fail. Its execution is stopped and
    its semaphore released here, as `cancel_run` does, or it would wait on a token
    nobody holds until the confirmation timed out.

    `moved_by`, the discarding request's provenance, is stored as `status_moved_by`.

    Raises:
        RunNotFoundError: No such run.
        RunNotDiscardableError: The run has no plan awaiting a decision, or was
            confirmed or ended while this discard was under way.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, settings=resolved)
    if str(run.get("status", "")) not in DISCARDABLE_STATUSES:
        raise RunNotDiscardableError(run_id)

    extra = {"decision": decision("discarded", actor, comment), **_moved_by("discarded", moved_by)}
    try:
        discarded = _update_run(
            run_id,
            _ending("discarded") | extra,
            settings=resolved,
            expected_statuses=DISCARDABLE_STATUSES,
        )
    except RunNotFoundError as error:
        raise RunNotDiscardableError(run_id) from error
    try:
        _end_discarded_execution(run, settings=resolved)
    finally:
        _after_ending(run, discarded, settings=resolved)
    return discarded


def _end_discarded_execution(run: Mapping[str, Any], *, settings: Settings) -> None:
    """Fail a discarded run's confirmation token, or stop its execution when it was read without one."""
    run_id = str(run["run_id"])
    cause = f"Discarded through the API for {run_id}."
    token = str(run.get("confirm_task_token", ""))
    if token:
        _stepfunctions(settings).send_task_failure(taskToken=token, error="RunDiscarded", cause=cause)
        return
    release_semaphore(run_id, settings=settings)
    execution_arn = str(run.get("execution_arn", ""))
    if execution_arn:
        _stepfunctions(settings).stop_execution(executionArn=execution_arn, error="RunDiscarded", cause=cause)


def state_identity(workspace_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    """The serial and lineage of the workspace's current state, which a saved plan is checked against.

    No state reads as `{"absent": True}`. A state too large or unreadable to parse
    falls back to its S3 version id, so any write to it still reads as a change.
    """
    resolved = settings or get_settings()
    try:
        obj = _s3(resolved).get_object(Bucket=resolved.STATE_BUCKET, Key=state_key(workspace_id))
    except ClientError as error:
        if str(error.response.get("Error", {}).get("Code", "")) in {"NoSuchKey", "404", "NotFound"}:
            return {"absent": True}
        raise
    with obj["Body"] as body:
        content = body.read(STATE_READ_CEILING + 1)
    parsed: Any = None
    if len(content) <= STATE_READ_CEILING:
        try:
            parsed = json.loads(content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            parsed = None
    if isinstance(parsed, dict):
        serial, lineage = parsed.get("serial"), parsed.get("lineage")
        if isinstance(serial, int) and not isinstance(serial, bool) and isinstance(lineage, str):
            return {"serial": serial, "lineage": lineage}
    return {"version_id": str(obj.get("VersionId") or "")}


def saved_plan_is_stale(run: Mapping[str, Any], *, settings: Settings | None = None) -> bool:
    """Whether a parked saved plan's recorded state no longer matches the workspace's.

    A run without a recorded state, or a state that cannot be read, is not called
    stale here; Terraform's own check at apply still refuses a plan that is.
    """
    recorded = run.get("plan_state")
    if not is_parked_saved_plan(run) or not isinstance(recorded, Mapping):
        return False
    try:
        current = state_identity(str(run["workspace_id"]), settings=settings)
    except Exception as error:  # noqa: BLE001
        _log.warning(
            "Could not read the state a saved plan is checked against.",
            extra={
                "event": "runs.saved_plan.check_failed",
                "run_id": str(run.get("run_id", "")),
                "error": type(error).__name__,
            },
        )
        return False
    return dict(recorded) != current


def discard_if_stale(run: Mapping[str, Any], *, settings: Settings | None = None) -> dict[str, Any] | None:
    """Discard a parked saved plan whose state moved on, returning it discarded, or None when it stands."""
    resolved = settings or get_settings()
    if not saved_plan_is_stale(run, settings=resolved):
        return None
    run_id = str(run["run_id"])
    try:
        discarded = discard_run(run_id, actor=STALE_PLAN_ACTOR, comment=STALE_PLAN_COMMENT, settings=resolved)
    except RunNotDiscardableError:
        return None
    _log.info(
        "Discarded a stale saved plan.",
        extra={"event": "runs.saved_plan.stale", "run_id": run_id, "workspace_id": str(run.get("workspace_id", ""))},
    )
    return discarded


def _discard_stale_saved_plans(workspace_id: str, *, settings: Settings) -> None:
    """Discard every parked saved plan on the workspace whose state moved on, best effort."""
    try:
        parked = [
            item
            for item in iter_all(
                _runs(settings).query_pages(
                    Key("workspace_id").eq(workspace_id),
                    index_name=RUNS_BY_WORKSPACE_INDEX,
                    ascending=False,
                ),
                reason="bulk-edit",
            )
            if _is_run_row(item) and is_parked_saved_plan(item)
        ]
        for item in parked:
            discard_if_stale(item, settings=settings)
    except Exception as error:  # noqa: BLE001
        _log.exception(
            "Could not check the workspace's saved plans after a run applied.",
            extra={
                "event": "runs.saved_plan.sweep_failed",
                "workspace_id": workspace_id,
                "error": type(error).__name__,
            },
        )


def _ecs(settings: Settings) -> ECSClient:
    """An ECS client. Imported late so nothing connects at import."""
    return boto3.client("ecs", region_name=settings.AWS_REGION_NAME or None)


def _stop_runner_task(run: Mapping[str, Any], *, settings: Settings) -> None:
    """Stop the ECS task running this run's phase, best effort.

    A task that already stopped, or a cluster this environment does not have, is
    logged and passed over: the run is ending either way and the cancel must land.
    """
    task_id = str(run.get(RUNNER_TASK_ATTRIBUTE, "") or "")
    if not task_id or not settings.RUNNER_CLUSTER_ARN:
        return
    run_id = str(run.get("run_id", ""))
    try:
        _ecs(settings).stop_task(
            cluster=settings.RUNNER_CLUSTER_ARN,
            task=task_id,
            reason=f"Run {run_id} was cancelled."[:255],
        )
    except ClientError as error:
        _log.warning(
            "Could not stop a cancelled run's runner task.",
            extra={
                "event": "runs.cancel.stop_task_failed",
                "run_id": run_id,
                "task_id": task_id,
                "error": error.response.get("Error", {}).get("Code", ""),
            },
        )
        return
    _log.info(
        "Stopped a cancelled run's runner task.",
        extra={"event": "runs.cancel.task_stopped", "run_id": run_id, "task_id": task_id},
    )


def _ending(status: str) -> dict[str, Any]:
    """The fields every ending writes: its status and time, with the token and queue place cleared."""
    return {"status": status, "finished_at": now_iso(), "confirm_task_token": None, "queued_behind": None}


def finish_run(  # noqa: PLR0913
    run_id: str,
    status: str,
    *,
    error: str = "",
    changes: dict[str, int] | None = None,
    apply_changes: dict[str, int] | None = None,
    extra: Mapping[str, Any] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Move a run to a terminal status, revoke its token and promote its queue.

    `extra` holds further fields written in the same conditional update, such as a
    discard's decision, so they land only on the ending that stands.

    The single exit for every ending, successful or not, so a token cannot outlive
    its run and a workspace cannot deadlock behind a run that errored.

    A terminal status is final. The write is conditional on the run not already
    being terminal, so whichever ending lands first is the one that sticks and a
    later writer cannot relabel it. The losing writer gets the stored row back
    rather than an exception, because it has already done what it was asked to do:
    the run is finished. Revocation and queue promotion still run, both being
    idempotent, so a lost race cannot leave a live token or a stalled queue.
    """
    resolved = settings or get_settings()
    updates = _ending(status)
    if error:
        updates["error"] = error
    if changes is not None:
        updates["changes"] = changes
    if apply_changes is not None:
        updates["apply_changes"] = apply_changes
    if extra:
        updates.update(extra)

    run = get_run(run_id, settings=resolved)
    try:
        updated = _update_run(
            run_id,
            updates,
            settings=resolved,
            expected_statuses=NON_TERMINAL_STATUSES,
        )
    except RunNotFoundError:
        updated = get_run(run_id, settings=resolved)
        _log.info(
            "A run was already terminal, so its status stands.",
            extra={
                "event": "runs.finish.already_terminal",
                "run_id": run_id,
                "status": str(updated.get("status", "")),
                "attempted": status,
            },
        )
    _after_ending(run, updated, settings=resolved)
    return updated


def settle_run(run_id: str, *, settings: Settings | None = None) -> dict[str, Any] | None:
    """Do for an ending the state machine wrote what `finish_run` does for the API's.

    `MarkErrored`, `MarkApplied` and `MarkPlannedAndFinished` write the terminal
    status straight to the table, and a runner that fails before it can report
    (AssumeRole refused, init failed) ends its run only that way. Nothing in the API
    sees those endings, so without this the run's token would live out its full TTL,
    the run role check and the connection's verification would not move, and a run
    queued behind it would wait for the next unrelated transition.

    Reached from the runs table's stream, whose filter delivers a terminal status
    that carries no `finished_at`, which only the state machine's writes lack.
    Stamping `finished_at` here, only when absent, is what keeps the record from
    being delivered twice and what gives the run the end time the UI shows. Every
    step is idempotent, so a redelivery repeats nothing harmful. Returns the run,
    or `None` when it is gone or not terminal.
    """
    resolved = settings or get_settings()
    try:
        run = get_run(run_id, settings=resolved)
    except RunNotFoundError:
        return None
    if str(run.get("status", "")) not in TERMINAL_STATUSES:
        return None
    try:
        stamped = _runs(resolved).update(
            {"run_id": run_id},
            update_expression="SET finished_at = if_not_exists(finished_at, :finished), updated_at = :now",
            expression_values={":finished": now_iso(), ":now": now_iso()},
            condition=Attr("status").is_in(sorted(TERMINAL_STATUSES)),
            return_values="ALL_NEW",
        )
    except ConditionFailed:
        return None
    ended = dict(stamped or run)
    _log.info(
        "Settled a run the state machine ended.",
        extra={"event": "runs.settle", "run_id": run_id, "status": str(ended.get("status", ""))},
    )
    _after_ending(run, ended, settings=resolved)
    return ended


def _after_ending(run: dict[str, Any], ended: dict[str, Any], *, settings: Settings) -> None:
    """Everything a run's ending sets off, whoever wrote it.

    `run` is the row as it was read before the ending, which still carries the
    token hash, and `ended` the row as it stands after. A run that was confirmed
    may have written state, so the workspace's parked saved plans are checked and
    the stale ones discarded before the queue moves.
    """
    _revoke_run_token(run, settings=settings)
    for row in (run, ended):
        registry_credentials.revoke(row, settings=settings)
        api_credentials.revoke(row, settings=settings)
    _record_run_role(str(run["workspace_id"]), settings=settings)
    _record_verification(ended, settings=settings)
    if _reached_apply(ended):
        _discard_stale_saved_plans(str(run["workspace_id"]), settings=settings)
    if is_plan_only(run):
        release_speculative_slot(str(run["workspace_id"]), str(run["run_id"]), settings=settings)
    _promote_queue(str(run["workspace_id"]), settings=settings)


def _reached_apply(run: Mapping[str, Any]) -> bool:
    """Whether a finished run got as far as its apply, which is when it may have written state."""
    recorded = run.get("decision")
    confirmed = isinstance(recorded, Mapping) and recorded.get("action") == "confirmed"
    return str(run.get("status", "")) == "applied" or confirmed


def _record_verification(run: dict[str, Any], *, settings: Settings) -> None:
    """Settle the workspace's AWS connection verification from this run, best effort."""
    try:
        aws_connect.record_verification(run, settings=settings)
    except Exception as error:  # noqa: BLE001
        _log.exception(
            "Could not record the AWS connection verification after a run finished.",
            extra={
                "event": "runs.aws_connect.verification_failed",
                "run_id": str(run.get("run_id", "")),
                "error": type(error).__name__,
            },
        )


def _record_run_role(workspace_id: str, *, settings: Settings) -> None:
    """Record what the finished run proved about the workspace's run role.

    This is what switches a workspace to a staged role as soon as its verification
    run assumes it, instead of the next time someone opens the workspace, and what
    keeps the recorded check current after every run. Best effort, like queue
    promotion: a failure here must not leave the run stuck non-terminal.
    """
    try:
        run_role_check.check_run_role(workspace_id, settings=settings)
    except (workspace_reads.WorkspaceNotFoundError, workspace_reads.RunRoleMissingError):
        return
    except Exception as error:  # noqa: BLE001
        _log.exception(
            "Could not record the run role check after a run finished.",
            extra={
                "event": "runs.run_role_check.failed",
                "workspace_id": workspace_id,
                "error": type(error).__name__,
            },
        )


def _revoke_run_token(run: dict[str, Any], *, settings: Settings) -> None:
    """Revoke this run's token, tolerating one that was already gone."""
    revoke_run_key(str(run.get("run_token_hash", "") or ""), settings=settings)


def _promote_queue(workspace_id: str, *, settings: Settings) -> None:
    """Move both of this workspace's queues: its plan only runs, then its oldest applying run.

    The two queues are independent. The oldest applying run starts only when no other
    applying run is executing, whatever plans are running or queued, which is what
    keeps applies from ever waiting on speculative plans.

    Best effort: a failure to start the next run must not fail the transition that
    finished the previous one, which would leave a run stuck non-terminal. It is
    logged rather than swallowed silently, because a promotion that never happens
    leaves a run `pending` with nothing left to start it.
    """
    _promote_speculative_queue(workspace_id, settings=settings)
    if not any(not is_plan_only(run) for run in _queued_runs(workspace_id, settings=settings)):
        return
    holders = list(_slot_holders(workspace_id, settings=settings))
    if any(str(run["status"]) in EXECUTING_STATUSES for run in holders):
        return
    queued = [str(run["run_id"]) for run in holders if run.get("queued_behind")]
    if queued:
        _start_promoted(min(queued), workspace_id, settings=settings)


def _current_speculative_cap(workspace_id: str, *, settings: Settings) -> int | None:
    """The workspace's speculative plan cap as stored now, `None` when unset or the workspace is gone."""
    try:
        return speculative_cap(workspace_reads.get_workspace(workspace_id, settings=settings))
    except workspace_reads.WorkspaceNotFoundError:
        return None


def _promote_speculative_queue(workspace_id: str, *, settings: Settings) -> None:
    """Start the plan only runs queued on this workspace that its speculative cap allows.

    With no cap, which includes a cap removed while plans waited, every queued plan
    starts. With one, the oldest queued plans start for as long as a slot can be
    taken, so the queue is FIFO and never runs past the cap.
    """
    queued = [run for run in _queued_runs(workspace_id, settings=settings) if is_plan_only(run)]
    if not queued:
        return
    cap = _current_speculative_cap(workspace_id, settings=settings)
    if cap is not None:
        _prune_speculative_slots(workspace_id, settings=settings)
    for run in queued:
        next_run_id = str(run["run_id"])
        if cap is not None and not _acquire_speculative_slot(workspace_id, next_run_id, cap, settings=settings):
            return
        if not _start_promoted(next_run_id, workspace_id, settings=settings) and cap is not None:
            release_speculative_slot(workspace_id, next_run_id, settings=settings)


def _start_promoted(run_id: str, workspace_id: str, *, settings: Settings) -> bool:
    """Start one queued run, logging rather than raising a failure. Returns whether it started."""
    try:
        start_run(run_id, settings=settings)
    except Exception as error:  # noqa: BLE001
        _log.exception(
            "Could not promote the next queued run.",
            extra={
                "event": "runs.promote.failed",
                "run_id": run_id,
                "workspace_id": workspace_id,
                "error": type(error).__name__,
            },
        )
        return False
    return True


def record_phase_result(
    run_id: str,
    result: dict[str, Any],
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Record a phase's outcome and move the run to its next status.

    The transitions, all of them:

    A failed plan or apply errors the run. A successful apply applies it. A
    successful plan finishes the run when it was `plan_only` or found no changes,
    and otherwise leaves it `planned`. `store_confirm_task_token` moves it on to
    `awaiting_confirmation` once the state machine's task token arrives, so a run
    never claims to await a confirmation it would refuse.

    A plan has changes when the runner says so or when it counts a resource
    change, so a plan changing only outputs applies. The verdict is stored as
    `has_changes`, because the counts alone cannot show it.

    `changes` stays what the plan found. An apply's counts go to `apply_changes`
    instead, so the run keeps the plan it confirmed next to what the apply did.

    A plan exiting 2 is a successful plan with changes, not a failure, because
    terraform plans under `-detailed-exitcode`. The runner already reports 0 for
    it; this keeps a runner that does not from erroring every plan with changes.

    Whatever the plan's outcome, its API token is revoked here: a run left awaiting
    confirmation holds none until the apply phase's bundle mints one.

    A saved plan awaiting its apply records the state identity it planned against
    as `plan_state`, read while it still holds the queue. It releases the queue when
    its token lands.

    Raises:
        RunNotFoundError: No such run.
        PhaseMismatchError: The reported phase is not the one the run is in.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, settings=resolved)
    status = str(run.get("status", ""))
    phase = str(result["phase"])
    expected = {"plan": "planning", "apply": "applying"}[phase]
    if status != expected:
        msg = f"{run_id} is {status}, not {expected}"
        raise PhaseMismatchError(msg)

    if phase == "plan":
        api_credentials.revoke(run, settings=resolved)

    changes = dict(result.get("changes") or {"add": 0, "change": 0, "destroy": 0})
    exit_code = int(result.get("exit_code", 0))
    error = str(result.get("error", ""))

    failed = exit_code != 0 and not (phase == "plan" and exit_code == PLAN_CHANGES_EXIT)
    if failed:
        return finish_run(
            run_id,
            "errored",
            error=error or f"The {phase} phase exited {exit_code}.",
            changes=changes if phase == "plan" else None,
            settings=resolved,
        )

    if phase == "apply":
        return finish_run(run_id, "applied", apply_changes=changes, settings=resolved)

    counted = any(int(changes.get(field, 0)) for field in ("add", "change", "destroy"))
    has_changes = bool(result.get("has_changes")) or counted
    if bool(run.get("plan_only", False)) or not has_changes:
        return finish_run(
            run_id,
            "planned_and_finished",
            changes=changes,
            extra={"has_changes": has_changes},
            settings=resolved,
        )

    changes_update: dict[str, Any] = {"status": "planned", "changes": changes, "has_changes": True}
    if bool(run.get("save_plan", False)):
        try:
            changes_update["plan_state"] = state_identity(str(run["workspace_id"]), settings=resolved)
        except Exception as error:  # noqa: BLE001
            _log.warning(
                "Could not record the state a saved plan was made against.",
                extra={"event": "runs.saved_plan.record_failed", "run_id": run_id, "error": type(error).__name__},
            )
    return _update_run(
        run_id,
        changes_update,
        settings=resolved,
        expected_statuses=frozenset({"planning"}),
    )


def _uploaded_policy_results(run_id: str, *, settings: Settings) -> bytes | None:
    """The run's uploaded policy results, or None when it uploaded none.

    One byte past the ceiling is read, so an oversized object arrives cut short and
    fails to parse.

    Args:
        run_id: The run whose results to read.
        settings: The deployment settings.

    Returns:
        The object's bytes, or None when there is no object.

    Raises:
        ClientError: S3 refused the read for any reason but a missing object.
        BotoCoreError: S3 could not be reached, or the body broke off.
    """
    try:
        response = _s3(settings).get_object(Bucket=settings.ARTIFACTS_BUCKET, Key=policy_results_key(run_id))
    except ClientError as error:
        if str(error.response.get("Error", {}).get("Code", "")) in {"NoSuchKey", "404", "NotFound"}:
            return None
        raise
    return response["Body"].read(MAX_POLICY_RESULTS_BYTES + 1)


def plan_policy_refusal(
    run: Mapping[str, Any], *, settings: Settings | None = None
) -> policy_results.PolicyRefusal | None:
    """Why a plan reported as successful must be refused, or None when it stands.

    The plan is held to the sets its bundle carried. A run that never asked for its
    bundle recorded none, so it is held to the sets reaching its workspace now: a report
    cannot avoid the policies by skipping the bundle. Results storage will not hand over
    are refused like missing ones, since nothing shows the policies passed.

    Args:
        run: The stored run row.
        settings: Settings override, for the suite.

    Returns:
        The refusal, or None when no set applies or every one lets the plan through.

    Raises:
        WorkspaceNotFoundError: The run recorded no sets and its workspace is gone.
    """
    resolved = settings or get_settings()
    recorded: list[policy_results.RecordedPolicySet] | None = run.get(policy_results.POLICY_SETS_ATTRIBUTE)
    if recorded is None:
        workspace = workspace_reads.get_workspace(str(run["workspace_id"]), settings=resolved)
        recorded = policy_results.recorded_policy_sets(effective_policy_sets(workspace, settings=resolved))
    if not recorded:
        return None
    run_id = str(run["run_id"])
    try:
        body = _uploaded_policy_results(run_id, settings=resolved)
    except (ClientError, BotoCoreError):
        _log.warning(
            "Refused a plan whose policy results could not be fetched.",
            extra={"event": "runs.policy_results.unavailable", "run_id": run_id},
            exc_info=True,
        )
        return policy_results.PolicyRefusal("PolicyCheckFailed", "the policy results could not be fetched")
    return policy_results.refuse_plan(run_id, recorded, body)


def store_confirm_task_token(
    run_id: str,
    task_token: str,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Store the task token the state machine is waiting on and open the run to a confirmation.

    Reached through the confirmations queue rather than by a person: the state
    machine sends the token to SQS and the consumer lands it here.

    The token and `awaiting_confirmation` are one write, so a run that reads as
    awaiting a confirmation can always be confirmed. The write is conditional on
    `PARKABLE_STATUSES`, so a token cannot land on a run that already finished.

    A saved plan stops holding its workspace's queue here, so the next run is promoted.

    Args:
        run_id: The run the token belongs to.
        task_token: The Step Functions task token a confirm resumes.
        settings: Settings override, for the suite.

    Returns:
        The run, now awaiting its confirmation.

    Raises:
        RunNotFoundError: No such run, or it is not in `PARKABLE_STATUSES`.
    """
    resolved = settings or get_settings()
    parked = _update_run(
        run_id,
        {"confirm_task_token": task_token, "status": "awaiting_confirmation"},
        settings=resolved,
        expected_statuses=PARKABLE_STATUSES,
    )
    if is_parked_saved_plan(parked):
        _promote_queue(str(parked["workspace_id"]), settings=resolved)
    return parked


def fail_phase_task(  # noqa: PLR0913
    run_id: str,
    task_token: str,
    *,
    error: str,
    cause: str,
    expected_status: str | None = None,
    settings: Settings | None = None,
) -> bool:
    """Fail the phase task token of a run whose Fargate task stopped without reporting.

    The counterpart of `discard_run` for the phase states rather than the
    confirmation wait. `Plan` and `Apply` are `ecs:runTask.waitForTaskToken`, so a
    task that dies before the runner can report leaves the state waiting on a token
    nobody will ever send, until its heartbeat expires. Sending
    the failure here lets the execution take its own `MarkErrored` and
    `ReleaseSemaphoreAfterFailure` path at once, which is why this does not touch
    the run row or the semaphore itself.

    Idempotent by design, because EventBridge delivers at least once and the runner
    may have reported a result of its own first. A run that already reached a
    terminal status is left alone, and a token Step Functions has already consumed
    answers `TaskTimedOut` or `TaskDoesNotExist`, both of which are treated as the
    work already being done rather than as a failure.

    Args:
        run_id: The run whose phase task failed to start.
        task_token: The phase state's task token, as the task's own environment
            override carried it.
        error: The `SendTaskFailure` error name.
        cause: The `SendTaskFailure` cause, which is the ECS stopped reason.
        expected_status: The status the run holds while the stopped task's phase is
            unresolved. A run in any other status has moved past that phase and is
            left alone.
        settings: Settings override, for the suite.

    Returns:
        Whether a failure was actually sent.

    Raises:
        RunNotFoundError: No such run, so the caller can retry a delivery that raced the
            run row rather than dropping it.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, settings=resolved)
    status = str(run.get("status", ""))
    if status in TERMINAL_STATUSES or (expected_status is not None and status != expected_status):
        _log.info(
            "A phase task stopped for a run that has moved on; leaving it alone.",
            extra={"event": "runs.phase_task.already_terminal", "run_id": run_id, "status": status},
        )
        return False

    try:
        _stepfunctions(resolved).send_task_failure(
            taskToken=task_token,
            error=error[:ERROR_MAX_LENGTH],
            cause=cause[:CAUSE_MAX_LENGTH],
        )
    except ClientError as client_error:
        code = str(client_error.response.get("Error", {}).get("Code", ""))
        if code in CONSUMED_TOKEN_ERRORS:
            _log.info(
                "A phase task's token was already consumed; the execution has moved on.",
                extra={"event": "runs.phase_task.token_consumed", "run_id": run_id, "code": code},
            )
            return False
        raise

    _log.info(
        "Failed a phase task token whose Fargate task never started.",
        extra={"event": "runs.phase_task.failed", "run_id": run_id, "error": error},
    )
    return True


EXPLAINED_FAILURES: Final = frozenset(
    {
        "AssumeRoleFailed",
        "BundleFetchFailed",
        "ConfigUnpackFailed",
        "InitFailed",
        "PolicyCheckFailed",
        "PolicyOverrideRequired",
        "RunnerStopped",
        "TaskFailedToStart",
        "WorkloadIdentityMisconfigured",
    }
)
"""Failures whose cause is written onto the run's error, since the name alone does
not say what to fix and the cause carries no secret or file content. An `init`
failure's cause is the runner's own line naming the exit code and any upstream
registry outage, never the engine's output. A refused bundle's cause is the API's
own refusal, which names the role and the STS error code. A policy failure's cause
names the mandatory policies that did not pass, never their messages. A stopped task's cause is
the ECS stopped reason and the container exit codes, which is the only account of a
runner killed for memory, stopped, or never started."""

EXPLAINED_CAUSE_MAX_LENGTH: Final = 1024
"""How much of an explained cause the run's error keeps."""


def bare_failure_error(error_name: str) -> str:
    """The run error the state machine's error path writes for a runner failure."""
    return f"The run failed with {error_name}."


def explain_runner_failure(run_id: str, error_name: str, cause: str, *, settings: Settings | None = None) -> bool:
    """Write a runner failure's cause onto the run's error, returning whether it was written.

    Only names in `EXPLAINED_FAILURES` with a non-empty cause are explained. The
    error still starts `The run failed with <name>`, so the run role check reads it
    the same way. The write lands only while the run carries no error or the bare
    one the state machine writes, and the state machine's own write keeps an error
    already there, so neither order loses the cause.
    """
    detail = " ".join(cause.split())[:EXPLAINED_CAUSE_MAX_LENGTH]
    if error_name not in EXPLAINED_FAILURES or not detail:
        return False
    resolved = settings or get_settings()
    try:
        _runs(resolved).update(
            {"run_id": run_id},
            update_expression="SET #error = :error",
            expression_names={"#error": "error"},
            expression_values={":error": f"The run failed with {error_name}: {detail}"},
            condition=(
                Attr("error").not_exists() | Attr("error").eq("") | Attr("error").eq(bare_failure_error(error_name))
            ),
        )
    except ConditionFailed:
        return False
    return True


DIAGNOSTICS_STORED_MAX_CHARACTERS: Final = 32_000
"""How many characters of one phase's diagnostics a run row keeps, so a run with
both phases' diagnostics stays far inside DynamoDB's 400 KB item limit."""

_DIAGNOSTIC_TEXT_FIELDS: Final = ("summary", "detail", "address", "filename")


def _diagnostic_size(diagnostic: Mapping[str, Any]) -> int:
    """How many characters a diagnostic's text fields hold."""
    return sum(len(str(diagnostic.get(name) or "")) for name in _DIAGNOSTIC_TEXT_FIELDS)


def record_diagnostics(
    run: Mapping[str, Any],
    phase: Phase,
    diagnostics: list[Mapping[str, Any]],
    *,
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Store a phase's error diagnostics on its run, replacing that phase's earlier ones.

    The other phase's diagnostics are kept. Diagnostics are kept in order until
    their text would pass `DIAGNOSTICS_STORED_MAX_CHARACTERS`, and an unset
    location is left off the row rather than stored as null.

    Args:
        run: The run as last read.
        phase: The phase the diagnostics came from.
        diagnostics: The runner's diagnostics, already validated against their bounds.
        settings: The settings; the cached ones when omitted.

    Returns:
        Every diagnostic the run now carries.
    """
    resolved = settings or get_settings()
    kept = [dict(entry) for entry in run.get("diagnostics") or [] if entry.get("phase") != phase]
    budget = DIAGNOSTICS_STORED_MAX_CHARACTERS
    for diagnostic in diagnostics:
        budget -= _diagnostic_size(diagnostic)
        if budget < 0:
            break
        entry = {name: value for name, value in diagnostic.items() if value is not None}
        kept.append({**entry, "phase": phase})
    _runs(resolved).update(
        {"run_id": str(run["run_id"])},
        update_expression="SET #diagnostics = :diagnostics",
        expression_names={"#diagnostics": "diagnostics"},
        expression_values={":diagnostics": kept},
    )
    return kept


FAILURE_LOG_EVENTS: Final = 1000
"""How many of a failed phase's last log events are searched for its error."""

FAILURE_LINE_MAX_LENGTH: Final = 300
"""How much of a failed phase's error summary a report keeps."""

_DIAGNOSTIC: Final = re.compile(r"^[\u2502|]?\s*Error:\s*(?P<summary>\S.*)$")
"""The engine's error diagnostic line, framed in its box or bare, and its summary."""


def failure_line(run_id: str, phase: Phase, *, settings: Settings | None = None) -> str | None:
    """The summary of the first error diagnostic in a phase's last log events, or None.

    Only the diagnostic's one line summary is kept, never the detail lines under it,
    which can quote configuration. The engine prints sensitive values redacted, and
    the summary names what failed rather than any value.

    Args:
        run_id: The run.
        phase: The phase whose log is read.
        settings: The settings; the cached ones when omitted.

    Returns:
        The summary, whitespace collapsed and capped at `FAILURE_LINE_MAX_LENGTH`,
        or None when the phase logged no error or has no log.
    """
    resolved = settings or get_settings()
    if not resolved.RUNNER_LOG_GROUP:
        return None
    try:
        response = _logs(resolved).get_log_events(
            logGroupName=resolved.RUNNER_LOG_GROUP,
            logStreamName=log_stream_name(run_id, phase),
            limit=FAILURE_LOG_EVENTS,
            startFromHead=False,
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return None
        raise
    for event in response.get("events", []):
        for line in str(event.get("message", "")).splitlines():
            match = _DIAGNOSTIC.match(line.strip())
            if match:
                return " ".join(match.group("summary").split())[:FAILURE_LINE_MAX_LENGTH]
    return None


LOG_PAGE_CALLS: Final = 20
"""How many `GetLogEvents` calls one page of logs makes at most, reading past empty pages."""

MAX_LOG_TAIL: Final = 10_000
"""The most events a `tail` read returns, `GetLogEvents`'s own limit."""


def _log_events(response: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The events of one `GetLogEvents` response, with when CloudWatch took each in, which the logs route leaves out."""
    return [
        {
            "timestamp": int(event.get("timestamp", 0)),
            "message": str(event.get("message", "")),
            "ingested_at": int(event.get("ingestionTime", event.get("timestamp", 0))),
        }
        for event in response.get("events", [])
    ]


def _forward_page(
    client: CloudWatchLogsClient, request: dict[str, Any], after: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """Read forward from `after` until a page has events or the stream's end is reached.

    CloudWatch can answer an empty page while later events exist, and a client
    stops at the first empty page it sees, so empty pages are read past here, at
    most `LOG_PAGE_CALLS` times. The end is where the forward token stops changing,
    and the token returned there is the one passed in, so a client stops too.

    Args:
        client: The CloudWatch Logs client.
        request: The group, stream and page size.
        after: Where the last page stopped, None to start from the head.

    Returns:
        The events and the token that continues after them.
    """
    token = after
    for _ in range(LOG_PAGE_CALLS):
        kwargs: dict[str, Any] = {**request, "startFromHead": True}
        if token:
            kwargs["nextToken"] = token
        response = client.get_log_events(**kwargs)
        events = _log_events(response)
        following = response.get("nextForwardToken") or token
        if events or following == token:
            return events, following
        token = following
    return [], token


def _tail_page(
    client: CloudWatchLogsClient, request: dict[str, Any], tail: int
) -> tuple[list[dict[str, Any]], str | None]:
    """The last `tail` events in order, and the forward token that continues after them.

    A page holds at most 1 MB, so the read goes backward page by page, at most
    `LOG_PAGE_CALLS` times, until it has `tail` events or reaches the head.

    Args:
        client: The CloudWatch Logs client.
        request: The group and stream.
        tail: How many events to return.

    Returns:
        The events, oldest first, and the newest page's forward token.
    """
    events: list[dict[str, Any]] = []
    forward: str | None = None
    token: str | None = None
    for _ in range(LOG_PAGE_CALLS):
        kwargs: dict[str, Any] = {**request, "limit": tail - len(events), "startFromHead": False}
        if token:
            kwargs["nextToken"] = token
        response = client.get_log_events(**kwargs)
        if forward is None:
            forward = response.get("nextForwardToken") or None
        events = _log_events(response) + events
        backward = response.get("nextBackwardToken") or None
        if len(events) >= tail or backward is None or backward == token:
            break
        token = backward
    return events[-tail:], forward


def run_logs(  # noqa: PLR0913
    run_id: str,
    phase: Phase,
    after: str | None = None,
    *,
    limit: int = 500,
    tail: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """One page of a run phase's logs, plus the token that continues it.

    An absent stream is an empty page with a `None` token rather than a 404: a
    caller polling a run that has not started its task yet should keep polling.
    A page is empty only at the end of what the stream holds, where `next_after`
    is the token that was passed in. With `tail`, the page is the stream's last
    `tail` events, and `next_after` continues forward from them.

    Raises:
        RunNotFoundError: No such run.
    """
    resolved = settings or get_settings()
    get_run(run_id, settings=resolved)
    if not resolved.RUNNER_LOG_GROUP:
        return {"run_id": run_id, "phase": phase, "events": [], "next_after": None}

    request: dict[str, Any] = {
        "logGroupName": resolved.RUNNER_LOG_GROUP,
        "logStreamName": log_stream_name(run_id, phase),
    }
    client = _logs(resolved)
    try:
        if tail is not None:
            events, next_after = _tail_page(client, request, min(tail, MAX_LOG_TAIL))
        else:
            events, next_after = _forward_page(client, {**request, "limit": limit}, after)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return {"run_id": run_id, "phase": phase, "events": [], "next_after": None}
        raise
    return {"run_id": run_id, "phase": phase, "events": events, "next_after": next_after}


def _s3(settings: Settings) -> S3Client:
    """An S3 client. Imported late so nothing connects at import."""
    return boto3.client(
        "s3",
        region_name=settings.AWS_REGION_NAME or None,
        endpoint_url=settings.s3_endpoint_url,
    )


REDACTED = "(sensitive value)"
"""What a value the plan marked sensitive is replaced with before it is returned."""

NO_OP_KEPT_BELOW = 500
"""Below this many resource changes every entry is returned, `no-op` ones included,
so a small plan renders its unchanged resources the way Terraform's own output can.
Above it the unchanged ones are dropped, because a plan of tens of thousands of
resources would otherwise push a payload no viewer can use through the API."""

_REPLACE_ACTIONS: Final = frozenset({("delete", "create"), ("create", "delete")})
"""The two orderings Terraform writes a replacement as."""


def _plan_action(actions: list[Any]) -> str:
    """Flatten Terraform's action list into one action.

    A replacement arrives as a two element list whose order says whether the
    provider creates before destroying. Both orders are a `replace` here.
    """
    normalised = [str(action) for action in actions]
    if tuple(normalised) in _REPLACE_ACTIONS:
        return "replace"
    if len(normalised) == 1 and normalised[0] in {"create", "update", "delete", "read", "forget", "no-op"}:
        return normalised[0]
    return "no-op"


def _redact(value: object, sensitive: object) -> object:
    """Replace every part of `value` that `sensitive` marks, recursively.

    `sensitive` mirrors the shape of `value`: `True` redacts the whole branch, a
    dict marks keys of an object and a list marks elements of a list. No mark, or
    an empty one, leaves the branch alone. Marks whose shape does not match the
    value, a shape the plan format does not produce, withhold the whole branch, so
    an unexpected plan fails closed rather than leaking what it marked.
    """
    if sensitive is True:
        return REDACTED
    if sensitive is None or sensitive is False or value is None:
        return value
    if isinstance(sensitive, (dict, list)) and not sensitive:
        return value
    if isinstance(sensitive, dict) and isinstance(value, dict):
        return {key: _redact(item, sensitive.get(key)) for key, item in value.items()}
    if isinstance(sensitive, list) and isinstance(value, list):
        return [_redact(item, sensitive[index]) if index < len(sensitive) else item for index, item in enumerate(value)]
    return REDACTED


def _resource_change(raw: dict[str, Any]) -> dict[str, Any]:
    """One `resource_changes` entry, flattened and redacted."""
    change = raw.get("change") or {}
    before_sensitive = change.get("before_sensitive")
    after_sensitive = change.get("after_sensitive")
    return {
        "address": str(raw.get("address", "")),
        "module_address": str(raw.get("module_address", "")),
        "mode": "data" if raw.get("mode") == "data" else "managed",
        "type": str(raw.get("type", "")),
        "name": str(raw.get("name", "")),
        "provider_name": str(raw.get("provider_name", "")),
        "action": _plan_action(list(change.get("actions") or [])),
        "action_reason": str(raw.get("action_reason", "")),
        "before": _redact(change.get("before"), before_sensitive),
        "after": _redact(change.get("after"), after_sensitive),
        "after_unknown": change.get("after_unknown"),
        "replace_paths": list(change.get("replace_paths") or []),
        "before_sensitive": before_sensitive,
        "after_sensitive": after_sensitive,
        "importing": isinstance(change.get("importing"), dict),
        "previous_address": str(raw.get("previous_address") or ""),
    }


def _output_change(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    """One `output_changes` entry, flattened and redacted.

    An output's sensitivity is a single flag rather than a shape, so a sensitive
    output is redacted whole on both sides.
    """
    sensitive = bool(raw.get("before_sensitive") or raw.get("after_sensitive"))
    return {
        "name": name,
        "action": _plan_action(list(raw.get("actions") or [])),
        "before": REDACTED if sensitive else raw.get("before"),
        "after": REDACTED if sensitive else raw.get("after"),
        "after_unknown": bool(raw.get("after_unknown", False)),
        "sensitive": sensitive,
    }


def _is_unchanged(entry: dict[str, Any]) -> bool:
    """Whether a projected entry does nothing at all, so a large plan may drop it.

    An import or a move arrives as a `no-op` action but still changes what the
    state tracks, so it is never dropped.
    """
    return entry["action"] == "no-op" and not entry["importing"] and not entry["previous_address"]


def _changes_state_only(entry: dict[str, Any]) -> bool:
    """Whether a projected entry imports, moves or forgets a resource, which only an apply writes to state.

    None of these counts as an add, change or destroy, so the counts alone would
    call a plan of only these a no-op.
    """
    moved = bool(entry["previous_address"]) and entry["previous_address"] != entry["address"]
    return entry["action"] == "forget" or bool(entry["importing"]) or moved


def _drifted_addresses(plan: dict[str, Any]) -> list[str]:
    """The addresses whose remote object the plan's refresh found changed outside Terraform.

    Terraform lists them under `resource_drift`, each with the update or delete
    the refresh recorded; an entry whose actions are only `no-op` drifted nothing.
    """
    addresses: list[str] = []
    for raw in plan.get("resource_drift") or []:
        if not isinstance(raw, dict):
            continue
        change = raw.get("change") or {}
        actions = [str(action) for action in change.get("actions") or []] if isinstance(change, dict) else []
        if actions and actions != ["no-op"] and raw.get("address"):
            addresses.append(str(raw["address"]))
    return addresses


def summarise_plan(run_id: str, plan: dict[str, Any]) -> dict[str, Any]:
    """Project a `terraform show -json` document into the viewer's shape.

    The counts follow Terraform's own summary line: a create adds, an update
    changes, a delete destroys, and a replacement counts once on each of add and
    destroy. A read or a no-op counts for nothing. An import, a move or a forget
    counts for nothing either, yet still gives the plan changes, because only an
    apply writes it to state. `drifted_addresses` names each
    resource the plan's refresh found changed outside Terraform; a plan run with
    `-refresh=false` reads no remote object and so never names one.
    """
    resource_changes = [_resource_change(raw) for raw in plan.get("resource_changes") or [] if isinstance(raw, dict)]

    add = change = destroy = 0
    for entry in resource_changes:
        action = entry["action"]
        if action == "create":
            add += 1
        elif action == "update":
            change += 1
        elif action == "delete":
            destroy += 1
        elif action == "replace":
            add += 1
            destroy += 1

    state_only = any(_changes_state_only(entry) for entry in resource_changes)

    unchanged_omitted = 0
    if len(resource_changes) > NO_OP_KEPT_BELOW:
        kept = [entry for entry in resource_changes if not _is_unchanged(entry)]
        unchanged_omitted = len(resource_changes) - len(kept)
        resource_changes = kept

    raw_outputs = plan.get("output_changes") or {}
    output_changes = [_output_change(str(name), raw) for name, raw in raw_outputs.items() if isinstance(raw, dict)]
    changed_outputs = [entry for entry in output_changes if entry["action"] != "no-op"]

    return {
        "run_id": run_id,
        "terraform_version": str(plan.get("terraform_version", "")),
        "changes": {"add": add, "change": change, "destroy": destroy},
        "resource_changes": resource_changes,
        "output_changes": output_changes,
        "has_changes": bool(add or change or destroy or changed_outputs or state_only),
        "unchanged_omitted": unchanged_omitted,
        "drifted_addresses": _drifted_addresses(plan),
    }


def summarise_outputs(raw: object) -> list[dict[str, Any]]:
    """Project an `output -json` document into name, value and sensitivity.

    The runner already drops sensitive values before upload, and they are
    redacted again here so a document written any other way cannot leak one.
    """
    if not isinstance(raw, dict):
        return []
    outputs: list[dict[str, Any]] = []
    for name, entry in sorted(raw.items()):
        if not isinstance(entry, dict):
            continue
        sensitive = bool(entry.get("sensitive", False))
        outputs.append(
            {
                "name": str(name),
                "value": REDACTED if sensitive else entry.get("value"),
                "sensitive": sensitive,
            }
        )
    return outputs


def _applied_outputs(run_id: str, settings: Settings) -> list[dict[str, Any]] | None:
    """The run's applied outputs, or None when its apply uploaded none."""
    try:
        response = _s3(settings).get_object(Bucket=settings.ARTIFACTS_BUCKET, Key=outputs_key(run_id))
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code", ""))
        if code in {"NoSuchKey", "404", "NotFound"}:
            return None
        raise
    try:
        document = json.loads(response["Body"].read(MAX_OUTPUTS_BYTES))
    except ValueError:
        return None
    return summarise_outputs(document)


def run_plan(run_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    """One run's plan, summarised and redacted for the viewer.

    The raw document is parsed and thrown away: it is bounded only by
    `MAX_PLAN_BYTES` and it carries sensitive values verbatim, so nothing of it
    is returned beyond the projection `summarise_plan` builds.

    Raises:
        RunNotFoundError: No such run.
        PlanNotFoundError: The run has not uploaded its plan JSON yet.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, settings=resolved)

    try:
        response = _s3(resolved).get_object(Bucket=resolved.ARTIFACTS_BUCKET, Key=plan_json_key(run_id))
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code", ""))
        if code in {"NoSuchKey", "404", "NotFound"}:
            raise PlanNotFoundError(run_id) from error
        raise

    body = response["Body"].read(MAX_PLAN_BYTES)
    document = json.loads(body)
    if not isinstance(document, dict):
        raise PlanNotFoundError(run_id)
    summary = summarise_plan(run_id, document)
    if run.get("status") == "applied":
        summary["applied_outputs"] = _applied_outputs(run_id, resolved)
    return summary


def _phase_for_status(status: str) -> Phase:
    """Which phase a run in `status` is executing."""
    return "apply" if status == "applying" else "plan"


def _vending_role_arn(run: Mapping[str, Any], workspace: Mapping[str, Any]) -> str:
    """The run role a phase is vended: the one the run was checked against, else the workspace's."""
    return str((run.get("run_role_arn") if run.get("run_role_check") else workspace.get("run_role_arn", "")) or "")


def _plan_role_arn(run: Mapping[str, Any], workspace: Mapping[str, Any]) -> str:
    """The separate plan role a plan is vended, or empty to vend the run role narrowed to read only."""
    source = run if run.get("run_role_check") else workspace
    return str(source.get("plan_role_arn") or "")


def _plan_assume_role_arns(workspace: Mapping[str, Any]) -> list[str]:
    """The reader roles the workspace lets a plan assume, read at each vend so an edit takes effect on refresh."""
    return [str(arn) for arn in workspace.get("plan_assume_role_arns") or [] if str(arn).strip()]


def _plan_secret_arns(run: Mapping[str, Any], workspace: Mapping[str, Any]) -> list[str] | None:
    """The secrets this run's plan may read, from the workspace's list and whether the run is speculative.

    A `plan_only` run and a pull request plan are speculative: they never apply. A run
    role check is not, since it plans the workspace's own configuration to prove a role
    the workspace is about to apply with.
    """
    named = [str(arn) for arn in workspace.get("plan_secret_arns") or [] if str(arn).strip()]
    speculative = not run.get("run_role_check") and (
        bool(run.get("plan_only")) or str(run.get("source", "")) == "vcs_pr"
    )
    return session_policy.plan_secret_arns_for(named, speculative=speculative)


def refresh_credentials(run: Mapping[str, Any], phase: Phase, *, settings: Settings | None = None) -> dict[str, Any]:
    """A fresh pair of provider and state keys for a run still in `phase`.

    Vended exactly as the bundle vends them, with the same run role and the same
    phase's session policies, so a refresh can never widen what the phase holds.
    The caller has already checked the run is in `phase` and that its runner task
    is the live one.

    Raises:
        WorkspaceNotFoundError: The workspace was deleted under the run.
        VendingUnavailableError: No vending role is configured or it cannot be assumed.
        RunRoleAssumeFailedError: The run role is unset or now refuses the vending role.
        StateCredentialsFailedError: The state role could not be assumed.
        WorkloadIdentityMisconfiguredError: The variables ask for workload identity without what it needs.
    """
    resolved = settings or get_settings()
    run_id = str(run["run_id"])
    workspace_id = str(run["workspace_id"])
    workspace = workspace_reads.get_workspace(workspace_id, settings=resolved)
    provider, state = vending.vend(
        role_arn=_vending_role_arn(run, workspace),
        workspace_id=workspace_id,
        run_id=run_id,
        phase=phase,
        settings=resolved,
        workspace_name=str(workspace.get("name", "")),
        plan_assume_role_arns=_plan_assume_role_arns(workspace),
        plan_role_arn=_plan_role_arn(run, workspace),
        plan_secret_arns=_plan_secret_arns(run, workspace),
        project_id=project_of(workspace),
    )
    identity = _workload_identity(
        workspace_reads.resolved_variables(workspace_id, settings=resolved)["env"],
        workspace_id,
        str(workspace.get("name", "")),
        run_id,
        phase,
        settings=resolved,
    )
    _log.info(
        "Refreshed a run phase's credentials.",
        extra={"event": "runs.credentials.refreshed", "run_id": run_id, "phase": phase},
    )
    return {
        "aws_credentials": provider.as_dict(),
        "backend_credentials": state.as_dict(),
        "workload_identity": identity,
    }


def _workload_identity(  # noqa: PLR0913
    environment: Mapping[str, str],
    workspace_id: str,
    workspace_name: str,
    run_id: str,
    phase: Phase,
    *,
    settings: Settings,
) -> dict[str, dict[str, str]] | None:
    """The phase's Google and Azure identity tokens, when the workspace's variables ask for them."""
    return vending.mint_workload_identity(
        environment=environment,
        workspace_id=workspace_id,
        workspace_name=workspace_name,
        run_id=run_id,
        phase=phase,
        settings=settings,
    )


def run_bundle(run_id: str, *, settings: Settings | None = None) -> dict[str, Any]:
    """Everything the runner needs for this run's current phase.

    The phase is derived from the run's status rather than taken from the caller,
    so a runner holding a plan-phase token cannot ask for the apply phase's
    unrestricted session. The phase's credentials are vended here, never by the
    runner: see `vending`.

    The config version is read through the shared reads for the same reason run
    creation reads it that way: this function runs under the runs role, which
    holds only a read grant on the config-versions table.

    A plan's bundle records the policy sets it carries on the run, an empty list when
    there are none, which `plan_policy_refusal` later holds the plan to.

    Raises:
        RunNotFoundError: No such run.
        WorkspaceNotFoundError: The workspace was deleted under the run.
        ConfigVersionNotFoundError: The config version was deleted under the run.
        StateKmsKeyMissingError: The deployment set no `STATE_KMS_KEY_ARN`.
        VendingUnavailableError: No vending role is configured or it cannot be assumed.
        RunRoleAssumeFailedError: The workspace's run role is unset or refused the vending role.
        StateCredentialsFailedError: The state role could not be assumed.
        WorkloadIdentityMisconfiguredError: The variables ask for workload identity without what it needs.
    """
    resolved = settings or get_settings()
    if not resolved.STATE_KMS_KEY_ARN:
        msg = (
            "STATE_KMS_KEY_ARN is unset, so the backend block would carry an empty "
            "kms_key_id and terraform init would reject it"
        )
        raise StateKmsKeyMissingError(msg)
    run = get_run(run_id, settings=resolved)
    workspace_id = str(run["workspace_id"])
    workspace = workspace_reads.get_workspace(workspace_id, settings=resolved)
    config_version = workspace_reads.get_config_version(
        workspace_id,
        str(run["config_version_id"]),
        settings=resolved,
    )

    phase = _phase_for_status(str(run.get("status", "")))
    policy_sets = bundle_policy_sets(workspace, phase=phase, settings=resolved)
    if phase == "plan":
        _update_run(
            run_id,
            {policy_results.POLICY_SETS_ATTRIBUTE: policy_results.recorded_policy_sets(policy_sets)},
            settings=resolved,
        )
    resolved_variables = workspace_reads.resolve_variables(workspace_id, settings=resolved)
    variables = resolved_variables.values
    region = resolved.AWS_REGION_NAME
    endpoint = resolved.s3_endpoint_url
    workspace_state_key = state_key(workspace_id)
    role_arn = _vending_role_arn(run, workspace)
    plan_role_arn = _plan_role_arn(run, workspace)
    provider, state = vending.vend(
        role_arn=role_arn,
        workspace_id=workspace_id,
        run_id=run_id,
        phase=phase,
        settings=resolved,
        workspace_name=str(workspace.get("name", "")),
        plan_assume_role_arns=_plan_assume_role_arns(workspace),
        plan_role_arn=plan_role_arn,
        plan_secret_arns=_plan_secret_arns(run, workspace),
        project_id=project_of(workspace),
    )
    identity = _workload_identity(
        variables["env"], workspace_id, str(workspace.get("name", "")), run_id, phase, settings=resolved
    )

    return {
        "run_id": run_id,
        "workspace_id": workspace_id,
        "phase": phase,
        "plan_only": bool(run.get("plan_only", False)),
        "is_destroy": bool(run.get("is_destroy", False)),
        "engine": str(workspace.get("engine", "terraform")),
        "engine_version": str(workspace.get("engine_version", "")),
        "working_directory": str(workspace.get("working_directory", "")),
        "config_url": presigned_get(
            resolved.ARTIFACTS_BUCKET,
            str(config_version["key"]),
            ARTIFACT_URL_TTL,
            region_name=region,
            endpoint_url=endpoint,
        ).url,
        "backend": {
            "bucket": resolved.STATE_BUCKET,
            "key": workspace_state_key,
            "region": region,
            "kms_key_id": resolved.STATE_KMS_KEY_ARN,
            "credentials": state.as_dict(),
        },
        "run_role_arn": (phase == "plan" and plan_role_arn) or role_arn,
        "aws_credentials": provider.as_dict(),
        "terraform_variables": variables["terraform"],
        "hcl_variables": variables["hcl"],
        "environment_variables": variables["env"],
        "sensitive_variables": resolved_variables.sensitive,
        "artifacts": _artifacts(run_id, phase, settings=resolved),
        "policy_sets": policy_sets,
        "registry": registry_credentials.issue(run, settings=resolved),
        "api": api_credentials.issue(run, workspace, settings=resolved),
        "workload_identity": identity,
        **run_options.bundle_fields(run, settings=resolved),
    }


def _artifacts(run_id: str, phase: Phase, *, settings: Settings) -> dict[str, str | None]:
    """Presigned URLs the runner reads from, for one run.

    Only the read direction is minted with the bundle. An upload's URL signs the
    exact `Content-Length` the client will send, and that is unknown until the
    artifact exists, so each upload is requested separately by `artifact_upload`.

    An apply also gets the working directory its plan archived, so it applies the
    saved plan where the plan left installed modules and generated files, as HCP
    Terraform does. A plan from a runner that predates the archive left none, and
    that apply reads the configuration as before.
    """

    def url(key: str) -> str:
        return presigned_get(
            settings.ARTIFACTS_BUCKET,
            key,
            ARTIFACT_URL_TTL,
            region_name=settings.AWS_REGION_NAME,
            endpoint_url=settings.s3_endpoint_url,
        ).url

    workdir = workdir_key(run_id)
    return {
        "plan_get_url": url(plan_key(run_id)),
        "workdir_get_url": url(workdir) if phase == "apply" and _artifact_exists(workdir, settings) else None,
    }


def _artifact_exists(key: str, settings: Settings) -> bool:
    """Whether the artifacts bucket holds `key`."""
    try:
        _s3(settings).head_object(Bucket=settings.ARTIFACTS_BUCKET, Key=key)
    except ClientError as error:
        if str(error.response.get("Error", {}).get("Code", "")) in {"NoSuchKey", "404", "NotFound"}:
            return False
        raise
    return True


def artifact_upload(
    run_id: str,
    artifact: str,
    size_bytes: int,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Mint the presigned PUT for one of a run's artifacts, at an exact size.

    `presigned_put` signs `Content-Type` and `ContentLength` into the URL, so the
    caller has to declare the byte count up front and send the returned headers
    verbatim. Signing a fixed ceiling instead would reject every real upload,
    since the runner's `Content-Length` is the artifact's own length.

    The log keys are per phase, and the phase is derived from the run's status the
    way the bundle derives it, so a plan-phase runner cannot overwrite an apply's
    transcript by asking for it.

    Raises:
        RunNotFoundError: No such run.
        ArtifactTooLargeError: `size_bytes` is above the artifact's ceiling.
        ValueError: `artifact` is not a kind this run uploads, including
            `outputs_json` outside the apply phase, and `workdir` or
            `policy_results` outside the plan.
    """
    resolved = settings or get_settings()
    run = get_run(run_id, settings=resolved)
    phase = _phase_for_status(str(run.get("status", "")))

    if artifact == "plan":
        key, content_type, ceiling = plan_key(run_id), PLAN_CONTENT_TYPE, MAX_PLAN_BYTES
    elif artifact == "plan_json":
        key, content_type, ceiling = plan_json_key(run_id), PLAN_JSON_CONTENT_TYPE, MAX_PLAN_BYTES
    elif artifact == "log":
        key, content_type, ceiling = log_key(run_id, phase), LOG_CONTENT_TYPE, MAX_LOG_BYTES
    elif artifact == "live_log":
        key, content_type, ceiling = live_log_key(run_id, phase), LOG_CONTENT_TYPE, MAX_LOG_BYTES
    elif artifact == "outputs_json" and phase == "apply":
        key, content_type, ceiling = outputs_key(run_id), PLAN_JSON_CONTENT_TYPE, MAX_OUTPUTS_BYTES
    elif artifact == "workdir" and phase == "plan":
        key, content_type, ceiling = workdir_key(run_id), WORKDIR_CONTENT_TYPE, MAX_PLAN_BYTES
    elif artifact == "policy_results" and phase == "plan":
        key, content_type, ceiling = policy_results_key(run_id), PLAN_JSON_CONTENT_TYPE, MAX_POLICY_RESULTS_BYTES
    else:
        msg = f"{artifact} is not an artifact this run uploads"
        raise ValueError(msg)

    if size_bytes > ceiling:
        msg = f"{artifact} is {size_bytes} bytes, above the {ceiling} byte ceiling"
        raise ArtifactTooLargeError(msg)

    upload = presigned_put(
        resolved.ARTIFACTS_BUCKET,
        key,
        content_type,
        size_bytes,
        ARTIFACT_URL_TTL,
        region_name=resolved.AWS_REGION_NAME,
        endpoint_url=resolved.s3_endpoint_url,
    )
    return {"url": upload.url, "headers": dict(upload.headers), "expires_in": ARTIFACT_URL_TTL}


COMMIT_MESSAGE_MAX_LENGTH: Final = 4096
"""Longer commit messages are cut here. The run page shows the first line."""


def record_commit_message(run_id: str, message: str, *, settings: Settings | None = None) -> None:
    """Store a VCS run's commit message on its `vcs` block, once reporting read it.

    The upload carries no message, so the report reads it through the App and
    records it here for the run pages. The status is untouched, so the stream
    record this write makes is dropped by the reports consumer.
    """
    resolved = settings or get_settings()
    try:
        _runs(resolved).update(
            {"run_id": run_id},
            update_expression="SET #vcs.#message = :message",
            expression_values={":message": message[:COMMIT_MESSAGE_MAX_LENGTH]},
            expression_names={"#vcs": "vcs", "#message": "commit_message"},
            condition=Attr("vcs").exists(),
        )
    except ConditionFailed:
        return


def record_pull_request(run_id: str, number: int, url: str, *, settings: Settings | None = None) -> None:
    """Store the pull request a push run's commit came from on its `vcs` block.

    A push from merging a pull request links back to it on the run pages, the way
    HCP Terraform does. Reporting finds it through the App; the status is untouched,
    so the stream record this write makes is dropped by the reports consumer.
    """
    resolved = settings or get_settings()
    try:
        _runs(resolved).update(
            {"run_id": run_id},
            update_expression="SET #vcs.#pull = :pull",
            expression_values={":pull": {"number": int(number), "url": url}},
            expression_names={"#vcs": "vcs", "#pull": "pull_request"},
            condition=Attr("vcs").exists(),
        )
    except ConditionFailed:
        return


BASE_RETIRED_ATTRIBUTE: Final = "base_retired"
"""The run attribute naming the base a pull request moved to when it retired this plan."""


def mark_superseded(run_id: str, by_run_id: str, by_sha: str, *, settings: Settings | None = None) -> bool:
    """Record on a pull request plan the newer run that replaced it. Returns whether it was marked.

    The first newer run to mark it stands. The status is untouched, so the stream
    record this write makes is dropped by the reports consumer.
    """
    resolved = settings or get_settings()
    try:
        _runs(resolved).update(
            {"run_id": run_id},
            update_expression="SET #superseded = :by",
            expression_values={":by": {"run_id": by_run_id, "sha": by_sha}},
            expression_names={"#superseded": "superseded_by"},
            condition=Attr("run_id").exists() & Attr("superseded_by").not_exists(),
        )
    except ConditionFailed:
        return False
    return True


def mark_base_retired(run_id: str, base_branch: str, head_sha: str, *, settings: Settings | None = None) -> bool:
    """Record on a pull request plan that the pull request moved to a base its workspace no longer plans.

    A retired plan reports nothing more to GitHub: neither its workspace check nor the
    commit's aggregate. The first mark stands, and the status is untouched, so the
    stream record this write makes is dropped by the reports consumer.

    Args:
        run_id: The plan to retire.
        base_branch: The base branch the pull request moved to.
        head_sha: The pull request's head when it moved.
        settings: The environment's settings.

    Returns:
        Whether this call marked the run.
    """
    resolved = settings or get_settings()
    try:
        _runs(resolved).update(
            {"run_id": run_id},
            update_expression="SET #retired = :retired",
            expression_values={":retired": {"base_branch": base_branch, "head_sha": head_sha}},
            expression_names={"#retired": BASE_RETIRED_ATTRIBUTE},
            condition=Attr("run_id").exists() & Attr(BASE_RETIRED_ATTRIBUTE).not_exists(),
        )
    except ConditionFailed:
        return False
    return True


REPORTED_STATUS_ATTRIBUTE: Final = "reported_status"
"""The run attribute holding the terminal status GitHub was last settled with."""

RECONCILE_ATTEMPTS_ATTRIBUTE: Final = "reconcile_attempts"
"""The run attribute counting the reconcile sweeps that failed to report it."""

DISPATCH_ATTEMPTS_ATTRIBUTE: Final = "dispatch_attempts"
"""How many dispatch sweeps have failed to start this pending run."""


def mark_reported(run_id: str, status: str, *, settings: Settings | None = None) -> bool:
    """Record on a finished run that its terminal status is settled with GitHub.

    The write holds only while the run still has `status` and does not already carry
    it as reported, so a late stamp never covers a newer status and a repeat report
    writes nothing. The status is untouched, so the stream record this write makes is
    dropped by the reports consumer.

    Args:
        run_id: The run that was reported.
        status: The terminal status that reached GitHub, or that GitHub refused for good.
        settings: The environment's settings.

    Returns:
        Whether this call stamped the run.
    """
    resolved = settings or get_settings()
    try:
        _runs(resolved).update(
            {"run_id": run_id},
            update_expression="SET #reported = :status",
            expression_values={":status": status},
            expression_names={"#reported": REPORTED_STATUS_ATTRIBUTE},
            condition=Attr("status").eq(status)
            & (Attr(REPORTED_STATUS_ATTRIBUTE).not_exists() | Attr(REPORTED_STATUS_ATTRIBUTE).ne(status)),
        )
    except ConditionFailed:
        return False
    return True


def record_reconcile_attempt(run_id: str, *, settings: Settings | None = None) -> bool:
    """Count one reconcile sweep that could not report a run.

    Args:
        run_id: The run the sweep failed to report.
        settings: The environment's settings.

    Returns:
        Whether the run still existed to count against.
    """
    resolved = settings or get_settings()
    try:
        _runs(resolved).update(
            {"run_id": run_id},
            update_expression="ADD #attempts :one",
            expression_values={":one": 1},
            expression_names={"#attempts": RECONCILE_ATTEMPTS_ATTRIBUTE},
            condition=Attr("run_id").exists(),
        )
    except ConditionFailed:
        return False
    return True


def record_dispatch_attempt(run_id: str, *, settings: Settings | None = None) -> int:
    """Count one dispatch sweep that could not start a run.

    Args:
        run_id: The run the sweep failed to start.
        settings: Overrides the resolved settings, for the suite.

    Returns:
        How many sweeps have failed on the run so far, or 0 when the run is gone.
    """
    resolved = settings or get_settings()
    try:
        updated = _runs(resolved).update(
            {"run_id": run_id},
            update_expression="ADD #attempts :one",
            expression_values={":one": 1},
            expression_names={"#attempts": DISPATCH_ATTEMPTS_ATTRIBUTE},
            condition=Attr("run_id").exists(),
            return_values="ALL_NEW",
        )
    except ConditionFailed:
        return 0
    return int((updated or {}).get(DISPATCH_ATTEMPTS_ATTRIBUTE, 0))


def render_run(item: dict[str, Any]) -> dict[str, Any]:
    """Strip the stored-only fields a run row carries, and answer its `reported_status`.

    The task tokens and the token hashes never leave the service: a caller holding a
    confirm task token could confirm a run it has no scope for. `collection` is the
    constant `by_recency` partition key and says nothing to a caller. `created_by` and
    `status_moved_by` name credential ids for the audit trail, which only an admin reads.
    """
    hidden = {
        "confirm_task_token",
        "run_token_hash",
        registry_credentials.HASH_ATTRIBUTE,
        api_credentials.HASH_ATTRIBUTE,
        run_options.SEALED_ATTRIBUTE,
        policy_results.POLICY_SETS_ATTRIBUTE,
        "collection",
        REPORTED_STATUS_ATTRIBUTE,
        RECONCILE_ATTEMPTS_ATTRIBUTE,
        DISPATCH_ATTEMPTS_ATTRIBUTE,
        provenance.PROVENANCE_FIELD,
        provenance.MOVED_BY_FIELD,
    }
    rendered = {field: value for field, value in item.items() if field not in hidden}
    if "status" in rendered:
        rendered["status"] = reported_status(str(rendered["status"]))
    return rendered


__all__ = [
    "ACTIVE_STATUSES",
    "APPLY_REFUSED_EVENT",
    "ARTIFACT_URL_TTL",
    "AUTO_APPLY_ACTOR",
    "AUTO_APPLY_AUTHORIZED_ATTRIBUTE",
    "AUTO_APPLY_EVENT",
    "AUTO_APPLY_SOURCES",
    "BASE_RETIRED_ATTRIBUTE",
    "CAUSE_MAX_LENGTH",
    "COMMIT_MESSAGE_MAX_LENGTH",
    "CONFIG_VERSION_PLAN_ONLY_CODE",
    "CONFIRMABLE_STATUSES",
    "CONSUMED_TOKEN_ERRORS",
    "DEFAULT_RUN_PAGE_SIZE",
    "DESTROY_PLAN_NOT_ALLOWED_CODE",
    "DIAGNOSTICS_STORED_MAX_CHARACTERS",
    "DISCARDABLE_STATUSES",
    "DISPATCH_ATTEMPTS_ATTRIBUTE",
    "ERROR_MAX_LENGTH",
    "EXPLAINED_CAUSE_MAX_LENGTH",
    "EXPLAINED_FAILURES",
    "FAILURE_LINE_MAX_LENGTH",
    "FAILURE_LOG_EVENTS",
    "LOG_PAGE_CALLS",
    "MAX_LOG_TAIL",
    "MAX_RUN_PAGE_SIZE",
    "NON_TERMINAL_STATUSES",
    "PARKABLE_STATUSES",
    "RECONCILE_ATTEMPTS_ATTRIBUTE",
    "REPORTED_STATUS_ATTRIBUTE",
    "RUN_ID_PREFIX",
    "RUN_TOKEN_TTL",
    "SAVED_PLAN_STALE_MESSAGE",
    "STALE_PLAN_ACTOR",
    "TERMINAL_STATUSES",
    "VCS_CONFIG_SOURCES",
    "WORKSPACE_BUSY_MESSAGE",
    "ArtifactTooLargeError",
    "AutoApplyNotPermittedError",
    "ConfigVersionNotReadyError",
    "ConfigVersionPlanOnlyError",
    "DestroyPlanNotAllowedError",
    "PendingRunRoleMissingError",
    "PhaseMismatchError",
    "PlanNotFoundError",
    "RunNotCancellableError",
    "RunNotConfirmableError",
    "RunNotDiscardableError",
    "RunNotFoundError",
    "SavedPlanStaleError",
    "StateKmsKeyMissingError",
    "WorkspaceBusyError",
    "active_run",
    "apply_refusal",
    "artifact_upload",
    "auto_apply_eligible",
    "auto_confirm_run",
    "bare_failure_error",
    "cancel_run",
    "confirm_run",
    "create_run",
    "decision",
    "discard_if_stale",
    "discard_run",
    "dispatch_pending_run",
    "explain_runner_failure",
    "fail_phase_task",
    "failure_line",
    "finish_run",
    "get_run",
    "is_parked_saved_plan",
    "is_plan_only",
    "list_all_runs",
    "list_runs",
    "live_log_key",
    "log_key",
    "log_stream_name",
    "mark_base_retired",
    "mark_reported",
    "mark_superseded",
    "outputs_key",
    "plan_json_key",
    "plan_key",
    "prune_semaphore",
    "record_commit_message",
    "record_diagnostics",
    "record_dispatch_attempt",
    "record_phase_result",
    "record_pull_request",
    "record_reconcile_attempt",
    "release_semaphore",
    "render_run",
    "run_bundle",
    "run_logs",
    "run_plan",
    "saved_plan_is_stale",
    "semaphore_holders",
    "settle_run",
    "start_run",
    "state_identity",
    "state_key",
    "store_confirm_task_token",
    "summarise_outputs",
    "summarise_plan",
]
