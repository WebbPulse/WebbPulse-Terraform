"""The reconcile sweep: VCS runs whose terminal status never reached GitHub, reported again.

The runs table's stream is the only path from a run to its check, and two things can
leave a check stuck for good: a stretch where nothing consumes the stream, such as an
event source mapping being replaced, and a GitHub call that fails on the one attempt
the reports consumer makes, which never retries. Every report that lands a terminal
status stamps it on the run as `reported_status`, so a finished VCS run without that
stamp is one GitHub never saw end.

A schedule invokes the sweep on its own worker alias. It reads `by_recency` from the
start of its window onward rather than scanning the table, takes at most
`MAX_RUNS_PER_SWEEP` runs oldest first, and reports each through
`reporting.report_run` from a fresh read, the same path the stream takes. The App
shares one REST rate limit with every other report, so one sweep is bounded, and a
run that fails `MAX_ATTEMPTS` sweeps is left alone rather than retried forever. A run
that finished in the last `SETTLE_GRACE` is skipped, since the stream is most likely
reporting it at that moment.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, TypedDict

from boto3.dynamodb.conditions import Attr, ConditionBase, Key
from webbpulse.dynamodb import new_ulid

from app.common.db import repositories
from app.common.db.tables import RUNS_BY_RECENCY_INDEX, RUNS_COLLECTION

from . import reporting, service

if TYPE_CHECKING:
    from app.common.composition.settings import Settings

_log = logging.getLogger(__name__)

CREATED_WITHIN: Final = timedelta(hours=24)
"""How far back a run's creation may lie for the sweep to look at it."""

SETTLE_GRACE: Final = timedelta(minutes=2)
"""How long after a run finished the sweep leaves it to the stream."""

MAX_RUNS_PER_SWEEP: Final = 10
"""The most runs one sweep reports, which bounds its GitHub calls."""

MAX_ATTEMPTS: Final = 6
"""How many sweeps may fail to report a run before it is left alone."""

QUERY_PAGE_SIZE: Final = 100
"""How many index items one query page reads before the filter applies."""

ULID_TIME_LENGTH: Final = 10
"""The leading ULID characters that encode its millisecond timestamp."""

ULID_RANDOM_LENGTH: Final = 16
"""The trailing ULID characters that carry its randomness."""

SWEPT_EVENT: Final = "runs.reconcile.swept"
"""The structured `event` every sweep's summary is logged under."""


class SweepResult(TypedDict):
    """What one sweep found and did."""

    found: int
    reported: int
    failed: int


def run_id_floor(moment: datetime) -> str:
    """The smallest run id a run created at `moment` or later can have.

    Run ids are `run-` and a ULID, minted or derived from the upload's time, so they
    sort by creation time and a key condition on them bounds the read to a window.

    Args:
        moment: An aware datetime.

    Returns:
        `run-` followed by the ULID time of `moment` and the lowest randomness.
    """
    return f"{service.RUN_ID_PREFIX}{new_ulid(moment)[:ULID_TIME_LENGTH]}{'0' * ULID_RANDOM_LENGTH}"


def iso_seconds(moment: datetime) -> str:
    """`moment` in the form `now_iso` stamps `finished_at` with, so the two compare as strings."""
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def unreported_filter(settled_before: datetime) -> ConditionBase:
    """The filter a run must pass to be reported again.

    Args:
        settled_before: A run that finished after this is left to the stream.

    Returns:
        A condition holding for a VCS run in a terminal status that differs from its
        `reported_status`, that fewer than `MAX_ATTEMPTS` sweeps failed on, and that
        finished before `settled_before` or carries no `finished_at`.
    """
    reported = service.REPORTED_STATUS_ATTRIBUTE
    attempts = service.RECONCILE_ATTEMPTS_ATTRIBUTE
    return (
        Attr("source").is_in([reporting.SOURCE_PUSH, reporting.SOURCE_PR])
        & Attr("status").is_in(sorted(service.TERMINAL_STATUSES))
        & (Attr(reported).not_exists() | Attr(reported).ne(Attr("status")))
        & (Attr(attempts).not_exists() | Attr(attempts).lt(MAX_ATTEMPTS))
        & (Attr("finished_at").not_exists() | Attr("finished_at").lt(iso_seconds(settled_before)))
    )


def unreported_runs(*, now: datetime, settings: Settings, limit: int = MAX_RUNS_PER_SWEEP) -> list[str]:
    """The ids of the finished VCS runs GitHub has not seen end, oldest first.

    Args:
        now: The sweep's time, an aware datetime.
        settings: The environment's settings.
        limit: The most run ids to return.

    Returns:
        Up to `limit` run ids created within `CREATED_WITHIN` of `now`.
    """
    key = Key("collection").eq(RUNS_COLLECTION) & Key("run_id").gte(run_id_floor(now - CREATED_WITHIN))
    table = repositories.runs(settings)
    items = table.iter_all(
        table.query_pages(
            key,
            index_name=RUNS_BY_RECENCY_INDEX,
            filter_expression=unreported_filter(now - SETTLE_GRACE),
            page_size=QUERY_PAGE_SIZE,
            projection="run_id",
        ),
        reason="cleanup-sweep",
        max_items=limit,
    )
    return [str(item["run_id"]) for item in items]


def sweep(*, settings: Settings, now: datetime | None = None) -> SweepResult:
    """Report every run `unreported_runs` finds, counting a failed sweep on each it could not.

    Reporting never raises, so one run's failure leaves the rest of the sweep alone.

    Args:
        settings: The environment's settings.
        now: The sweep's time, defaulting to the current time.

    Returns:
        How many runs were found, reported and failed.
    """
    run_ids = unreported_runs(now=now or datetime.now(UTC), settings=settings)
    reported = 0
    for run_id in run_ids:
        if reporting.report_run(run_id, settings=settings):
            reported += 1
        else:
            service.record_reconcile_attempt(run_id, settings=settings)
    result = SweepResult(found=len(run_ids), reported=reported, failed=len(run_ids) - reported)
    _log.info("Swept for VCS runs whose end never reached GitHub.", extra={"event": SWEPT_EVENT, **result})
    return result


__all__ = [
    "CREATED_WITHIN",
    "MAX_ATTEMPTS",
    "MAX_RUNS_PER_SWEEP",
    "SETTLE_GRACE",
    "SWEPT_EVENT",
    "SweepResult",
    "iso_seconds",
    "run_id_floor",
    "sweep",
    "unreported_filter",
    "unreported_runs",
]
