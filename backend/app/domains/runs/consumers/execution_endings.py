"""The execution endings consumer: finishes a run whose execution ended without doing so.

Every failing path of the run state machine ends in a `Mark*` state that writes the
run's terminal status, retried on throttling and other transient faults. A write
that still fails, an execution that times out, or one stopped from the console ends
the execution with the run left in a live status, holding its workspace queue and a
semaphore slot until someone notices. An EventBridge rule on Step Functions
`Execution Status Change` for the run state machine delivers every `FAILED`,
`TIMED_OUT` and `ABORTED` ending here, stamped with this kind by the rule's input
transformer, and this finishes the run through `finish_run` and drops its slot.

The execution name is the run id, so no lookup is needed. Most deliveries are of a
run the state machine or the API already finished, and those are left alone.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from app.domains.runs import service

if TYPE_CHECKING:
    from app.common.composition.settings import Settings

_log = logging.getLogger(__name__)

KIND: Final = "run_execution_ended"
"""The `kind` the EventBridge rule's input transformer stamps on the message."""

ENDED_STATUSES: Final = frozenset({"FAILED", "TIMED_OUT", "ABORTED"})
"""The execution statuses that can leave a run unfinished."""

CANCELLED_ERROR: Final = "RunCancelled"
"""The error name an execution stopped by the API's cancel carries."""

DISCARDED_ERROR: Final = "RunDiscarded"
"""The error name an execution stopped by the API's discard carries."""

STOPPED_STATUSES: Final[Mapping[str, str]] = {CANCELLED_ERROR: "cancelled", DISCARDED_ERROR: "discarded"}
"""The run status each error name of an execution the API stopped stands for."""


class MalformedExecutionEndingError(Exception):
    """The message body is not an execution status change this consumer can act on."""


def parse_body(record: Mapping[str, Any]) -> tuple[str, str, str]:
    """The run id, execution status and error name one queue record carries.

    Raises:
        MalformedExecutionEndingError: The body is not JSON, is not a `run_execution_ended`,
            or carries no execution name and status.
    """
    raw = record.get("body")
    if not isinstance(raw, str) or not raw.strip():
        msg = "The record carries no body."
        raise MalformedExecutionEndingError(msg)
    try:
        body = json.loads(raw)
    except ValueError as error:
        msg = "The body is not JSON."
        raise MalformedExecutionEndingError(msg) from error
    if not isinstance(body, Mapping) or body.get("kind") != KIND:
        msg = f"The body is not a {KIND}."
        raise MalformedExecutionEndingError(msg)
    detail = body.get("detail")
    if not isinstance(detail, Mapping):
        msg = "The body carries no execution detail."
        raise MalformedExecutionEndingError(msg)
    run_id = str(detail.get("name", "") or "")
    status = str(detail.get("status", "") or "")
    if not run_id or not status:
        msg = "The detail carries no execution name and status."
        raise MalformedExecutionEndingError(msg)
    return run_id, status, str(detail.get("error", "") or "")


def handle_record(record: Mapping[str, Any], *, settings: Settings | None = None) -> None:
    """Finish the run one execution ending left live, and drop its semaphore slot.

    Raises:
        MalformedExecutionEndingError: The body is not a usable execution ending, so the
            message parks on the dead letter queue.
    """
    run_id, status, error = parse_body(record)
    if status not in ENDED_STATUSES:
        return
    try:
        run = service.get_run(run_id, consistent=True, settings=settings)
    except service.RunNotFoundError:
        _log.info(
            "Ignoring an execution ending for a run that does not exist.",
            extra={"event": "runs.execution_ending.ignored", "run_id": run_id},
        )
        return
    service.release_semaphore(run_id, settings=settings)
    if str(run.get("status", "")) in service.TERMINAL_STATUSES:
        return
    stopped = STOPPED_STATUSES.get(error) if status == "ABORTED" else None
    service.finish_run(
        run_id,
        stopped or "errored",
        error="" if stopped else f"The run's execution ended {status.replace('_', ' ').lower()}.",
        settings=settings,
    )
    _log.warning(
        "Finished a run its execution left live.",
        extra={"event": "runs.execution_ending.finished", "run_id": run_id, "execution_status": status},
    )


__all__ = [
    "CANCELLED_ERROR",
    "DISCARDED_ERROR",
    "ENDED_STATUSES",
    "KIND",
    "STOPPED_STATUSES",
    "MalformedExecutionEndingError",
    "handle_record",
    "parse_body",
]
