"""The confirmations consumer: lands the state machine's task token on its run.

A DynamoDB integration cannot carry a Step Functions task token, so the
`AwaitConfirmation` state sends the token to the confirmations queue instead and
this route stores it. Until it lands, `POST /runs/{id}/confirm` has no token to
send success on and answers 409, so the window between the plan finishing and the
message being consumed is the only time a planned run cannot be confirmed.

Raising is how a record is retried. The event source mapping runs with a batch
size of one and `ReportBatchItemFailures`, so a raise returns that one message to
the queue and, once its receives are exhausted, parks it on the dead letter queue
rather than dropping the token silently.

Landing the token is also the moment a run on an auto-apply workspace is confirmed:
`service.auto_confirm_run` confirms it as the system, so the state machine needs no
separate path and a run that is not eligible simply waits for a person.

The route itself lives in `dispatch`, which owns the adapter's single pass-through
path and hands this module the records whose `kind` names it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.domains.runs import service

if TYPE_CHECKING:
    from app.common.composition.settings import Settings

_log = logging.getLogger(__name__)

CONFIRMATION_KIND = "run_confirmation_requested"
"""The `kind` the state machine stamps on a confirmation message. Anything else on
this queue is not ours to act on."""

STORABLE_STATUSES = frozenset({"awaiting_confirmation"})
"""Where a run must be for a token to land on it.

The plan phase result moves the run to `awaiting_confirmation` before the state
machine reaches `AwaitConfirmation`, so that is the status the message arrives
against. A run that was cancelled or discarded in between is in none of these and
the record fails, which parks the message rather than reviving a finished run.
"""


class MalformedConfirmationError(Exception):
    """The message body is not a confirmation this consumer can act on."""


def parse_body(record: Mapping[str, Any]) -> tuple[str, str]:
    """The run id and task token one queue record carries.

    Raises:
        MalformedConfirmationError: The body is not JSON, is not an object, is not a
            `run_confirmation_requested`, or is missing either field. Each is a
            permanent fault, but it still raises so the message parks on the dead
            letter queue instead of vanishing with a task token nobody holds.
    """
    raw = record.get("body")
    if not isinstance(raw, str) or not raw.strip():
        msg = "The record carries no body."
        raise MalformedConfirmationError(msg)

    try:
        body = json.loads(raw)
    except ValueError as error:
        msg = "The body is not JSON."
        raise MalformedConfirmationError(msg) from error

    if not isinstance(body, Mapping):
        msg = "The body is not a JSON object."
        raise MalformedConfirmationError(msg)

    kind = str(body.get("kind", ""))
    if kind != CONFIRMATION_KIND:
        msg = f"The body is a {kind or 'kindless'} message, not a {CONFIRMATION_KIND}."
        raise MalformedConfirmationError(msg)

    run_id = str(body.get("run_id", "") or "")
    task_token = str(body.get("task_token", "") or "")
    if not run_id:
        msg = "The body names no run."
        raise MalformedConfirmationError(msg)
    if not task_token:
        msg = "The body carries no task token."
        raise MalformedConfirmationError(msg)
    return run_id, task_token


def handle_record(record: Mapping[str, Any], *, settings: Settings | None = None) -> None:
    """Store one confirmation's task token against its run, then auto-apply it if it may.

    The write is conditional on the run still awaiting a confirmation, so a token
    cannot land on a run that was cancelled, discarded or already confirmed while
    the message sat on the queue. The auto-apply never raises past its own fallback,
    so a stored token is never retried into the dead letter queue by it.

    Raises:
        MalformedConfirmationError: The body is not a usable confirmation.
        RunNotFoundError: No such run, or it is no longer awaiting a confirmation.
    """
    run_id, task_token = parse_body(record)

    service.store_confirm_task_token(
        run_id,
        task_token,
        expected_statuses=STORABLE_STATUSES,
        settings=settings,
    )
    _log.info(
        "Stored a run's confirmation task token.",
        extra={"event": "runs.confirmation.stored", "run_id": run_id},
    )
    try:
        service.auto_confirm_run(run_id, settings=settings)
    except Exception:  # noqa: BLE001
        _log.exception(
            "Could not decide whether to auto-apply a run, leaving it for a person.",
            extra={"event": "runs.run.auto_apply_failed", "run_id": run_id},
        )


__all__ = [
    "CONFIRMATION_KIND",
    "STORABLE_STATUSES",
    "MalformedConfirmationError",
    "handle_record",
    "parse_body",
]
