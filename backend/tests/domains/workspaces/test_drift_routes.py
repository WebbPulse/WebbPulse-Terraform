"""The drift detection setting and the HCP shaped assessment result, and who may use each."""

from __future__ import annotations

from typing import Any

import pytest

from app.common.core.auth import ALL_SCOPES, STEP_UP_MAX_AGE_SECONDS, WORKSPACES_READ
from app.common.db import repositories
from tests.conftest import person_headers, seed_user

ABSENT = "ws-01ARZ3NDEKTSV4RRFFQ69G5FAV"
RUN_ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"


def _path(workspace_id: str) -> str:
    """The setting's route."""
    return f"/api/v1/workspaces/{workspace_id}/drift-detection"


def _assessment(workspace_id: str) -> str:
    """The assessment result's route."""
    return f"/api/v2/workspaces/{workspace_id}/current-assessment-result"


@pytest.fixture
def checked(workspace, settings) -> str:
    """A workspace whose last check found one drifted resource."""
    table = repositories.workspaces(settings)
    row = table.get({"workspace_id": workspace["workspace_id"]})
    assert row is not None
    result: dict[str, Any] = {
        "run_id": f"run-{RUN_ULID}",
        "succeeded": True,
        "drifted": True,
        "resources_drifted": 1,
        "error": None,
        "checked_at": "2026-12-27T10:01:00+00:00",
    }
    drift = {"enabled": True, "interval_hours": 24, "run_id": result["run_id"], "result": result}
    table.put({**row, "drift_detection": {**drift, "started_at": "2026-12-27T10:00:00+00:00"}})
    return workspace["workspace_id"]


def test_detection_is_off_until_turned_on(auth_client, workspace) -> None:
    """A new workspace is not checked, and turning detection on reports what still holds a check back."""
    path = _path(workspace["workspace_id"])

    before = auth_client.get(path)
    changed = auth_client.put(path, json={"enabled": True, "interval_hours": 12})

    assert before.status_code == 200, before.text
    assert before.json() == {
        "enabled": False,
        "interval_hours": 24,
        "run_id": None,
        "started_at": None,
        "result": None,
        "blocked_reason": "disabled",
    }
    assert changed.status_code == 200, changed.text
    assert changed.json()["interval_hours"] == 12
    assert changed.json()["blocked_reason"] == "no_applied_run"
    assert auth_client.get(path).json() == changed.json()


def test_turning_detection_off_clears_the_result(auth_client, checked: str) -> None:
    """A workspace nobody checks any more does not stay marked drifted."""
    assert auth_client.get(_path(checked)).json()["result"]["drifted"] is True

    changed = auth_client.put(_path(checked), json={"enabled": False})

    assert changed.json()["result"] is None
    assert auth_client.get(_assessment(checked)).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"enabled": True, "interval_hours": 0},
        {"enabled": True, "interval_hours": 169},
        {"interval_hours": 24},
        {"enabled": True, "surprise": 1},
    ],
)
def test_a_bad_setting_is_refused(auth_client, workspace, body: dict[str, Any]) -> None:
    """The interval is bounded, `enabled` is required and unknown fields are refused."""
    assert auth_client.put(_path(workspace["workspace_id"]), json=body).status_code == 422


def test_an_absent_workspace_is_not_found(auth_client) -> None:
    """All three routes answer 404 for a workspace that does not exist."""
    assert auth_client.get(_path(ABSENT)).status_code == 404
    assert auth_client.put(_path(ABSENT), json={"enabled": True}).status_code == 404
    assert auth_client.get(_assessment(ABSENT)).status_code == 404


def test_reading_takes_only_the_read_scope_and_changing_takes_more(scoped_client, checked: str) -> None:
    """A read only credential sees the setting and result but cannot change the setting."""
    client = scoped_client(WORKSPACES_READ)

    assert client.get(_path(checked)).status_code == 200
    assert client.get(_assessment(checked)).status_code == 200
    assert client.put(_path(checked), json={"enabled": False}).status_code == 403


def test_a_stale_login_cannot_change_the_setting(client, checked: str) -> None:
    """Turning on runs that assume the workspace's role needs a recent login."""
    seed_user("user-drift")

    refused = client.put(
        _path(checked),
        json={"enabled": False},
        headers=person_headers(user_id="user-drift", scopes=ALL_SCOPES, auth_age=STEP_UP_MAX_AGE_SECONDS + 60),
    )

    assert refused.status_code in {401, 403}, refused.text


def test_the_assessment_result_has_hcp_s_shape(auth_client, checked: str) -> None:
    """The document names HCP's type, id prefix and attributes."""
    response = auth_client.get(_assessment(checked))

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["type"] == "assessment-results"
    assert data["id"] == f"asmtres-{RUN_ULID}"
    assert data["attributes"]["drifted"] is True
    assert data["attributes"]["succeeded"] is True
    assert data["attributes"]["error-msg"] is None
    assert data["attributes"]["resources-drifted"] == 1
    assert data["attributes"]["created-at"].startswith("2026-12-27T10:01:00")
