"""The drift results consumer: a finished check recorded on its workspace, and its notifications queued.

Reads the runs stream. When a drift check ends, its plan is read for the resources
the refresh found changed outside Terraform and the answer is stored on the workspace
row. A check that did not finish its plan proves nothing either way, so it records a
failure and keeps the earlier answer.

A notification goes out when a workspace becomes drifted and when its checks start
failing, never again while it stays that way. Nothing here raises, because a retry
would send the other stream consumers' notifications again.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from webbpulse.dynamodb import now_iso
from webbpulse.events import deserialize_image

from app.common.composition.settings import Settings, get_settings
from app.common.db.tables import RUNS_COLLECTION
from app.common.notifications import delivery
from app.common.notifications.triggers import ASSESSMENT_DRIFTED, ASSESSMENT_FAILED
from app.common.runs.workspace_runs import TERMINAL_RUN_STATUSES
from app.common.workspaces import drift, reads
from app.domains.runs import service

if TYPE_CHECKING:
    from collections.abc import Mapping

_log = logging.getLogger(__name__)

PLANNED: Final = "planned_and_finished"
"""The status a check that finished its plan ends in."""

RESULT_EVENT: Final = "runs.drift.result"
FAILED_EVENT: Final = "runs.drift.failed"


def finished_check(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The drift check a stream record shows ending, or `None` for any other record."""
    if str(record.get("eventName", "")) != "MODIFY":
        return None
    new = deserialize_image(record, "NewImage")
    if new.get("collection") != RUNS_COLLECTION or not new.get("workspace_id") or not drift.is_drift_check(new):
        return None
    old = deserialize_image(record, "OldImage")
    if new.get("status") not in TERMINAL_RUN_STATUSES or old.get("status") in TERMINAL_RUN_STATUSES:
        return None
    return dict(new)


def check_result(
    run: Mapping[str, Any], plan: Mapping[str, Any] | None, previous: drift.DriftResult | None
) -> drift.DriftResult:
    """What a finished check says about its workspace.

    The error names only how the run ended. The run's own error can quote provider
    output, which takes `runs:read` to see.

    Args:
        run: The finished run.
        plan: Its plan summary, or `None` when it stored none.
        previous: The workspace's last result, whose answer a failed check keeps.

    Returns:
        The result to store.
    """
    status = str(run["status"])
    succeeded = status == PLANNED and plan is not None
    error: str | None = None
    if succeeded and plan is not None:
        count = len(plan["drifted_addresses"])
    else:
        count = previous["resources_drifted"] if previous is not None else 0
        error = "The check stored no plan." if status == PLANNED else f"The check's run ended {status}."
    return drift.DriftResult(
        run_id=str(run["run_id"]),
        succeeded=succeeded,
        drifted=count > 0,
        resources_drifted=count,
        error=error,
        checked_at=str(run.get("finished_at") or run.get("updated_at") or now_iso()),
    )


def trigger_for_result(previous: drift.DriftResult | None, result: drift.DriftResult) -> str | None:
    """The notification a result fires, or `None` when the workspace was already in that state."""
    if not result["succeeded"]:
        return ASSESSMENT_FAILED if previous is None or previous["succeeded"] else None
    if result["drifted"] and (previous is None or not previous["drifted"]):
        return ASSESSMENT_DRIFTED
    return None


def summary_line(result: drift.DriftResult) -> str:
    """The one line a Slack or Discord notification adds about the result."""
    if result["error"] is not None:
        return result["error"]
    count = result["resources_drifted"]
    noun = "resource" if count == 1 else "resources"
    return f"Drift: {count} {noun} changed outside Terraform."


def _plan(run: Mapping[str, Any], *, settings: Settings) -> dict[str, Any] | None:
    """The check's plan summary, or `None` when it did not finish a plan or stored none."""
    if run["status"] != PLANNED:
        return None
    try:
        return service.run_plan(str(run["run_id"]), settings=settings)
    except service.PlanNotFoundError:
        return None


def _record(run: Mapping[str, Any], *, settings: Settings) -> None:
    """Store a finished check's result and queue the notifications it fires."""
    workspace_id = str(run["workspace_id"])
    run_id = str(run["run_id"])
    workspace = reads.get_workspace(workspace_id, settings=settings, consistent=True)
    previous = drift.workspace_drift(workspace)["result"]
    result = check_result(run, _plan(run, settings=settings), previous)
    if not drift.record_result(workspace_id, result, settings=settings):
        return
    trigger = trigger_for_result(previous, result)
    _log.info(
        "Recorded a drift check.",
        extra={
            "event": RESULT_EVENT,
            "workspace_id": workspace_id,
            "run_id": run_id,
            "succeeded": result["succeeded"],
            "drifted": result["drifted"],
            "resources_drifted": result["resources_drifted"],
            "trigger": trigger,
        },
    )
    if trigger is None:
        return
    messages = delivery.messages_for(
        workspace_id,
        run_id,
        trigger=trigger,
        status=str(run["status"]),
        updated_at=result["checked_at"],
        settings=settings,
    )
    summary = summary_line(result)
    delivery.enqueue([{**message, "summary": summary} for message in messages], settings=settings)


def handle_record(record: Mapping[str, Any], *, settings: Settings | None = None) -> None:
    """Record the drift check this record shows ending, never raising."""
    try:
        run = finished_check(record)
        if run is not None:
            _record(run, settings=settings or get_settings())
    except Exception:  # noqa: BLE001
        _log.exception("Recording a drift check failed.", extra={"event": FAILED_EVENT})


__all__ = ["check_result", "finished_check", "handle_record", "summary_line", "trigger_for_result"]
