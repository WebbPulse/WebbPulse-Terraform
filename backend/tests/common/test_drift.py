"""Which workspaces a drift check may run on, and the claim and result writes that keep one check at a time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from app.common.db import repositories
from app.common.workspaces import drift
from app.common.workspaces.reads import WorkspaceNotFoundError

if TYPE_CHECKING:
    from app.common.composition.settings import Settings

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
WORKSPACE_ID = "ws-01ARZ3NDEKTSV4RRFFQ69G5FAV"
ROLE = "arn:aws:iam::123456789012:role/example"


def _result(run_id: str, **overrides: Any) -> dict[str, Any]:
    """A stored clean result for one check."""
    return {
        "run_id": run_id,
        "succeeded": True,
        "drifted": False,
        "resources_drifted": 0,
        "error": None,
        "checked_at": NOW.isoformat(),
        **overrides,
    }


def _workspace(*, role: str | None = ROLE, **stored: Any) -> dict[str, Any]:
    """A workspace row with detection on unless told otherwise."""
    return {
        "workspace_id": WORKSPACE_ID,
        "run_role_arn": role,
        "drift_detection": {"enabled": True, "interval_hours": 24, **stored},
    }


def _started(ago: timedelta, *, ended: bool) -> dict[str, Any]:
    """The stored fields of a check claimed `ago` before `NOW`."""
    fields: dict[str, Any] = {"run_id": "run-1", "started_at": (NOW - ago).isoformat()}
    return {**fields, "result": _result("run-1")} if ended else fields


@pytest.mark.parametrize(
    ("workspace", "organization", "expected"),
    [
        ({"workspace_id": WORKSPACE_ID, "run_role_arn": ROLE}, "WebbPulse", "disabled"),
        (_workspace(enabled=False), "WebbPulse", "disabled"),
        (_workspace(), "Another", "organization_not_allowed"),
        (_workspace(role=None), "WebbPulse", "no_run_role"),
        (_workspace(), "WebbPulse", None),
        (_workspace(**_started(timedelta(hours=1), ended=False)), "WebbPulse", "check_in_progress"),
        (_workspace(**_started(timedelta(hours=7), ended=False)), "WebbPulse", "not_due"),
        (_workspace(**_started(timedelta(hours=25), ended=False)), "WebbPulse", None),
        (_workspace(**_started(timedelta(hours=23), ended=True)), "WebbPulse", "not_due"),
        (_workspace(**_started(timedelta(hours=23, minutes=55), ended=True)), "WebbPulse", None),
        (_workspace(interval_hours=1, **_started(timedelta(hours=1), ended=False)), "WebbPulse", "check_in_progress"),
        (_workspace(interval_hours=1, **_started(timedelta(hours=1), ended=True)), "WebbPulse", None),
    ],
)
def test_blocked_reason(workspace: dict[str, Any], organization: str, expected: str | None) -> None:
    """The row's setting, organization, role and last check each hold a check back in turn."""
    assert drift.blocked_reason(workspace, organization=organization, now=NOW) == expected


@pytest.mark.parametrize(
    ("actor", "expected"),
    [
        (dict(drift.ACTOR), True),
        ({"kind": "user", "id": "drift-detection"}, False),
        ({"kind": "system", "id": "run-trigger"}, False),
        (None, False),
    ],
)
def test_only_the_system_actor_marks_a_check(actor: dict[str, str] | None, *, expected: bool) -> None:
    """A person whose id matches does not turn a run into a drift check."""
    assert drift.is_drift_check({"actor": actor}) is expected


def _row(settings: Settings) -> dict[str, Any]:
    """The stored workspace row."""
    row = repositories.workspaces(settings).get({"workspace_id": WORKSPACE_ID}, consistent=True)
    assert row is not None
    return dict(row)


def test_only_one_sweep_claims_a_check(settings: Settings) -> None:
    """Two sweeps that read the same row cannot both start a check."""
    repositories.workspaces(settings).put(_workspace())
    row = _row(settings)

    assert drift.claim(row, "run-1", now=NOW, settings=settings)
    assert not drift.claim(row, "run-2", now=NOW, settings=settings)
    assert drift.workspace_drift(_row(settings))["run_id"] == "run-1"


def test_a_claim_loses_to_detection_turned_off(settings: Settings) -> None:
    """A workspace turned off after the sweep read it is not checked."""
    repositories.workspaces(settings).put(_workspace())
    row = _row(settings)
    drift.configure(WORKSPACE_ID, enabled=False, interval_hours=24, settings=settings)

    assert not drift.claim(row, "run-1", now=NOW, settings=settings)


def test_a_result_is_stored_once_and_only_for_the_current_check(settings: Settings) -> None:
    """A redelivered record and a replaced check both change nothing."""
    repositories.workspaces(settings).put(_workspace())
    drift.claim(_row(settings), "run-1", now=NOW, settings=settings)
    current = drift.workspace_drift(_workspace(result=_result("run-1")))["result"]
    replaced = drift.workspace_drift(_workspace(result=_result("run-0")))["result"]
    assert current is not None
    assert replaced is not None

    assert not drift.record_result(WORKSPACE_ID, replaced, settings=settings)
    assert drift.record_result(WORKSPACE_ID, current, settings=settings)
    assert not drift.record_result(WORKSPACE_ID, current, settings=settings)
    assert drift.workspace_drift(_row(settings))["result"] == current


def test_changing_the_interval_keeps_the_result_and_turning_off_clears_it(settings: Settings) -> None:
    """Only turning detection off forgets what the last check found."""
    repositories.workspaces(settings).put(_workspace(run_id="run-1", result=_result("run-1", drifted=True)))

    drift.configure(WORKSPACE_ID, enabled=True, interval_hours=6, settings=settings)
    kept = drift.workspace_drift(_row(settings))
    drift.configure(WORKSPACE_ID, enabled=False, interval_hours=6, settings=settings)
    cleared = drift.workspace_drift(_row(settings))

    assert kept["interval_hours"] == 6
    assert kept["result"] is not None
    assert cleared["result"] is None
    assert cleared["run_id"] is None


@pytest.mark.parametrize("enabled", [True, False])
def test_an_absent_workspace_is_never_created(settings: Settings, *, enabled: bool) -> None:
    """Configuring a workspace that does not exist raises and writes nothing."""
    with pytest.raises(WorkspaceNotFoundError):
        drift.configure(WORKSPACE_ID, enabled=enabled, interval_hours=24, settings=settings)
    assert repositories.workspaces(settings).get({"workspace_id": WORKSPACE_ID}) is None
