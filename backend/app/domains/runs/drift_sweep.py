"""The drift sweep: a refresh-only, plan only run for every workspace whose check is due.

An hourly schedule invokes it. The setting and the last check sit on the workspace
row, so a sweep with nothing due is one read of the small workspaces table. At most
`MAX_CHECKS_PER_SWEEP` checks start at a time, longest unchecked first, and the rest
wait for the next sweep. Each check is claimed on the workspace row before its run is
created, so two sweeps never check one workspace twice.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, TypedDict

from webbpulse.dynamodb import new_ulid
from webbpulse.pagination import iter_all

from app.common import provenance
from app.common.db import repositories
from app.common.runs.drift_baseline import baseline
from app.common.tfe.resources import ORGANIZATION
from app.common.workspaces import drift

from . import run_options, service

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.common.composition.settings import Settings

_log = logging.getLogger(__name__)

DETAIL_TYPE: Final = "drift-sweep"
"""The `detail-type` of the scheduled event that runs this sweep."""

MAX_CHECKS_PER_SWEEP: Final = 20
"""The most checks one sweep starts, which bounds the runner tasks it can launch at once."""

SWEPT_EVENT: Final = "runs.drift_sweep.swept"
"""The structured `event` every sweep's summary is logged under."""

CHECK_EVENT: Final = "runs.drift_sweep.check"
"""The structured `event` each due workspace's outcome is logged under."""

MESSAGE: Final = "Scheduled drift check"

type Outcome = Literal["started", "skipped"]


class DriftSweepResult(TypedDict):
    """What one sweep did, `due` counting the workspaces whose interval had passed."""

    due: int
    started: int
    skipped: int
    failed: int
    deferred: int


def due_workspaces(*, now: datetime, settings: Settings) -> list[dict[str, Any]]:
    """The workspaces whose own row allows a check now, longest unchecked first.

    Args:
        now: The sweep's time, an aware datetime.
        settings: The environment's settings.

    Returns:
        The workspace rows, a never checked one ahead of every other.
    """
    rows = iter_all(repositories.workspaces(settings).scan_pages(), reason="cleanup-sweep")
    due = [row for row in rows if drift.blocked_reason(row, organization=ORGANIZATION, now=now) is None]
    return sorted(due, key=lambda row: drift.workspace_drift(row)["started_at"] or "")


def _check(workspace: Mapping[str, Any], *, now: datetime, settings: Settings) -> Outcome:
    """Start one workspace's check against its last applied configuration.

    Args:
        workspace: The due workspace's row.
        now: The sweep's time.
        settings: The environment's settings.

    Returns:
        `skipped` when there is nothing to check against or another sweep claimed it.
    """
    workspace_id = str(workspace["workspace_id"])
    applied, reason = baseline(workspace_id, settings=settings)
    run_id = f"{service.RUN_ID_PREFIX}{new_ulid()}"
    if applied is None or not drift.claim(workspace, run_id, now=now, settings=settings):
        _log.info(
            "Skipped a due drift check.",
            extra={"event": CHECK_EVENT, "workspace_id": workspace_id, "outcome": reason or "claimed_elsewhere"},
        )
        return "skipped"
    service.create_run(
        {
            "workspace_id": workspace_id,
            "config_version_id": str(applied["config_version_id"]),
            "plan_only": True,
            "refresh_only": True,
            "run_variables": run_options.bundle_fields(applied, settings=settings)["run_variables"],
            "message": MESSAGE,
        },
        actor=drift.ACTOR,
        run_id=run_id,
        created_by=provenance.system(drift.ACTOR["id"], "drift_detection", str(applied["run_id"])),
        settings=settings,
    )
    _log.info(
        "Started a drift check.",
        extra={"event": CHECK_EVENT, "workspace_id": workspace_id, "run_id": run_id, "outcome": "started"},
    )
    return "started"


def sweep(*, settings: Settings, now: datetime | None = None) -> DriftSweepResult:
    """Start a check on every due workspace, up to the sweep's bound.

    One workspace's failure leaves the rest of the sweep alone. Its claim stands, so it
    is tried again after its interval rather than on every sweep.

    Args:
        settings: The environment's settings.
        now: The sweep's time, defaulting to the current time.

    Returns:
        How many checks were due, started, skipped, failed to start or left to the next sweep.
    """
    moment = now or datetime.now(UTC)
    due = due_workspaces(now=moment, settings=settings)
    result = DriftSweepResult(due=len(due), started=0, skipped=0, failed=0, deferred=0)
    for workspace in due:
        if result["started"] + result["failed"] >= MAX_CHECKS_PER_SWEEP:
            result["deferred"] += 1
            continue
        try:
            outcome = _check(workspace, now=moment, settings=settings)
        except Exception as error:  # noqa: BLE001
            _log.exception(
                "Starting a drift check failed.",
                extra={
                    "event": CHECK_EVENT,
                    "workspace_id": str(workspace.get("workspace_id", "")),
                    "outcome": "failed",
                    "error": type(error).__name__,
                },
            )
            result["failed"] += 1
            continue
        result[outcome] += 1
    _log.info("Swept for due drift checks.", extra={"event": SWEPT_EVENT, **result})
    return result


__all__ = ["DETAIL_TYPE", "MAX_CHECKS_PER_SWEEP", "DriftSweepResult", "due_workspaces", "sweep"]
