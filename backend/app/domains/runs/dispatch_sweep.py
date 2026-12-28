"""The dispatch sweep: pending runs nothing is going to start, started again or failed.

A pending run is started by its own create or by the ending of the run ahead of it. Both
happen once. A create whose `StartExecution` call failed, or a promotion that failed or
missed the run, leaves it `pending` with nothing left to move it, and an applying run
left like that also holds up every later run on its workspace.

The VCS reconcile schedule invokes this sweep first. It reads `by_recency` from the
start of its window onward and hands every run that has been pending for `STUCK_AFTER`
to `service.dispatch_pending_run`, oldest first, which leaves a run that is legitimately
queued alone. Starting is idempotent, because the execution is named after the run. A
run that fails `MAX_ATTEMPTS` sweeps, or whose execution already ran and closed, is
marked errored so its workspace's queue moves on.

Every run found stuck is logged under `STUCK_EVENT`, which the stuck pending alarm
counts. A run waiting its turn is never logged that way, however long it waits.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, TypedDict

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from app.common.db import repositories
from app.common.db.tables import RUNS_BY_RECENCY_INDEX, RUNS_COLLECTION

from . import reconcile, service

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.common.composition.settings import Settings

_log = logging.getLogger(__name__)

CREATED_WITHIN: Final = timedelta(days=7)
"""How far back a run's creation may lie for the sweep to look at it."""

STUCK_AFTER: Final = timedelta(minutes=5)
"""How long a run may be pending before the sweep looks at it."""

PROMOTION_GRACE: Final = timedelta(minutes=2)
"""How long after the run ahead last changed the sweep leaves the promotion to its ending."""

MAX_STUCK_PER_SWEEP: Final = 10
"""The most stuck runs one sweep starts or fails, which bounds its Step Functions calls."""

MAX_ATTEMPTS: Final = 6
"""How many sweeps may fail to start a run before it is marked errored."""

STUCK_EVENT: Final = "runs.dispatch_sweep.stuck"
"""The structured `event` each stuck run is logged under, which the alarm's metric filter matches."""

SWEPT_EVENT: Final = "runs.dispatch_sweep.swept"
"""The structured `event` every sweep's summary is logged under."""

EXECUTION_CLOSED_ERROR: Final = "ExecutionAlreadyExists"
"""The Step Functions error for a run whose execution already ran and closed."""

UNDISPATCHED_MESSAGE: Final = (
    "The control plane could not start this run, so it was failed to free its workspace's queue. Queue a new run."
)
"""The error a run the sweep gave up on carries."""

type Outcome = Literal["waiting", "started", "retrying", "errored"]


class DispatchSweepResult(TypedDict):
    """What one sweep found and did, `found` counting only the stuck runs."""

    found: int
    waiting: int
    started: int
    errored: int
    failed: int


def pending_runs(*, now: datetime, settings: Settings) -> list[str]:
    """The ids of the runs that have been pending for at least `STUCK_AFTER`, oldest first.

    Args:
        now: The sweep's time, an aware datetime.
        settings: The environment's settings.

    Returns:
        Every such run id created within `CREATED_WITHIN` of `now`.
    """
    key = Key("collection").eq(RUNS_COLLECTION) & Key("run_id").gte(reconcile.run_id_floor(now - CREATED_WITHIN))
    table = repositories.runs(settings)
    items = table.iter_all(
        table.query_pages(
            key,
            index_name=RUNS_BY_RECENCY_INDEX,
            filter_expression=Attr("status").eq("pending")
            & Attr("created_at").lt(reconcile.iso_seconds(now - STUCK_AFTER)),
            page_size=reconcile.QUERY_PAGE_SIZE,
            projection="run_id",
        ),
        reason="cleanup-sweep",
    )
    return [str(item["run_id"]) for item in items]


def _promotion_due(run: Mapping[str, Any], *, now: datetime, settings: Settings) -> bool:
    """Whether the run ahead changed so recently that its own ending may still be promoting this one.

    Args:
        run: The pending run.
        now: The sweep's time.
        settings: The environment's settings.

    Returns:
        True when `queued_behind` names a run updated within `PROMOTION_GRACE`.
    """
    ahead = str(run.get("queued_behind") or "")
    if not ahead.startswith(service.RUN_ID_PREFIX):
        return False
    try:
        blocker = service.get_run(ahead, consistent=True, settings=settings)
    except service.RunNotFoundError:
        return False
    return str(blocker.get("updated_at", "")) >= reconcile.iso_seconds(now - PROMOTION_GRACE)


def _give_up_or_retry(run_id: str, error: Exception, *, settings: Settings) -> Outcome:
    """Count a failed start, marking the run errored once retrying it is pointless.

    Args:
        run_id: The run that could not be started.
        error: What the start raised.
        settings: The environment's settings.

    Returns:
        `errored` when the run was failed, `retrying` when a later sweep tries it again.
    """
    closed = isinstance(error, ClientError) and error.response.get("Error", {}).get("Code") == EXECUTION_CLOSED_ERROR
    attempts = service.record_dispatch_attempt(run_id, settings=settings)
    if not closed and attempts < MAX_ATTEMPTS:
        return "retrying"
    service.finish_run(run_id, "errored", error=UNDISPATCHED_MESSAGE, settings=settings)
    return "errored"


def _dispatch(run_id: str, *, now: datetime, settings: Settings) -> Outcome:
    """Dispatch one pending run and log it when it was stuck.

    Args:
        run_id: The run to look at.
        now: The sweep's time.
        settings: The environment's settings.

    Returns:
        What became of the run. `waiting` covers one that left `pending` on its own.
    """
    run = service.get_run(run_id, consistent=True, settings=settings)
    if str(run.get("status", "")) != "pending" or _promotion_due(run, now=now, settings=settings):
        return "waiting"
    cause = ""
    outcome: Outcome = "started"
    try:
        dispatched = service.dispatch_pending_run(run_id, settings=settings)
    except Exception as error:  # noqa: BLE001
        cause = type(error).__name__
        outcome = _give_up_or_retry(run_id, error, settings=settings)
    else:
        if str(dispatched.get("status", "")) not in service.EXECUTING_STATUSES:
            return "waiting"
    _log.warning(
        "A run was stuck pending with nothing ahead of it.",
        extra={
            "event": STUCK_EVENT,
            "run_id": run_id,
            "workspace_id": str(run.get("workspace_id", "")),
            "created_at": str(run.get("created_at", "")),
            "outcome": outcome,
            "error": cause,
        },
    )
    return outcome


def sweep(*, settings: Settings, now: datetime | None = None) -> DispatchSweepResult:
    """Start every pending run nothing is ahead of, failing the ones that cannot start.

    One run's failure leaves the rest of the sweep alone.

    Args:
        settings: The environment's settings.
        now: The sweep's time, defaulting to the current time.

    Returns:
        How many runs were stuck, and how many of all those looked at were left waiting,
        started, marked errored or failed to move.
    """
    moment = now or datetime.now(UTC)
    result = DispatchSweepResult(found=0, waiting=0, started=0, errored=0, failed=0)
    for run_id in pending_runs(now=moment, settings=settings):
        if result["found"] >= MAX_STUCK_PER_SWEEP:
            break
        try:
            outcome = _dispatch(run_id, now=moment, settings=settings)
        except Exception as error:  # noqa: BLE001
            _log.exception(
                "The dispatch sweep could not settle a pending run.",
                extra={"event": STUCK_EVENT, "run_id": run_id, "outcome": "failed", "error": type(error).__name__},
            )
            outcome = "retrying"
        if outcome == "waiting":
            result["waiting"] += 1
            continue
        result["found"] += 1
        if outcome == "started":
            result["started"] += 1
        elif outcome == "errored":
            result["errored"] += 1
        else:
            result["failed"] += 1
    _log.info("Swept for runs stuck pending.", extra={"event": SWEPT_EVENT, **result})
    return result


__all__ = [
    "CREATED_WITHIN",
    "MAX_ATTEMPTS",
    "MAX_STUCK_PER_SWEEP",
    "PROMOTION_GRACE",
    "STUCK_AFTER",
    "STUCK_EVENT",
    "SWEPT_EVENT",
    "UNDISPATCHED_MESSAGE",
    "DispatchSweepResult",
    "pending_runs",
    "sweep",
]
