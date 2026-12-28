"""Scheduled drift detection: a workspace's setting, its last check and the result.

Everything lives in the `drift_detection` map on the workspace row, so checking
whether a workspace is due costs nothing beyond the row the sweep already read. The
workspaces domain writes the setting, the runs domain claims a check and records how
it ended, and both read the map through `workspace_drift`.

A check is an ordinary refresh-only, plan only run. A run counts as one only when its
actor is `ACTOR`, which no request can claim because a request's actor is never of
the `system` kind.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, TypedDict

from boto3.dynamodb.conditions import Attr
from webbpulse.dynamodb import ConditionFailed

from app.common.db import repositories

from .reads import WorkspaceNotFoundError

if TYPE_CHECKING:
    from app.common.composition.settings import Settings

DRIFT_ATTRIBUTE: Final = "drift_detection"
"""The workspace row attribute holding the setting, the last claim and the last result."""

ACTOR: Final[Mapping[str, str]] = {"kind": "system", "id": "drift-detection", "display_name": "Drift detection"}
"""Who a drift check names as having started it, which is also what marks a run as a check."""

DEFAULT_INTERVAL_HOURS: Final = 24
MIN_INTERVAL_HOURS: Final = 1
MAX_INTERVAL_HOURS: Final = 168

DUE_SLACK: Final = timedelta(minutes=10)
"""How early a check may start, so a daily check does not slip an hour with every sweep's jitter."""

CHECK_ABANDONED_AFTER: Final = timedelta(hours=6)
"""How long a claimed check may go without a result before another may replace it."""

ALLOWED_ORGANIZATIONS: Final = frozenset({"WebbPulse"})
"""The organizations whose workspaces may be checked. The plane has no billing, so the only one is its own."""

BlockedReason = Literal[
    "disabled",
    "organization_not_allowed",
    "no_run_role",
    "check_in_progress",
    "not_due",
    "no_applied_run",
    "destroyed",
    "configuration_expired",
]
"""Why a workspace is not checked right now."""


class DriftResult(TypedDict):
    """How one check ended.

    Attributes:
        run_id: The check's run.
        succeeded: Whether the check finished its plan.
        drifted: Whether resources had changed outside Terraform. A failed check keeps the earlier answer.
        resources_drifted: How many resources had changed, kept with `drifted`.
        error: Why the check failed, or `None`.
        checked_at: When the check ended.
    """

    run_id: str
    succeeded: bool
    drifted: bool
    resources_drifted: int
    error: str | None
    checked_at: str


class WorkspaceDrift(TypedDict):
    """A workspace's drift detection as both domains read it.

    Attributes:
        enabled: Whether the workspace is checked on a schedule.
        interval_hours: The hours between checks.
        run_id: The last check claimed, or `None` before the first.
        started_at: When that check was claimed, or `None` before the first.
        result: The last result, or `None` before the first.
    """

    enabled: bool
    interval_hours: int
    run_id: str | None
    started_at: str | None
    result: DriftResult | None


def _stored_result(value: object) -> DriftResult | None:
    """A stored result map as a typed one, or `None` when there is none."""
    if not isinstance(value, Mapping) or not value.get("run_id"):
        return None
    return DriftResult(
        run_id=str(value["run_id"]),
        succeeded=bool(value.get("succeeded", False)),
        drifted=bool(value.get("drifted", False)),
        resources_drifted=int(value.get("resources_drifted", 0)),
        error=str(value["error"]) if value.get("error") else None,
        checked_at=str(value.get("checked_at") or ""),
    )


def workspace_drift(workspace: Mapping[str, Any]) -> WorkspaceDrift:
    """The workspace row's drift detection, off with the default interval when it was never set."""
    raw = workspace.get(DRIFT_ATTRIBUTE)
    stored: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    return WorkspaceDrift(
        enabled=bool(stored.get("enabled", False)),
        interval_hours=int(stored.get("interval_hours", DEFAULT_INTERVAL_HOURS)),
        run_id=str(stored["run_id"]) if stored.get("run_id") else None,
        started_at=str(stored["started_at"]) if stored.get("started_at") else None,
        result=_stored_result(stored.get("result")),
    )


def is_drift_check(run: Mapping[str, Any]) -> bool:
    """Whether a run is a scheduled drift check rather than one a caller or a push started."""
    actor = run.get("actor")
    return isinstance(actor, Mapping) and actor.get("kind") == ACTOR["kind"] and actor.get("id") == ACTOR["id"]


def organization_allowed(organization: str) -> bool:
    """Whether an organization's workspaces may be checked, the one place a paid gate belongs."""
    return organization in ALLOWED_ORGANIZATIONS


def _pace_reason(drift: WorkspaceDrift, *, now: datetime) -> BlockedReason | None:
    """Why the last check rules out another now, or `None` when it does not."""
    if drift["started_at"] is None:
        return None
    age = now - datetime.fromisoformat(drift["started_at"])
    ended = drift["result"] is not None and drift["result"]["run_id"] == drift["run_id"]
    if not ended and age < CHECK_ABANDONED_AFTER:
        return "check_in_progress"
    if age < timedelta(hours=drift["interval_hours"]) - DUE_SLACK:
        return "not_due"
    return None


def blocked_reason(workspace: Mapping[str, Any], *, organization: str, now: datetime) -> BlockedReason | None:
    """Why the workspace row alone rules out a check now, or `None` when it does not.

    Args:
        workspace: The workspace row.
        organization: The organization the workspace belongs to.
        now: The current time, an aware datetime.

    Returns:
        The first reason that applies.
    """
    drift = workspace_drift(workspace)
    if not drift["enabled"]:
        return "disabled"
    if not organization_allowed(organization):
        return "organization_not_allowed"
    if not workspace.get("run_role_arn"):
        return "no_run_role"
    return _pace_reason(drift, now=now)


def configure(workspace_id: str, *, enabled: bool, interval_hours: int, settings: Settings) -> None:
    """Set whether and how often the workspace is checked.

    Turning detection off forgets the last check and its result, so a workspace nobody
    checks is never left marked drifted.

    Args:
        workspace_id: The workspace to change.
        enabled: Whether to check it on a schedule.
        interval_hours: The hours between checks.
        settings: The environment's settings.

    Raises:
        WorkspaceNotFoundError: No such workspace.
    """
    table = repositories.workspaces(settings)
    key = {"workspace_id": workspace_id}
    if enabled:
        try:
            table.update(
                key,
                update_expression="SET #drift.enabled = :enabled, #drift.interval_hours = :interval",
                expression_names={"#drift": DRIFT_ATTRIBUTE},
                expression_values={":enabled": True, ":interval": interval_hours},
                condition=Attr(DRIFT_ATTRIBUTE).exists(),
            )
        except ConditionFailed:
            pass
        else:
            return
    try:
        table.update(
            key,
            update_expression="SET #drift = :drift",
            expression_names={"#drift": DRIFT_ATTRIBUTE},
            expression_values={":drift": {"enabled": enabled, "interval_hours": interval_hours}},
            condition=Attr("workspace_id").exists(),
        )
    except ConditionFailed as error:
        raise WorkspaceNotFoundError(workspace_id) from error


def claim(workspace: Mapping[str, Any], run_id: str, *, now: datetime, settings: Settings) -> bool:
    """Record `run_id` as the workspace's check, unless the row's check or setting moved since it was read.

    Args:
        workspace: The workspace row the decision to check was made from.
        run_id: The run the check is about to create.
        now: The current time, an aware datetime.
        settings: The environment's settings.

    Returns:
        Whether the claim was won. A lost one means another sweep took it, or detection was turned off.
    """
    previous = workspace_drift(workspace)["run_id"]
    stored_run = Attr(f"{DRIFT_ATTRIBUTE}.run_id")
    unmoved = stored_run.not_exists() if previous is None else stored_run.eq(previous)
    try:
        repositories.workspaces(settings).update(
            {"workspace_id": str(workspace["workspace_id"])},
            update_expression="SET #drift.run_id = :run, #drift.started_at = :now",
            expression_names={"#drift": DRIFT_ATTRIBUTE},
            expression_values={":run": run_id, ":now": now.astimezone(UTC).isoformat()},
            condition=Attr(f"{DRIFT_ATTRIBUTE}.enabled").eq(True) & unmoved,  # noqa: FBT003
        )
    except ConditionFailed:
        return False
    return True


def record_result(workspace_id: str, result: DriftResult, *, settings: Settings) -> bool:
    """Store how the workspace's current check ended, once.

    Args:
        workspace_id: The workspace checked.
        result: The result to store.
        settings: The environment's settings.

    Returns:
        Whether this call stored it. False for a check that is no longer the current one, or
        one whose result an earlier delivery of the same record already stored.
    """
    stored_run = Attr(f"{DRIFT_ATTRIBUTE}.result.run_id")
    try:
        repositories.workspaces(settings).update(
            {"workspace_id": workspace_id},
            update_expression="SET #drift.#result = :result",
            expression_names={"#drift": DRIFT_ATTRIBUTE, "#result": "result"},
            expression_values={":result": dict(result)},
            condition=Attr(f"{DRIFT_ATTRIBUTE}.run_id").eq(result["run_id"])
            & (stored_run.not_exists() | stored_run.ne(result["run_id"])),
        )
    except ConditionFailed:
        return False
    return True


__all__ = [
    "ACTOR",
    "ALLOWED_ORGANIZATIONS",
    "CHECK_ABANDONED_AFTER",
    "DEFAULT_INTERVAL_HOURS",
    "DRIFT_ATTRIBUTE",
    "DUE_SLACK",
    "MAX_INTERVAL_HOURS",
    "MIN_INTERVAL_HOURS",
    "BlockedReason",
    "DriftResult",
    "WorkspaceDrift",
    "blocked_reason",
    "claim",
    "configure",
    "is_drift_check",
    "organization_allowed",
    "record_result",
    "workspace_drift",
]
