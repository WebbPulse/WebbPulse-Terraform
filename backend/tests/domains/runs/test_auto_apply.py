"""Auto-apply: a workspace whose successful plans apply without a person.

The confirmation is made when the state machine's task token lands, so every case
drives the confirmations consumer with a run that planned with changes.
"""

import json
import logging
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from webbpulse.audit import AuditQuery

from app.common import audit
from app.common.core.auth import ADMIN, ALL_SCOPES, RUNS_APPLY, RUNS_READ, RUNS_WRITE, WORKSPACES_WRITE
from app.common.db import repositories
from app.domains.runs import reporting
from app.domains.runs import service as runs_service
from app.domains.runs.consumers import confirmations
from tests.conftest import WORKSPACE_PAYLOAD, person_headers, seed_user

TASK_TOKEN = "auto-apply-task-token"  # noqa: S105
PERSON = "user-auto-apply"


class RecordingStepFunctions:
    """Records confirmations, or refuses them when told to, and passes every other call through."""

    def __init__(self, factory: Any) -> None:
        self.factory = factory
        self.client: Any = None
        self.successes: list[dict[str, Any]] = []
        self.refuse = False

    def bind(self, settings: Any) -> "RecordingStepFunctions":
        """Stand in for the client factory, keeping the real client for everything else."""
        self.client = self.factory(settings)
        return self

    def __getattr__(self, name: str) -> Any:
        """Every call but the confirmation goes to the moto backed client."""
        return getattr(self.client, name)

    def send_task_success(self, **kwargs: Any) -> None:
        """Record a success, or raise as Step Functions would on a dead token."""
        if self.refuse:
            msg = "Step Functions refused the token."
            raise RuntimeError(msg)
        self.successes.append(kwargs)


@pytest.fixture
def stepfunctions(monkeypatch):
    """The confirmation's `SendTaskSuccess`, recorded instead of sent."""
    recorder = RecordingStepFunctions(runs_service._stepfunctions)
    monkeypatch.setattr(runs_service, "_stepfunctions", recorder.bind)
    return recorder


def _record(run_id: str) -> dict[str, Any]:
    """The queue record the state machine sends once the plan reported."""
    body = {"kind": confirmations.CONFIRMATION_KIND, "run_id": run_id, "task_token": TASK_TOKEN}
    return {"messageId": f"msg-{run_id}", "body": json.dumps(body)}


def _set_auto_apply(auth_client: TestClient, workspace: dict[str, Any], *, value: bool) -> None:
    """Turn the workspace's auto-apply on or off as an admin."""
    response = auth_client.patch(f"/api/v1/workspaces/{workspace['workspace_id']}", json={"auto_apply": value})
    assert response.status_code == 200, response.text


def _create(auth_client: TestClient, workspace: dict[str, Any], config_version: dict[str, Any], **extra: Any):
    """Create a run on the workspace and return it."""
    response = auth_client.post(
        "/api/v1/runs",
        json={
            "workspace_id": workspace["workspace_id"],
            "config_version_id": config_version["config_version_id"],
        }
        | extra,
    )
    assert response.status_code == 201, response.text
    return response.json()


def _plan(run_id: str, *, exit_code: int = 0, add: int = 1, destroy: int = 0) -> dict[str, Any]:
    """Report the plan phase as the runner would."""
    return runs_service.record_phase_result(
        run_id,
        {
            "phase": "plan",
            "exit_code": exit_code,
            "changes": {"add": add, "change": 0, "destroy": destroy},
            "error": "",
        },
    )


@pytest.fixture
def auto_workspace(auth_client, workspace, uploaded_config_version, state_machine):  # noqa: ARG001
    """A workspace with auto-apply on and an uploaded config version."""
    _set_auto_apply(auth_client, workspace, value=True)
    return workspace


def test_a_workspace_does_not_auto_apply_by_default(workspace):
    """Like HCP Terraform, every plan waits for a confirmation until it is turned on."""
    assert workspace["auto_apply"] is False


def test_a_planned_run_is_confirmed_by_the_system(
    auth_client, auto_workspace, uploaded_config_version, stepfunctions, caplog
):
    """The token lands, the run applies and the decision names auto-apply, not a person."""
    run = _create(auth_client, auto_workspace, uploaded_config_version)
    assert run["auto_apply"] is True
    _plan(run["run_id"])

    with caplog.at_level(logging.INFO):
        confirmations.handle_record(_record(run["run_id"]))

    stored = runs_service.get_run(run["run_id"])
    assert stored["status"] == "applying"
    assert stored["decision"]["action"] == "confirmed"
    assert stored["decision"]["actor"] == {"kind": "system", "id": "auto-apply", "display_name": "Auto-apply"}
    assert [call["taskToken"] for call in stepfunctions.successes] == [TASK_TOKEN]
    assert any(getattr(record, "event", "") == runs_service.AUTO_APPLY_EVENT for record in caplog.records)

    rendered = auth_client.get(f"/api/v1/runs/{run['run_id']}").json()
    assert rendered["decision"]["actor"]["kind"] == "system"
    assert rendered["auto_apply"] is True


@pytest.mark.usefixtures("state_machine")
def test_a_workspace_without_auto_apply_waits(auth_client, workspace, uploaded_config_version, stepfunctions):
    """The token lands and the run stays for a person."""
    run = _create(auth_client, workspace, uploaded_config_version)
    assert run["auto_apply"] is False
    _plan(run["run_id"])

    confirmations.handle_record(_record(run["run_id"]))

    assert runs_service.get_run(run["run_id"])["status"] == "awaiting_confirmation"
    assert stepfunctions.successes == []


def test_a_plan_only_run_never_auto_applies(auth_client, auto_workspace, uploaded_config_version, stepfunctions):
    """A speculative plan finishes at its plan, whatever the workspace says."""
    run = _create(auth_client, auto_workspace, uploaded_config_version, plan_only=True)
    assert run["auto_apply"] is False

    assert _plan(run["run_id"])["status"] == "planned_and_finished"
    assert stepfunctions.successes == []


@pytest.mark.usefixtures("state_machine")
def test_a_pull_request_run_is_never_marked_to_auto_apply(auto_workspace, uploaded_config_version):
    """A `vcs_pr` run is not created to auto-apply, even one that somehow is not plan only."""
    run = runs_service.create_run(
        {
            "workspace_id": auto_workspace["workspace_id"],
            "config_version_id": uploaded_config_version["config_version_id"],
        },
        actor=None,
        source="vcs_pr",
    )

    assert run.get("auto_apply") is False
    assert runs_service.auto_apply_eligible(run | {"status": "awaiting_confirmation", "auto_apply": True}) is False


@pytest.mark.usefixtures("state_machine", "stepfunctions")
def test_a_push_run_auto_applies(auto_workspace, uploaded_config_version):
    """A push to the tracked branch is a normal run and applies."""
    run = runs_service.create_run(
        {
            "workspace_id": auto_workspace["workspace_id"],
            "config_version_id": uploaded_config_version["config_version_id"],
        },
        actor=None,
        source="vcs_push",
        may_apply=True,
    )
    _plan(run["run_id"])

    confirmations.handle_record(_record(run["run_id"]))

    assert runs_service.get_run(run["run_id"])["status"] == "applying"


def _hold_destroys(auth_client: TestClient, workspace: dict[str, Any], *, value: bool) -> None:
    """Turn the workspace's guard against auto-applied destroys on or off as an admin."""
    response = auth_client.patch(
        f"/api/v1/workspaces/{workspace['workspace_id']}", json={"auto_apply_hold_destroys": value}
    )
    assert response.status_code == 200, response.text


def _planned_run(
    workspace: dict[str, Any], config_version: dict[str, Any], *, source: str, is_destroy: bool, destroy: int
) -> str:
    """Create a run from `source`, report a plan with that many destroys, land its token and return its id."""
    run_id = runs_service.create_run(
        {
            "workspace_id": workspace["workspace_id"],
            "config_version_id": config_version["config_version_id"],
            "is_destroy": is_destroy,
        },
        actor=None,
        source=source,
        may_apply=True,
    )["run_id"]
    _plan(run_id, destroy=destroy)
    confirmations.handle_record(_record(run_id))
    return str(run_id)


BOTH_SOURCES = pytest.mark.parametrize("source", ["api", "vcs_push"])
DESTROYS = pytest.mark.parametrize(("is_destroy", "destroy"), [(False, 1), (True, 1), (True, 0)])


@BOTH_SOURCES
@DESTROYS
@pytest.mark.usefixtures("state_machine")
def test_a_run_that_destroys_auto_applies_by_default(  # noqa: PLR0913, PLR0917
    source: str,
    is_destroy: bool,  # noqa: FBT001
    destroy: int,
    auto_workspace: dict[str, Any],
    uploaded_config_version: dict[str, Any],
    stepfunctions: RecordingStepFunctions,
) -> None:
    """Without the guard, auto-apply confirms destroys like any other change."""
    assert auto_workspace["auto_apply_hold_destroys"] is False

    run_id = _planned_run(
        auto_workspace, uploaded_config_version, source=source, is_destroy=is_destroy, destroy=destroy
    )

    assert runs_service.get_run(run_id)["status"] == "applying"
    assert [call["taskToken"] for call in stepfunctions.successes] == [TASK_TOKEN]


@BOTH_SOURCES
@DESTROYS
@pytest.mark.usefixtures("state_machine")
def test_the_guard_holds_a_run_that_destroys(  # noqa: PLR0913, PLR0917
    source: str,
    is_destroy: bool,  # noqa: FBT001
    destroy: int,
    auth_client: TestClient,
    auto_workspace: dict[str, Any],
    uploaded_config_version: dict[str, Any],
    stepfunctions: RecordingStepFunctions,
) -> None:
    """A destroy run, or a plan that counts a destroy, is held and a person can still confirm it."""
    _hold_destroys(auth_client, auto_workspace, value=True)

    run_id = _planned_run(
        auto_workspace, uploaded_config_version, source=source, is_destroy=is_destroy, destroy=destroy
    )

    stored = runs_service.get_run(run_id)
    assert stored["status"] == "awaiting_confirmation"
    assert stored["auto_apply"] is False
    assert stepfunctions.successes == []

    response = auth_client.post(f"/api/v1/runs/{run_id}/confirm")
    assert response.status_code == 200, response.text
    assert runs_service.get_run(run_id)["status"] == "applying"


@BOTH_SOURCES
@pytest.mark.usefixtures("state_machine", "stepfunctions")
def test_the_guard_lets_a_plan_without_destroys_apply(
    source: str,
    auth_client: TestClient,
    auto_workspace: dict[str, Any],
    uploaded_config_version: dict[str, Any],
) -> None:
    """Only destroys are held, so other changes keep auto-applying."""
    _hold_destroys(auth_client, auto_workspace, value=True)

    run_id = _planned_run(auto_workspace, uploaded_config_version, source=source, is_destroy=False, destroy=0)

    assert runs_service.get_run(run_id)["status"] == "applying"


@pytest.mark.parametrize("is_destroy", [False, True])
def test_a_run_that_asked_to_auto_apply_passes_the_guard(
    is_destroy: bool,  # noqa: FBT001
    auth_client: TestClient,
    auto_workspace: dict[str, Any],
    uploaded_config_version: dict[str, Any],
    stepfunctions: RecordingStepFunctions,
) -> None:
    """`-auto-approve` is the creator's own choice for this run, so its destroys apply."""
    _hold_destroys(auth_client, auto_workspace, value=True)
    response = _create_through(
        auth_client, V2, auto_workspace, uploaded_config_version, **{"auto-apply": True, "is-destroy": is_destroy}
    )
    run_id = _created_id(response, V2)
    _plan(run_id, destroy=1)

    confirmations.handle_record(_record(run_id))

    assert runs_service.get_run(run_id)["status"] == "applying"
    assert [call["taskToken"] for call in stepfunctions.successes] == [TASK_TOKEN]


def _guard_on_v2(client: TestClient, workspace_id: str) -> object:
    """The guard as `/api/v2` renders it for this workspace."""
    response = client.get(f"/api/v2/workspaces/{workspace_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]["attributes"]["auto-apply-hold-destroys"]


def test_the_guard_round_trips(auth_client: TestClient, workspace: dict[str, Any]) -> None:
    """The guard is off until set, and both APIs read back what an edit stored."""
    workspace_id = workspace["workspace_id"]
    assert workspace["auto_apply_hold_destroys"] is False
    assert _guard_on_v2(auth_client, workspace_id) is False

    for value in (True, False):
        _hold_destroys(auth_client, workspace, value=value)
        read = auth_client.get(f"/api/v1/workspaces/{workspace_id}").json()
        assert read["auto_apply_hold_destroys"] is value
        assert read["auto_apply"] is False
        assert _guard_on_v2(auth_client, workspace_id) is value


def test_a_workspace_can_be_created_with_the_guard_on(auth_client: TestClient) -> None:
    """The create stores the guard like the edit does."""
    response = auth_client.post(
        "/api/v1/workspaces", json=WORKSPACE_PAYLOAD | {"name": "guarded", "auto_apply_hold_destroys": True}
    )

    assert response.status_code == 201, response.text
    assert response.json()["auto_apply_hold_destroys"] is True
    assert _guard_on_v2(auth_client, response.json()["workspace_id"]) is True


def test_the_guard_cannot_be_null(auth_client: TestClient, workspace: dict[str, Any]) -> None:
    """The guard is always on or off, never cleared."""
    response = auth_client.patch(
        f"/api/v1/workspaces/{workspace['workspace_id']}", json={"auto_apply_hold_destroys": None}
    )

    assert response.status_code == 422, response.text


def test_a_non_admin_cannot_change_the_guard(app: FastAPI, auth_client: TestClient, workspace: dict[str, Any]) -> None:
    """Workspace write is not enough to lift or set what auto-apply may destroy."""
    path = f"/api/v1/workspaces/{workspace['workspace_id']}"
    _hold_destroys(auth_client, workspace, value=True)

    with _person(app, admin=False) as client:
        lifted = client.patch(path, json={"auto_apply_hold_destroys": False})
        resent = client.patch(path, json={"auto_apply_hold_destroys": True})

    assert lifted.status_code == 403, lifted.text
    assert resent.status_code == 200, resent.text


def test_only_turning_the_guard_off_takes_the_step_up(app: FastAPI, workspace: dict[str, Any]) -> None:
    """Lifting the guard lets the system confirm destroys, so a stale admin session may only set it."""
    path = f"/api/v1/workspaces/{workspace['workspace_id']}"

    with _person(app, admin=True, auth_age=24 * 3600) as client:
        turned_on = client.patch(path, json={"auto_apply_hold_destroys": True})
        turned_off = client.patch(path, json={"auto_apply_hold_destroys": False})

    assert turned_on.status_code == 200, turned_on.text
    assert turned_off.status_code == 401, turned_off.text


def test_a_guard_change_is_audited(auth_client: TestClient, workspace: dict[str, Any]) -> None:
    """The change is recorded as an auto-apply change, naming only the guard."""
    _hold_destroys(auth_client, workspace, value=True)

    page = audit.store().list_events(audit.AUDIT_TENANT, AuditQuery(action=audit.AUTO_APPLY_CHANGED))
    assert [event.after for event in page.events] == [{"auto_apply_hold_destroys": True}]


def test_an_errored_plan_never_applies(auth_client, auto_workspace, uploaded_config_version, stepfunctions):
    """A failed plan ends the run, and a late token cannot revive it."""
    run = _create(auth_client, auto_workspace, uploaded_config_version)

    assert _plan(run["run_id"], exit_code=1)["status"] == "errored"
    with pytest.raises(runs_service.RunNotFoundError):
        confirmations.handle_record(_record(run["run_id"]))
    assert stepfunctions.successes == []


def test_a_plan_without_changes_finishes(auth_client, auto_workspace, uploaded_config_version, stepfunctions):
    """Nothing to apply means nothing is confirmed."""
    run = _create(auth_client, auto_workspace, uploaded_config_version)

    assert _plan(run["run_id"], add=0)["status"] == "planned_and_finished"
    assert stepfunctions.successes == []


def test_an_import_only_plan_auto_applies(auth_client, auto_workspace, uploaded_config_version, stepfunctions):
    """A plan whose only changes are imports has an apply to do, so auto-apply confirms it."""
    run = _create(auth_client, auto_workspace, uploaded_config_version)
    planned = runs_service.record_phase_result(
        run["run_id"],
        {
            "phase": "plan",
            "exit_code": 0,
            "changes": {"add": 0, "change": 0, "destroy": 0},
            "has_changes": True,
            "error": "",
        },
    )
    assert planned["status"] == "awaiting_confirmation"

    confirmations.handle_record(_record(run["run_id"]))

    assert runs_service.get_run(run["run_id"])["status"] == "applying"
    assert [call["taskToken"] for call in stepfunctions.successes] == [TASK_TOKEN]


def test_turning_it_off_mid_run_stops_the_apply(auth_client, auto_workspace, uploaded_config_version, stepfunctions):
    """The workspace is read again when the token lands, so turning it off holds the run."""
    run = _create(auth_client, auto_workspace, uploaded_config_version)
    _plan(run["run_id"])
    _set_auto_apply(auth_client, auto_workspace, value=False)

    confirmations.handle_record(_record(run["run_id"]))

    stored = runs_service.get_run(run["run_id"])
    assert stored["status"] == "awaiting_confirmation"
    assert stored["auto_apply"] is False
    assert stepfunctions.successes == []


def test_a_refused_confirmation_leaves_the_run_for_a_person(
    auth_client, auto_workspace, uploaded_config_version, stepfunctions
):
    """The token goes back on the run and a person can still confirm it."""
    run = _create(auth_client, auto_workspace, uploaded_config_version)
    _plan(run["run_id"])
    stepfunctions.refuse = True

    confirmations.handle_record(_record(run["run_id"]))

    stored = runs_service.get_run(run["run_id"])
    assert stored["status"] == "awaiting_confirmation"
    assert stored["confirm_task_token"] == TASK_TOKEN
    assert stored["auto_apply"] is False
    assert not stored.get("decision")

    stepfunctions.refuse = False
    response = auth_client.post(f"/api/v1/runs/{run['run_id']}/confirm")
    assert response.status_code == 200, response.text


def test_a_held_auto_apply_run_reports_in_progress():
    """A run about to auto-apply is not shown on GitHub as needing a person."""
    state = reporting.check_state({"status": "awaiting_confirmation", "auto_apply": True})
    assert (state.status, state.conclusion) == ("in_progress", None)
    assert reporting.check_state({"status": "awaiting_confirmation"}).conclusion == "action_required"


def _person(app, *, admin: bool, auth_age: int = 0) -> TestClient:
    """A signed in person, with admin only when asked."""
    seed_user(PERSON, is_admin=admin)
    scopes = ALL_SCOPES if admin else tuple(scope for scope in ALL_SCOPES if scope != ADMIN)
    roles = ("admin",) if admin else ()
    return TestClient(app, headers=person_headers(user_id=PERSON, scopes=scopes, roles=roles, auth_age=auth_age))


def test_a_non_admin_cannot_turn_it_on(app, workspace):
    """Workspace write is not enough, since auto-apply turns run creation into applying."""
    with _person(app, admin=False) as client:
        response = client.patch(f"/api/v1/workspaces/{workspace['workspace_id']}", json={"auto_apply": True})

    assert response.status_code == 403, response.text


def test_a_non_admin_key_cannot_turn_it_on(scoped_client, workspace):
    """An agent key without admin is refused the same way."""
    with scoped_client("workspaces:read", "workspaces:write") as client:
        response = client.patch(f"/api/v1/workspaces/{workspace['workspace_id']}", json={"auto_apply": True})

    assert response.status_code == 403, response.text


def test_a_non_admin_may_resend_the_stored_value(app, workspace):
    """A full form save that leaves auto-apply alone is no change."""
    with _person(app, admin=False) as client:
        response = client.patch(
            f"/api/v1/workspaces/{workspace['workspace_id']}", json={"auto_apply": False, "description": "edited"}
        )

    assert response.status_code == 200, response.text


def test_a_non_admin_cannot_create_a_workspace_with_it_on(scoped_client):
    """The create is held to the same rule as the edit."""

    with scoped_client("workspaces:read", "workspaces:write") as client:
        response = client.post("/api/v1/workspaces", json=WORKSPACE_PAYLOAD | {"auto_apply": True})

    assert response.status_code == 403, response.text


def test_turning_it_on_takes_the_step_up(app, workspace):
    """It stands in for the step-up gated confirmation, so a stale admin session is refused."""
    with _person(app, admin=True, auth_age=24 * 3600) as client:
        response = client.patch(f"/api/v1/workspaces/{workspace['workspace_id']}", json={"auto_apply": True})

    assert response.status_code == 401, response.text


def test_an_admin_change_is_audited(app, workspace):
    """The change names who made it and both values."""

    with _person(app, admin=True) as client:
        response = client.patch(f"/api/v1/workspaces/{workspace['workspace_id']}", json={"auto_apply": True})

    assert response.status_code == 200, response.text
    assert response.json()["auto_apply"] is True
    page = audit.store().list_events(audit.AUDIT_TENANT, AuditQuery(action=audit.AUTO_APPLY_CHANGED))
    assert len(page.events) == 1
    event = page.events[0]
    assert event.actor.id == PERSON
    assert event.target.id == workspace["workspace_id"]
    assert not (event.before or {}).get("auto_apply")
    assert event.after == {"auto_apply": True}


def test_null_is_not_a_value(auth_client, workspace):
    """Auto-apply is always on or off, never cleared."""
    response = auth_client.patch(f"/api/v1/workspaces/{workspace['workspace_id']}", json={"auto_apply": None})

    assert response.status_code == 422, response.text


V1: str = "v1"
V2: str = "v2"
BOTH_APIS = pytest.mark.parametrize("api", [V1, V2])


def _create_through(
    client: TestClient, api: str, workspace: dict[str, Any], config_version: dict[str, Any], **attributes: Any
) -> Response:
    """Create a run over the native API or the one the Terraform CLI calls.

    Args:
        client: The caller.
        api: `v1` for the native API, `v2` for the CLI's.
        workspace: The workspace to run on.
        config_version: The uploaded config version to run.
        **attributes: Extra run attributes by their native names, sent hyphenated on v2.

    Returns:
        The create's response.
    """
    workspace_id, config_version_id = workspace["workspace_id"], config_version["config_version_id"]
    if api == V1:
        return client.post(
            "/api/v1/runs",
            json={"workspace_id": workspace_id, "config_version_id": config_version_id} | attributes,
        )
    body = {
        "data": {
            "type": "runs",
            "attributes": {name.replace("_", "-"): value for name, value in attributes.items()},
            "relationships": {
                "workspace": {"data": {"type": "workspaces", "id": workspace_id}},
                "configuration-version": {"data": {"type": "configuration-versions", "id": config_version_id}},
            },
        }
    }
    return client.post("/api/v2/runs", content=json.dumps(body), headers={"Content-Type": "application/vnd.api+json"})


def _created_id(response: Response, api: str) -> str:
    """The id of the run a create answered with."""
    assert response.status_code == 201, response.text
    return str(response.json()["run_id"] if api == V1 else response.json()["data"]["id"])


def _finish_plan(run_id: str) -> dict[str, Any]:
    """Report a plan with changes, land the confirmation token and return the stored run."""
    _plan(run_id)
    confirmations.handle_record(_record(run_id))
    return runs_service.get_run(run_id)


@BOTH_APIS
def test_a_caller_who_cannot_apply_gets_a_run_that_waits(  # noqa: PLR0917, PLR0913
    api, scoped_client, auth_client, auto_workspace, uploaded_config_version, stepfunctions
):
    """Leaving auto-apply out on an auto-apply workspace never turns `runs:write` into an apply."""
    client = scoped_client(RUNS_READ, RUNS_WRITE)
    run_id = _created_id(_create_through(client, api, auto_workspace, uploaded_config_version), api)
    assert runs_service.get_run(run_id)["auto_apply"] is False

    assert _finish_plan(run_id)["status"] == "awaiting_confirmation"
    assert stepfunctions.successes == []
    assert client.post(f"/api/v1/runs/{run_id}/confirm").status_code == 403

    assert auth_client.post(f"/api/v1/runs/{run_id}/confirm").status_code == 200
    assert runs_service.get_run(run_id)["status"] == "applying"


@BOTH_APIS
def test_a_caller_who_can_apply_still_auto_applies(
    api, scoped_client, auto_workspace, uploaded_config_version, stepfunctions
):
    """`runs:apply` beside `runs:write` keeps the workspace's setting working."""
    client = scoped_client(RUNS_READ, RUNS_WRITE, RUNS_APPLY)
    run_id = _created_id(_create_through(client, api, auto_workspace, uploaded_config_version), api)

    assert _finish_plan(run_id)["status"] == "applying"
    assert [call["taskToken"] for call in stepfunctions.successes] == [TASK_TOKEN]


@pytest.mark.parametrize(("api", "status"), [(V1, 403), (V2, 422)])
@pytest.mark.usefixtures("stepfunctions")
def test_asking_to_auto_apply_without_the_scope_is_refused(
    api, status, scoped_client, auto_workspace, uploaded_config_version
):
    """An outright request is refused rather than quietly held, and stores no run."""
    client = scoped_client(RUNS_READ, RUNS_WRITE)

    response = _create_through(client, api, auto_workspace, uploaded_config_version, auto_apply=True)

    assert response.status_code == status, response.text
    assert "runs:apply" in response.text
    if api == V1:
        assert response.json()["error_code"] == "AUTO_APPLY_NOT_PERMITTED"
    assert runs_service.list_runs(auto_workspace["workspace_id"]) == []


@BOTH_APIS
@pytest.mark.parametrize("value", [None, False])
def test_a_null_or_false_choice_without_the_scope_waits(  # noqa: PLR0917, PLR0913
    api, value, scoped_client, auto_workspace, uploaded_config_version, stepfunctions
):
    """Neither value asks to apply, so the create is accepted and its run waits for a person."""
    client = scoped_client(RUNS_READ, RUNS_WRITE)
    created = _create_through(client, api, auto_workspace, uploaded_config_version, auto_apply=value)
    run_id = _created_id(created, api)
    assert runs_service.get_run(run_id)["auto_apply"] is False

    assert _finish_plan(run_id)["status"] == "awaiting_confirmation"
    assert stepfunctions.successes == []


@BOTH_APIS
@pytest.mark.parametrize(
    ("workspace_setting", "choice", "status"),
    [(False, True, "applying"), (True, False, "awaiting_confirmation"), (True, None, "applying")],
)
def test_a_choice_by_a_caller_who_can_apply_overrides_the_workspace(  # noqa: PLR0917, PLR0913
    api, workspace_setting, choice, status, auth_client, auto_workspace, uploaded_config_version, stepfunctions
):
    """True and false decide for the run, and null follows the workspace."""
    _set_auto_apply(auth_client, auto_workspace, value=workspace_setting)
    created = _create_through(auth_client, api, auto_workspace, uploaded_config_version, auto_apply=choice)

    assert _finish_plan(_created_id(created, api))["status"] == status
    assert len(stepfunctions.successes) == (1 if status == "applying" else 0)


def test_a_later_edit_cannot_make_a_held_run_apply(
    scoped_client, auth_client, auto_workspace, uploaded_config_version, stepfunctions
):
    """Neither the caller's own edit nor an admin turning auto-apply back on revives the run's apply."""
    client = scoped_client(RUNS_READ, RUNS_WRITE, WORKSPACES_WRITE)
    _set_auto_apply(auth_client, auto_workspace, value=False)
    run_id = _created_id(_create_through(client, V1, auto_workspace, uploaded_config_version), V1)
    refused = client.patch(f"/api/v1/workspaces/{auto_workspace['workspace_id']}", json={"auto_apply": True})
    assert refused.status_code == 403, refused.text
    _set_auto_apply(auth_client, auto_workspace, value=True)

    assert _finish_plan(run_id)["status"] == "awaiting_confirmation"
    assert stepfunctions.successes == []


@pytest.mark.parametrize("override", [False, True])
def test_a_run_row_set_to_auto_apply_still_answers_to_its_creator(
    override, scoped_client, auto_workspace, uploaded_config_version, stepfunctions
):
    """The decision at the plan's end reads the creator's power, not only the run's flag."""
    client = scoped_client(RUNS_READ, RUNS_WRITE)
    run_id = _created_id(_create_through(client, V1, auto_workspace, uploaded_config_version), V1)
    repositories.runs().update(
        {"run_id": run_id},
        update_expression="SET auto_apply = :on, auto_apply_override = :override",
        expression_values={":on": True, ":override": override},
    )

    stored = _finish_plan(run_id)

    assert stored["status"] == "awaiting_confirmation"
    assert stored["auto_apply"] is False
    assert stepfunctions.successes == []


@pytest.mark.parametrize(("source", "status"), [("api", "awaiting_confirmation"), ("vcs_push", "applying")])
@pytest.mark.usefixtures("stepfunctions")
def test_a_run_from_before_the_record_applies_only_for_a_push(
    source, status, auth_client, auto_workspace, uploaded_config_version
):
    """A run in flight across the upgrade names no creator power, so only a push's still applies."""
    run_id = _create(auth_client, auto_workspace, uploaded_config_version)["run_id"]
    repositories.runs().update(
        {"run_id": run_id},
        update_expression="SET #source = :source REMOVE auto_apply_authorized",
        expression_names={"#source": "source"},
        expression_values={":source": source},
    )

    assert _finish_plan(run_id)["status"] == status
