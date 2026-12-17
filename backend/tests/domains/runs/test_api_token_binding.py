"""A run's API token is bound to its own workspace, read-only while planning and for every speculative plan.

The factory grant, `workspaces:factory`, is the one way a run's token reaches past its
own workspace, creates workspaces or passes step-up; the WebbPulse-Platform workspace
holds it for the factory configuration that manages every other workspace.
"""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from webbpulse.audit import AuditQuery

from app.common import audit
from app.common.composition.settings import get_settings
from app.common.core.auth import (
    RUN_API_TOKEN_SCOPES_VERSION,
    RUN_API_TOKEN_SCOPES_VERSION_ATTRIBUTE,
    RUN_TOKEN_STEP_UP_CODE,
    RUN_TOKEN_WORKSPACE_BOUND_CODE,
)
from app.common.db import repositories
from app.domains.runs import api_credentials
from app.domains.runs import service as runs_service
from tests.conftest import WORKSPACE_PAYLOAD, runner_token

BASE = "/api/v1/runs"
WRITE_GRANT = ["workspaces:read", "workspaces:write", "variables:read", "variables:write", "registry:read"]
FACTORY_GRANT = [*WRITE_GRANT, "registry:write", "workspaces:factory"]
PRE_FACTORY_GRANT = [*WRITE_GRANT, "registry:write"]
PLAN_SCOPES = ["workspaces:read", "variables:read", "registry:read"]
ORG = "/api/v2/organizations/WebbPulse"
NEW_ROLE = "arn:aws:iam::870550636948:role/webbpulse-terraform-test-other"
READER = "arn:aws:iam::488386929690:role/WebbPulse-Terraform-Route53-Reader"
PLAN_SECRET = "arn:aws:secretsmanager:us-west-2:870550636948:secret:example-prod/app-*"  # noqa: S105


@pytest.fixture
def api_origin(monkeypatch):
    """A deployment whose API origin is `api.terraform.example.test`."""
    monkeypatch.setenv("API_BASE_URL", "https://api.terraform.example.test/")


@pytest.fixture
def other_workspace(auth_client):
    """A second workspace the run does not belong to."""
    response = auth_client.post("/api/v1/workspaces", json={**WORKSPACE_PAYLOAD, "name": "someone-else"})
    assert response.status_code == 201, response.text
    return response.json()


def _path(workspace_id):
    """A workspace's API path."""
    return f"/api/v1/workspaces/{workspace_id}"


def _grant(auth_client, workspace_id, scopes):
    """Set a workspace's run API token grant through the admin agent key."""
    response = auth_client.patch(_path(workspace_id), json={"run_api_token_scopes": scopes})
    assert response.status_code == 200, response.text


def _bundle(runner_client, run_id):
    """The run's bundle, asserting it was served."""
    response = runner_client.get(f"{BASE}/{run_id}/bundle")
    assert response.status_code == 200, response.text
    return response.json()


def _applying(run_id):
    """Move the run to its apply phase, as a confirmation would."""
    runs_service._update_run(
        run_id, {"status": "applying"}, settings=get_settings(), expected_statuses=frozenset({"planning"})
    )


def _token(auth_client, runner_client, run, scopes, *, phase="applying"):
    """The run's API token for `phase`, under a workspace grant of `scopes`."""
    _grant(auth_client, run["workspace_id"], scopes)
    if phase == "applying":
        _applying(run["run_id"])
    api = _bundle(runner_client, run["run_id"])["api"]
    assert api is not None
    return api["token"]


def _as(app, token):
    """A client presenting `token`."""
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


def _bound(response):
    """The refusal a run token gets outside its own workspace."""
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == RUN_TOKEN_WORKSPACE_BOUND_CODE


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_cannot_write_another_workspace(app, auth_client, created_run, runner_client, other_workspace):
    """Writes, variable writes and reads of a workspace the run is not in are refused."""
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT)
    other = other_workspace["workspace_id"]

    with _as(app, token) as client:
        _bound(client.patch(_path(other), json={"description": "hijacked"}))
        _bound(client.put(f"{_path(other)}/variables/x", json={"value": "y"}))
        _bound(client.delete(f"{_path(other)}/variables/x"))
        _bound(client.get(_path(other)))
        _bound(client.get(f"{_path(other)}/variables"))
        _bound(client.get(f"{_path(other)}/notification-configurations"))

    assert auth_client.get(_path(other)).json()["description"] == WORKSPACE_PAYLOAD["description"]


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_still_writes_its_own_workspace(app, auth_client, created_run, runner_client):
    """The binding leaves the run's own workspace within its grant."""
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT)
    own = created_run["workspace_id"]

    with _as(app, token) as client:
        assert client.patch(_path(own), json={"description": "managed"}).status_code == 200
        assert client.put(f"{_path(own)}/variables/x", json={"value": "y"}).status_code in (200, 201)


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_lists_only_its_own_workspace(app, auth_client, created_run, runner_client, other_workspace):
    """Listing workspaces, over either API, shows a run token its own workspace and nothing else."""
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT)
    own = created_run["workspace_id"]

    with _as(app, token) as client:
        listed = client.get("/api/v1/workspaces")
        tfe_listed = client.get(f"{ORG}/workspaces")
        by_name = client.get(f"{ORG}/workspaces/{other_workspace['name']}")

    assert listed.status_code == 200, listed.text
    assert [item["workspace_id"] for item in listed.json()["items"]] == [own]
    assert tfe_listed.status_code == 200, tfe_listed.text
    assert [item["id"] for item in tfe_listed.json()["data"]] == [own]
    assert by_name.status_code == 404, by_name.text


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_cannot_make_list_wide_writes(app, auth_client, created_run, runner_client):
    """Creating a workspace or a project names no workspace, so it is refused."""
    token = _token(auth_client, runner_client, created_run, [*WRITE_GRANT, "registry:write"])

    with _as(app, token) as client:
        _bound(client.post("/api/v1/workspaces", json={**WORKSPACE_PAYLOAD, "name": "spawned"}))
        _bound(client.post("/api/v1/projects", json={"name": "spawned"}))
        _bound(client.post("/api/v1/registry/modules", json={}))


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_never_passes_step_up(app, auth_client, created_run, runner_client):
    """A sensitive variable or a run role change in its own workspace needs a person's recent login."""
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT)
    own = created_run["workspace_id"]

    with _as(app, token) as client:
        sensitive = client.put(f"{_path(own)}/variables/secret", json={"value": "v", "sensitive": True})
        role = client.patch(_path(own), json={"pending_run_role_arn": NEW_ROLE})

    for response in (sensitive, role):
        assert response.status_code == 403, response.text
        assert response.json()["error_code"] == RUN_TOKEN_STEP_UP_CODE


@pytest.mark.usefixtures("api_origin")
def test_the_factory_grant_reaches_every_workspace(app, auth_client, created_run, runner_client, other_workspace):
    """The factory's token writes other workspaces, sets sensitive variables and creates workspaces."""
    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT)
    other = other_workspace["workspace_id"]

    with _as(app, token) as client:
        assert client.patch(_path(other), json={"description": "managed"}).status_code == 200
        sensitive = client.put(f"{_path(other)}/variables/secret", json={"value": "v", "sensitive": True})
        assert sensitive.status_code in (200, 201), sensitive.text
        created = client.post("/api/v1/workspaces", json={**WORKSPACE_PAYLOAD, "name": "factory-made"})
        assert created.status_code == 201, created.text
        listed = client.get("/api/v1/workspaces").json()["items"]

    assert len(listed) == 3


@pytest.mark.usefixtures("api_origin")
def test_the_factory_sets_what_another_workspaces_plans_reach(
    app, auth_client, created_run, runner_client, other_workspace
):
    """The factory's token names another workspace's plan readers and plan secrets."""
    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT)
    access = {"plan_assume_role_arns": [READER], "plan_secret_arns": [PLAN_SECRET]}

    with _as(app, token) as client:
        response = client.patch(_path(other_workspace["workspace_id"]), json=access)

    assert response.status_code == 200, response.text
    assert {field: response.json()[field] for field in access} == access


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_without_the_factory_grant_cannot_set_plan_access(app, auth_client, created_run, runner_client):
    """Plan readers and plan secrets take admin or the factory grant, even on the run's own workspace."""
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT)

    with _as(app, token) as client:
        for access in ({"plan_assume_role_arns": [READER]}, {"plan_secret_arns": [PLAN_SECRET]}):
            response = client.patch(_path(created_run["workspace_id"]), json=access)
            assert response.status_code == 403, response.text


@pytest.mark.usefixtures("api_origin")
def test_the_factory_creates_a_workspace_with_auto_apply_on(app, auth_client, created_run, runner_client):
    """The factory's token creates a staging workspace that auto-applies, recorded like an admin's create."""

    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT)

    with _as(app, token) as client:
        response = client.post(
            "/api/v1/workspaces", json={**WORKSPACE_PAYLOAD, "name": "factory-staging", "auto_apply": True}
        )

    assert response.status_code == 201, response.text
    assert response.json()["auto_apply"] is True
    page = audit.store().list_events(audit.AUDIT_TENANT, AuditQuery(action=audit.WORKSPACE_CREATED))
    assert any(event.target.id == response.json()["workspace_id"] for event in page.events)


@pytest.mark.usefixtures("api_origin")
def test_the_factory_turns_auto_apply_on(app, auth_client, created_run, runner_client, other_workspace):
    """The factory's token turns another workspace's auto-apply on, recorded as the auto-apply change."""

    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT)

    with _as(app, token) as client:
        response = client.patch(_path(other_workspace["workspace_id"]), json={"auto_apply": True})

    assert response.status_code == 200, response.text
    assert response.json()["auto_apply"] is True
    page = audit.store().list_events(audit.AUDIT_TENANT, AuditQuery(action=audit.AUTO_APPLY_CHANGED))
    assert len(page.events) == 1
    assert page.events[0].target.id == other_workspace["workspace_id"]
    assert page.events[0].after == {"auto_apply": True}


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_without_the_factory_grant_cannot_turn_auto_apply_on(app, auth_client, created_run, runner_client):
    """Auto-apply takes admin or the factory grant, on create and on edit alike."""
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT)

    with _as(app, token) as client:
        edited = client.patch(_path(created_run["workspace_id"]), json={"auto_apply": True})
        created = client.post(
            "/api/v1/workspaces", json={**WORKSPACE_PAYLOAD, "name": "not-factory", "auto_apply": True}
        )

    assert edited.status_code == 403, edited.text
    assert created.status_code == 403, created.text


@pytest.mark.usefixtures("api_origin")
def test_a_revoked_factory_grant_binds_a_live_token(app, auth_client, created_run, runner_client, other_workspace):
    """Dropping `workspaces:factory` from the grant binds the token at once."""
    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT)
    _grant(auth_client, created_run["workspace_id"], WRITE_GRANT)

    with _as(app, token) as client:
        _bound(client.patch(_path(other_workspace["workspace_id"]), json={"description": "x"}))


def test_only_an_admin_may_grant_the_factory_scope(scoped_client, workspace):
    """The factory grant is set like any other grant: admin plus step-up."""
    with scoped_client("workspaces:read", "workspaces:write") as client:
        response = client.patch(_path(workspace["workspace_id"]), json={"run_api_token_scopes": ["workspaces:factory"]})

    assert response.status_code == 403, response.text


@pytest.mark.usefixtures("api_origin")
def test_a_factory_plan_reads_every_workspace_but_writes_none(
    app, auth_client, created_run, runner_client, other_workspace
):
    """The plan phase keeps the factory's reach for refresh, without any write scope."""
    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT, phase="planning")
    other = other_workspace["workspace_id"]

    with _as(app, token) as client:
        assert client.get(_path(other)).status_code == 200
        assert client.get(f"{_path(other)}/variables").status_code == 200
        assert client.patch(_path(other), json={"description": "x"}).status_code == 403
        assert client.put(f"{_path(other)}/variables/x", json={"value": "y"}).status_code == 403


@pytest.mark.usefixtures("api_origin")
def test_the_plan_phase_token_is_read_only(app, auth_client, created_run, runner_client):
    """While planning, the token carries the grant's reads and no write."""
    _grant(auth_client, created_run["workspace_id"], FACTORY_GRANT)
    api = _bundle(runner_client, created_run["run_id"])["api"]

    assert api["scopes"] == ["workspaces:read", "variables:read", "registry:read", "workspaces:factory"]
    with _as(app, api["token"]) as client:
        assert client.patch(_path(created_run["workspace_id"]), json={"description": "x"}).status_code == 403


@pytest.mark.usefixtures("api_origin")
@pytest.mark.parametrize(
    "changes", [{"add": 1, "change": 0, "destroy": 0}, {"add": 0, "change": 0, "destroy": 0}], ids=["changes", "none"]
)
def test_the_plan_phase_token_is_revoked_when_planning_ends(app, auth_client, created_run, runner_client, changes):
    """Whether the run then waits for confirmation or finishes, the plan's token is dead."""
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT, phase="planning")
    with _as(app, token) as client:
        assert client.get("/api/v1/workspaces").status_code == 200

    runs_service.record_phase_result(
        created_run["run_id"], {"phase": "plan", "exit_code": 0, "changes": changes, "error": ""}
    )

    with _as(app, token) as client:
        assert client.get("/api/v1/workspaces").status_code == 401


@pytest.mark.usefixtures("api_origin")
def test_a_failed_plan_revokes_its_token(app, auth_client, created_run, runner_client):
    """An errored plan's token is dead too."""
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT, phase="planning")

    runs_service.record_phase_result(
        created_run["run_id"], {"phase": "plan", "exit_code": 1, "changes": {}, "error": "boom"}
    )

    with _as(app, token) as client:
        assert client.get("/api/v1/workspaces").status_code == 401


@pytest.mark.usefixtures("api_origin")
def test_a_plan_only_run_gets_a_read_only_token(app, auth_client, plan_only_run, other_workspace):
    """A speculative run's token carries the grant's reads and the factory's reach, and writes nothing."""
    _grant(auth_client, plan_only_run["workspace_id"], FACTORY_GRANT)
    run_id = plan_only_run["run_id"]
    other = other_workspace["workspace_id"]

    with _as(app, runner_token(run_id)) as client:
        response = client.get(f"{BASE}/{run_id}/bundle")

    assert response.status_code == 200, response.text
    api = response.json()["api"]
    assert api["scopes"] == [*PLAN_SCOPES, "workspaces:factory"]
    with _as(app, api["token"]) as client:
        assert client.get(_path(other)).status_code == 200
        assert client.get(f"{_path(other)}/variables").status_code == 200
        assert client.patch(_path(other), json={"description": "x"}).status_code == 403
        assert client.put(f"{_path(other)}/variables/x", json={"value": "y"}).status_code == 403
        assert client.post("/api/v1/workspaces", json={**WORKSPACE_PAYLOAD, "name": "spawned"}).status_code == 403


@pytest.mark.usefixtures("api_origin")
@pytest.mark.parametrize("status", ["planning", "applying"])
def test_a_pull_request_plan_gets_the_plan_token(created_run, status):
    """A run from a pull request is speculative, so either phase gets the read-only plan token and lifetime."""
    run = {**created_run, "status": status, "source": "vcs_pr", "plan_only": False}
    workspace = {"workspace_id": created_run["workspace_id"], "run_api_token_scopes": FACTORY_GRANT}

    issued = api_credentials.issue(run, workspace, settings=get_settings())

    assert issued is not None
    assert issued["scopes"] == [*PLAN_SCOPES, "workspaces:factory"]
    lifetime = datetime.fromisoformat(issued["expires_at"]) - datetime.now(UTC)
    assert lifetime <= api_credentials.PHASE_TTLS["planning"]


@pytest.mark.usefixtures("api_origin")
def test_a_speculative_plan_with_a_write_only_grant_gets_no_token(created_run):
    """A grant with nothing to read hands a speculative plan nothing."""
    run = {**created_run, "status": "planning", "plan_only": True}
    workspace = {"workspace_id": created_run["workspace_id"], "run_api_token_scopes": ["workspaces:write"]}

    assert api_credentials.issue(run, workspace, settings=get_settings()) is None


def _store_grant(workspace_id, scopes):
    """Write a grant straight to the table, as one set before grants carried a version."""
    repositories.workspaces().update(
        {"workspace_id": workspace_id},
        update_expression="SET run_api_token_scopes = :scopes",
        expression_values={":scopes": scopes},
    )


def _stored(workspace_id):
    """The workspace row as stored."""
    return repositories.workspaces().get({"workspace_id": workspace_id}, consistent=True) or {}


@pytest.mark.usefixtures("api_origin")
def test_a_pre_factory_grant_with_every_write_scope_gains_the_factory_grant_once(
    app, auth_client, created_run, runner_client, other_workspace
):
    """The factory workspace keeps its reach through the release, with no admin call, and only once."""
    own = created_run["workspace_id"]
    _store_grant(own, PRE_FACTORY_GRANT)

    first = _bundle(runner_client, created_run["run_id"])["api"]
    second = _bundle(runner_client, created_run["run_id"])["api"]

    assert first["scopes"] == [*PLAN_SCOPES, "workspaces:factory"]
    assert second["scopes"] == first["scopes"]
    stored = _stored(own)
    assert stored["run_api_token_scopes"] == [*PRE_FACTORY_GRANT, "workspaces:factory"]
    assert int(stored[RUN_API_TOKEN_SCOPES_VERSION_ATTRIBUTE]) == RUN_API_TOKEN_SCOPES_VERSION
    with _as(app, second["token"]) as client:
        assert client.get(_path(other_workspace["workspace_id"])).status_code == 200
    assert RUN_API_TOKEN_SCOPES_VERSION_ATTRIBUTE not in auth_client.get(_path(own)).json()


@pytest.mark.usefixtures("api_origin", "auth_client")
def test_a_pre_factory_grant_without_every_write_scope_is_left_alone(created_run, runner_client):
    """Only a grant that could already write everything was the factory's."""
    own = created_run["workspace_id"]
    _store_grant(own, WRITE_GRANT)

    api = _bundle(runner_client, created_run["run_id"])["api"]

    assert api["scopes"] == PLAN_SCOPES
    assert _stored(own)["run_api_token_scopes"] == WRITE_GRANT
    assert RUN_API_TOKEN_SCOPES_VERSION_ATTRIBUTE not in _stored(own)


@pytest.mark.usefixtures("api_origin")
def test_a_grant_an_admin_sets_is_never_migrated(auth_client, created_run, runner_client):
    """An edit stamps the grant's version, so every write scope without the factory grant stays bound."""
    own = created_run["workspace_id"]
    _grant(auth_client, own, PRE_FACTORY_GRANT)

    api = _bundle(runner_client, created_run["run_id"])["api"]

    assert api["scopes"] == PLAN_SCOPES
    assert _stored(own)["run_api_token_scopes"] == PRE_FACTORY_GRANT
    assert int(_stored(own)[RUN_API_TOKEN_SCOPES_VERSION_ATTRIBUTE]) == RUN_API_TOKEN_SCOPES_VERSION


@pytest.mark.usefixtures("created_run")
def test_a_person_is_not_bound(auth_client, other_workspace):
    """The binding concerns run tokens only; an agent key still reaches every workspace."""
    assert auth_client.get(_path(other_workspace["workspace_id"])).status_code == 200
    assert len(auth_client.get("/api/v1/workspaces").json()["items"]) == 2


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_cannot_reach_another_workspaces_runs_over_v2(
    app, auth_client, created_run, runner_client, other_workspace
):
    """The v2 runs routes bind a run token before its scopes are checked, so another workspace is refused outright.

    A run token holds no `runs:*` scope today, so the scope guard would refuse it as well;
    the binding keeps that true if a grant ever gains one (TF-275).
    """
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT)
    other = other_workspace["workspace_id"]
    body = {
        "data": {
            "type": "runs",
            "attributes": {},
            "relationships": {"workspace": {"data": {"type": "workspaces", "id": other}}},
        }
    }

    with _as(app, token) as client:
        created = client.post("/api/v2/runs", json=body, headers={"Content-Type": "application/vnd.api+json"})
        listed = client.get(f"/api/v2/workspaces/{other}/runs")

    for response in (created, listed):
        assert response.status_code == 403, response.text
        assert response.json()["errors"][0]["code"] == RUN_TOKEN_WORKSPACE_BOUND_CODE
