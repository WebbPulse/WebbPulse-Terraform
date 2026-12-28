"""`allow_destroy_plan`: a workspace that refuses whole-workspace destroy runs, as on HCP Terraform."""

import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from webbpulse.audit import AuditQuery

from app.common import audit
from app.common.core.auth import ADMIN, ALL_SCOPES
from app.common.db import repositories
from app.domains.runs import service as runs_service
from tests.conftest import WORKSPACE_PAYLOAD, person_headers, seed_user

V1 = "/api/v1"
V2 = "/api/v2"
PERSON = "user-destroy-plans"
BOTH_APIS = pytest.mark.parametrize("api", [V1, V2])
PLAN_ONLY = pytest.mark.parametrize("plan_only", [False, True])


def _allow(client: TestClient, workspace: dict[str, Any], *, value: bool) -> None:
    """Turn destroy plans on or off as an admin."""
    response = client.patch(f"{V1}/workspaces/{workspace['workspace_id']}", json={"allow_destroy_plan": value})
    assert response.status_code == 200, response.text


def _create(  # noqa: PLR0913
    client: TestClient,
    api: str,
    workspace: dict[str, Any],
    config_version: dict[str, Any],
    *,
    is_destroy: bool = True,
    plan_only: bool = False,
) -> Response:
    """Ask one API for a run."""
    workspace_id = workspace["workspace_id"]
    config_version_id = config_version["config_version_id"]
    if api == V1:
        return client.post(
            f"{V1}/runs",
            json={
                "workspace_id": workspace_id,
                "config_version_id": config_version_id,
                "is_destroy": is_destroy,
                "plan_only": plan_only,
            },
        )
    body = {
        "data": {
            "type": "runs",
            "attributes": {"is-destroy": is_destroy, "plan-only": plan_only},
            "relationships": {
                "workspace": {"data": {"type": "workspaces", "id": workspace_id}},
                "configuration-version": {"data": {"type": "configuration-versions", "id": config_version_id}},
            },
        }
    }
    return client.post(f"{V2}/runs", content=json.dumps(body), headers={"Content-Type": "application/vnd.api+json"})


def _on_v2(client: TestClient, workspace_id: str) -> object:
    """The setting as `/api/v2` renders it."""
    response = client.get(f"{V2}/workspaces/{workspace_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]["attributes"]["allow-destroy-plan"]


def _person(app: FastAPI, *, admin: bool, auth_age: int = 0) -> TestClient:
    """A signed in person, with admin only when asked."""
    seed_user(PERSON, is_admin=admin)
    scopes = ALL_SCOPES if admin else tuple(scope for scope in ALL_SCOPES if scope != ADMIN)
    roles = ("admin",) if admin else ()
    return TestClient(app, headers=person_headers(user_id=PERSON, scopes=scopes, roles=roles, auth_age=auth_age))


def _forget_setting(workspace: dict[str, Any]) -> None:
    """Rewrite the row as one stored before the setting existed."""
    table = repositories.workspaces()
    row = table.get({"workspace_id": workspace["workspace_id"]}, consistent=True)
    assert row is not None
    table.put({key: value for key, value in row.items() if key != "allow_destroy_plan"})


@PLAN_ONLY
@pytest.mark.usefixtures("state_machine")
def test_the_tfe_api_refuses_a_destroy_run_in_hcps_error_shape(
    plan_only: bool,  # noqa: FBT001
    auth_client: TestClient,
    workspace: dict[str, Any],
    uploaded_config_version: dict[str, Any],
) -> None:
    """The refusal is a JSON:API 422 go-tfe can show, and no run is stored."""
    _allow(auth_client, workspace, value=False)

    response = _create(auth_client, V2, workspace, uploaded_config_version, plan_only=plan_only)

    assert response.status_code == 422, response.text
    (error,) = response.json()["errors"]
    assert error["status"] == "422"
    assert error["code"] == runs_service.DESTROY_PLAN_NOT_ALLOWED_CODE
    assert "does not allow destroy plans" in error["detail"]
    assert runs_service.list_runs(workspace["workspace_id"]) == []


@PLAN_ONLY
@pytest.mark.usefixtures("state_machine")
def test_the_native_api_refuses_a_destroy_run(
    plan_only: bool,  # noqa: FBT001
    auth_client: TestClient,
    workspace: dict[str, Any],
    uploaded_config_version: dict[str, Any],
) -> None:
    """The native create refuses with the same code, and no run is stored."""
    _allow(auth_client, workspace, value=False)

    response = _create(auth_client, V1, workspace, uploaded_config_version, plan_only=plan_only)

    assert response.status_code == 422, response.text
    assert response.json()["error_code"] == runs_service.DESTROY_PLAN_NOT_ALLOWED_CODE
    assert runs_service.list_runs(workspace["workspace_id"]) == []


@BOTH_APIS
@pytest.mark.usefixtures("state_machine")
def test_other_runs_are_still_accepted(
    api: str, auth_client: TestClient, workspace: dict[str, Any], uploaded_config_version: dict[str, Any]
) -> None:
    """Only a whole-workspace destroy is refused."""
    _allow(auth_client, workspace, value=False)

    response = _create(auth_client, api, workspace, uploaded_config_version, is_destroy=False)

    assert response.status_code == 201, response.text


@BOTH_APIS
@pytest.mark.usefixtures("state_machine")
def test_a_destroy_run_is_accepted_once_turned_back_on(
    api: str, auth_client: TestClient, workspace: dict[str, Any], uploaded_config_version: dict[str, Any]
) -> None:
    """Turning the setting on again is how a deliberate destroy goes ahead."""
    _allow(auth_client, workspace, value=False)
    _allow(auth_client, workspace, value=True)

    response = _create(auth_client, api, workspace, uploaded_config_version)

    assert response.status_code == 201, response.text


@BOTH_APIS
@pytest.mark.usefixtures("state_machine")
def test_a_workspace_stored_before_the_setting_accepts_destroy_runs(
    api: str, auth_client: TestClient, workspace: dict[str, Any], uploaded_config_version: dict[str, Any]
) -> None:
    """Existing workspaces keep behaving as they did, and both APIs read the setting as on."""
    _forget_setting(workspace)

    response = _create(auth_client, api, workspace, uploaded_config_version)

    assert response.status_code == 201, response.text
    workspace_id = workspace["workspace_id"]
    assert auth_client.get(f"{V1}/workspaces/{workspace_id}").json()["allow_destroy_plan"] is True
    assert _on_v2(auth_client, workspace_id) is True


def test_the_setting_round_trips(auth_client: TestClient, workspace: dict[str, Any]) -> None:
    """It is on until turned off, and both APIs read back what an edit stored."""
    workspace_id = workspace["workspace_id"]
    assert workspace["allow_destroy_plan"] is True

    for value in (False, True):
        _allow(auth_client, workspace, value=value)
        assert auth_client.get(f"{V1}/workspaces/{workspace_id}").json()["allow_destroy_plan"] is value
        assert _on_v2(auth_client, workspace_id) is value


def test_a_workspace_can_be_created_with_destroy_plans_off(auth_client: TestClient) -> None:
    """The create stores the setting like the edit does."""
    response = auth_client.post(
        f"{V1}/workspaces", json=WORKSPACE_PAYLOAD | {"name": "guarded", "allow_destroy_plan": False}
    )

    assert response.status_code == 201, response.text
    assert response.json()["allow_destroy_plan"] is False
    assert _on_v2(auth_client, response.json()["workspace_id"]) is False


def test_the_setting_cannot_be_null(auth_client: TestClient, workspace: dict[str, Any]) -> None:
    """The setting is always on or off, never cleared."""
    response = auth_client.patch(f"{V1}/workspaces/{workspace['workspace_id']}", json={"allow_destroy_plan": None})

    assert response.status_code == 422, response.text


def test_a_non_admin_cannot_change_the_setting(
    app: FastAPI, auth_client: TestClient, workspace: dict[str, Any]
) -> None:
    """Workspace write is not enough to change it, and resending the stored value is no change."""
    path = f"{V1}/workspaces/{workspace['workspace_id']}"
    _allow(auth_client, workspace, value=False)

    with _person(app, admin=False) as client:
        lifted = client.patch(path, json={"allow_destroy_plan": True})
        resent = client.patch(path, json={"allow_destroy_plan": False})

    assert lifted.status_code == 403, lifted.text
    assert resent.status_code == 200, resent.text


def test_only_turning_destroy_plans_on_takes_the_step_up(app: FastAPI, workspace: dict[str, Any]) -> None:
    """Allowing them lets a run destroy the workspace, so a stale admin session may only refuse them."""
    path = f"{V1}/workspaces/{workspace['workspace_id']}"

    with _person(app, admin=True, auth_age=24 * 3600) as client:
        turned_off = client.patch(path, json={"allow_destroy_plan": False})
        turned_on = client.patch(path, json={"allow_destroy_plan": True})

    assert turned_off.status_code == 200, turned_off.text
    assert turned_on.status_code == 401, turned_on.text


@pytest.mark.parametrize("stored_before", [False, True])
def test_a_change_is_audited(
    stored_before: bool,  # noqa: FBT001
    auth_client: TestClient,
    workspace: dict[str, Any],
) -> None:
    """Turning it off is recorded, on a row stored before the setting existed too."""
    if stored_before:
        _forget_setting(workspace)

    _allow(auth_client, workspace, value=False)

    page = audit.store().list_events(audit.AUDIT_TENANT, AuditQuery(action=audit.DESTROY_PLANS_CHANGED))
    assert [(event.before, event.after) for event in page.events] == [
        ({"allow_destroy_plan": True}, {"allow_destroy_plan": False})
    ]
