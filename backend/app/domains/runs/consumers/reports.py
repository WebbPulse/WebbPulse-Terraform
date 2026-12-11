"""The reports consumer: the runs table's stream, turned into GitHub check runs.

Statuses are written from three places, the API, the ingest consumer and the state
machine's direct DynamoDB updates, so the table's stream is the one place every
transition passes. The event source mapping's filter already limits delivery to
inserts and updates of VCS sourced runs.

The report is built from the record's new image, the run as that write left it. A
stream delivers one item's records in order, so reporting each image in turn shows
every transition, including a `pending` that a fresh read would already see as
`planning`. A record whose status did not move is dropped, since every other field a
run carries is either reported with its status or not reported at all, except the
mark a newer commit leaves on a finished pull request plan, which the comment shows.

This consumer never raises. Reporting is a side effect of a run and must not hold up
the stream shard, so a fault is logged by `reporting.report_run` and the record is
acknowledged. Every record it drops is logged at info under `runs.report.dropped` with
the reason, so a transition that never reached GitHub can be told apart from one that
never reached this consumer.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final, Literal

from webbpulse.events import deserialize_image

from app.domains.runs import reporting

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.common.composition.settings import Settings

_log = logging.getLogger(__name__)

STREAM_EVENT_SOURCE = "aws:dynamodb"
"""The `eventSource` every DynamoDB Streams record carries."""

VCS_SOURCES = frozenset({reporting.SOURCE_PUSH, reporting.SOURCE_PR})

DROPPED_EVENT: Final = "runs.report.dropped"
"""The structured `event` every record this consumer acknowledges unreported is logged under."""

type DropReason = Literal["not_a_write", "not_vcs", "no_run_id", "status_unchanged"]


def is_stream_record(record: Mapping[str, Any]) -> bool:
    """Whether a record came from a DynamoDB stream rather than a queue."""
    return record.get("eventSource") == STREAM_EVENT_SOURCE


def _newly_superseded(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """Whether this write marked the run superseded, which the pull request comment shows."""
    return bool(new.get("superseded_by")) and not old.get("superseded_by")


def drop_reason(record: Mapping[str, Any]) -> DropReason | None:
    """Why a stream record is not reported, or `None` when it should be.

    Args:
        record: One DynamoDB Streams record from the runs table.

    Returns:
        `not_a_write` for anything but an insert or a modify, `not_vcs` for a run no
        repository triggered, `no_run_id` for an image without one, `status_unchanged`
        for a write that left the status as it was and did not newly supersede the
        run, and `None` for a record to report.
    """
    if record.get("eventName") not in ("INSERT", "MODIFY"):
        return "not_a_write"
    new = deserialize_image(record, "NewImage")
    if str(new.get("source", "")) not in VCS_SOURCES:
        return "not_vcs"
    if not new.get("run_id"):
        return "no_run_id"
    old = deserialize_image(record, "OldImage")
    if old and str(old.get("status", "")) == str(new.get("status", "")) and not _newly_superseded(old, new):
        return "status_unchanged"
    return None


def reportable_image(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The run image a stream record should be reported with, or `None` to drop it."""
    if drop_reason(record) is not None:
        return None
    return dict(deserialize_image(record, "NewImage"))


def _log_drop(record: Mapping[str, Any], reason: DropReason) -> None:
    """Log one record acknowledged unreported, with what it carried and why.

    Args:
        record: The dropped stream record.
        reason: Why it was dropped.
    """
    new = deserialize_image(record, "NewImage")
    old = deserialize_image(record, "OldImage")
    _log.info(
        "Dropped a runs stream record without reporting it.",
        extra={
            "event": DROPPED_EVENT,
            "reason": reason,
            "event_name": str(record.get("eventName", "")),
            "run_id": str(new.get("run_id", "") or old.get("run_id", "")),
            "source": str(new.get("source", "")),
            "status": str(new.get("status", "")),
            "old_status": str(old.get("status", "")),
        },
    )


def reportable_run_id(record: Mapping[str, Any]) -> str | None:
    """The run id a stream record should be reported for, or `None` to drop it."""
    image = reportable_image(record)
    return None if image is None else str(image["run_id"])


def handle_record(record: Mapping[str, Any], *, settings: Settings | None = None) -> bool:
    """Report the run one stream record names. Returns whether anything was posted."""
    try:
        reason = drop_reason(record)
        if reason is not None:
            _log_drop(record, reason)
            return False
        image = dict(deserialize_image(record, "NewImage"))
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "Dropped a runs stream record that could not be read.",
            extra={"event": "runs.report.unreadable", "error_type": type(exc).__name__},
        )
        return False
    return reporting.report_run(str(image["run_id"]), image=image, settings=settings)


__all__ = [
    "DROPPED_EVENT",
    "STREAM_EVENT_SOURCE",
    "DropReason",
    "drop_reason",
    "handle_record",
    "is_stream_record",
    "reportable_image",
    "reportable_run_id",
]
