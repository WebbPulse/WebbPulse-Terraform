"""The drift sweep: what it starts, what it skips and how it bounds and isolates its work."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import boto3
import pytest

from app.common.db import repositories
from app.common.workspaces import drift
from app.common.workspaces.reads import config_key
from app.domains.runs import drift_sweep
from app.domains.runs import service as runs_service
from tests.conftest import ARTIFACTS_BUCKET, REGION, WORKSPACE_PAYLOAD

if TYPE_CHECKING:
    from app.common.composition.settings import Settings

NOW = datetime.now(UTC)


@pytest.fixture
def applied_workspace(workspace, created_run, settings) -> str:
    """A workspace with detection on, whose one run applied and whose configuration is stored."""
    workspace_id = workspace["workspace_id"]
    runs_service.finish_run(created_run["run_id"], "applied")
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=config_key(workspace_id, created_run["config_version_id"]), Body=b"config"
    )
    drift.configure(workspace_id, enabled=True, interval_hours=24, settings=settings)
    return workspace_id


def _drift(workspace_id: str, settings: Settings) -> drift.WorkspaceDrift:
    """The workspace's stored drift detection."""
    row = repositories.workspaces(settings).get({"workspace_id": workspace_id}, consistent=True)
    assert row is not None
    return drift.workspace_drift(row)


def _counts(**counts: int) -> dict[str, int]:
    """A sweep result with every count zero unless given."""
    return {"due": 0, "started": 0, "skipped": 0, "failed": 0, "deferred": 0, **counts}


def test_a_due_workspace_gets_a_refresh_only_plan_of_its_applied_configuration(
    applied_workspace: str, created_run: dict[str, Any], settings: Settings
) -> None:
    """The check plans what was last applied, can never apply, and is not started twice."""
    assert drift_sweep.sweep(settings=settings, now=NOW) == _counts(due=1, started=1)

    run_id = _drift(applied_workspace, settings)["run_id"]
    assert run_id is not None
    run = runs_service.get_run(run_id, settings=settings)
    assert run["plan_only"] is True
    assert run["refresh_only"] is True
    assert run["config_version_id"] == created_run["config_version_id"]
    assert drift.is_drift_check(run)
    assert drift_sweep.sweep(settings=settings, now=NOW + timedelta(hours=1)) == _counts()


def test_a_workspace_with_detection_off_is_never_checked(applied_workspace: str, settings: Settings) -> None:
    """Detection is opt in, so a workspace that turned it off starts nothing."""
    drift.configure(applied_workspace, enabled=False, interval_hours=24, settings=settings)

    assert drift_sweep.sweep(settings=settings, now=NOW) == _counts()


def test_a_workspace_that_never_applied_is_skipped(workspace, settings) -> None:
    """With no applied run there is nothing to have drifted from, and nothing is claimed."""
    drift.configure(workspace["workspace_id"], enabled=True, interval_hours=24, settings=settings)

    assert drift_sweep.sweep(settings=settings, now=NOW) == _counts(due=1, skipped=1)
    assert _drift(workspace["workspace_id"], settings)["run_id"] is None


def test_a_destroyed_workspace_is_skipped(applied_workspace: str, created_run: dict[str, Any], settings) -> None:
    """A newest apply that destroyed everything leaves nothing to check."""
    runs = repositories.runs(settings)
    row = runs.get({"run_id": created_run["run_id"]})
    assert row is not None
    runs.put({**row, "is_destroy": True})

    assert drift_sweep.sweep(settings=settings, now=NOW) == _counts(due=1, skipped=1)
    assert _drift(applied_workspace, settings)["run_id"] is None


def test_an_expired_configuration_is_skipped(
    applied_workspace: str, created_run: dict[str, Any], settings: Settings
) -> None:
    """A configuration the bucket already expired cannot be planned again."""
    boto3.client("s3", region_name=REGION).delete_object(
        Bucket=ARTIFACTS_BUCKET, Key=config_key(applied_workspace, created_run["config_version_id"])
    )

    assert drift_sweep.sweep(settings=settings, now=NOW) == _counts(due=1, skipped=1)


def test_one_failure_leaves_the_rest_and_the_bound_defers_the_remainder(
    applied_workspace: str,
    auth_client,
    created_run: dict[str, Any],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workspace that cannot start a check does not stop the next, and the bound leaves the third waiting."""
    row = repositories.workspaces(settings).get({"workspace_id": applied_workspace})
    applied = repositories.runs(settings).get({"run_id": created_run["run_id"]})
    assert row is not None
    ids = [applied_workspace]
    for name in ("second", "third"):
        created = auth_client.post("/api/v1/workspaces", json=WORKSPACE_PAYLOAD | {"name": name}).json()
        drift.configure(created["workspace_id"], enabled=True, interval_hours=24, settings=settings)
        ids.append(created["workspace_id"])
    started: list[str] = []

    def create(payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        """Fail the first run and record the others."""
        started.append(payload["workspace_id"])
        if len(started) == 1:
            msg = "throttled"
            raise RuntimeError(msg)
        return {}

    monkeypatch.setattr(drift_sweep, "MAX_CHECKS_PER_SWEEP", 2)
    monkeypatch.setattr(drift_sweep, "baseline", lambda *_args, **_kwargs: (applied, None))
    monkeypatch.setattr(drift_sweep.service, "create_run", create)

    assert drift_sweep.sweep(settings=settings, now=NOW) == _counts(due=3, started=1, failed=1, deferred=1)
    assert len(set(started)) == 2
    assert set(started) < set(ids)
