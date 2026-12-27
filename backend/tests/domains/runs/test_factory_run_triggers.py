"""The factory grant creates and updates run triggers, without a run's API token ever holding `runs:write`.

Creating or editing a trigger needs `runs:write`, which no run token may hold. On those two
routes alone, a run token holding `workspaces:factory` stands in for it, so the
WebbPulse-Platform factory can declare triggers. Every other run token, and every person or
agent key without `runs:write`, is still refused, and the factory still cannot queue a run.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from webbpulse.identity.api_keys import mint

from app.common.composition.settings import get_settings
from app.common.core.auth import (
    RUN_API_TOKEN_KIND,
    RUN_API_TOKEN_SCOPES,
    RUN_TOKEN_STEP_UP_CODE,
    RUNS_APPLY,
    RUNS_WRITE,
    api_key_store,
)
from app.domains.runs import service as runs_service
from tests.conftest import WORKSPACE_PAYLOAD

WORKSPACES = "/api/v1/workspaces"
WRITE_GRANT = ["workspaces:read", "workspaces:write", "variables:read", "variables:write", "registry:read"]
FACTORY_GRANT = [*WRITE_GRANT, "registry:write", "workspaces:factory"]
INSUFFICIENT_SCOPE = "INSUFFICIENT_SCOPE"


@pytest.fixture
def api_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment whose API origin is `api.terraform.example.test`, so a bundle carries an API token."""
    monkeypatch.setenv("API_BASE_URL", "https://api.terraform.example.test/")


@pytest.fixture
def make_workspace(auth_client: TestClient):
    """A factory creating a workspace bound to a repository and tracked branch, as a downstream needs."""

    def create(name: str) -> dict[str, Any]:
        """Create the workspace `name` through the admin agent key."""
        payload = WORKSPACE_PAYLOAD | {"name": name, "vcs_repo": "WebbPulse/example-infra", "tracked_branch": "main"}
        response = auth_client.post(WORKSPACES, json=payload)
        assert response.status_code == 201, response.text
        return response.json()

    return create


def _grant(auth_client: TestClient, workspace_id: str, scopes: list[str]) -> None:
    """Set a workspace's run API token grant through the admin agent key."""
    response = auth_client.patch(f"{WORKSPACES}/{workspace_id}", json={"run_api_token_scopes": scopes})
    assert response.status_code == 200, response.text


def _token(
    auth_client: TestClient,
    runner_client: TestClient,
    run: dict[str, Any],
    scopes: list[str],
    *,
    phase: str = "applying",
) -> str:
    """The run's API token for `phase`, under a workspace grant of `scopes`."""
    _grant(auth_client, run["workspace_id"], scopes)
    if phase == "applying":
        runs_service._update_run(
            run["run_id"],
            {"status": "applying"},
            settings=get_settings(),
            expected_statuses=frozenset({"planning"}),
        )
    response = runner_client.get(f"/api/v1/runs/{run['run_id']}/bundle")
    assert response.status_code == 200, response.text
    api = response.json()["api"]
    assert api is not None
    return str(api["token"])


def _as(app: Any, token: str) -> TestClient:
    """A client presenting `token`."""
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


def _create(client: TestClient, upstream_id: str, downstream_id: str, **body: Any):
    """POST one trigger from `upstream_id` to `downstream_id`."""
    return client.post(
        f"{WORKSPACES}/{upstream_id}/run-triggers",
        json={"downstream_workspace_id": downstream_id, **body},
    )


def _update(client: TestClient, upstream_id: str, trigger_id: str, watched: list[str] | None):
    """PATCH one trigger's watched outputs."""
    return client.patch(f"{WORKSPACES}/{upstream_id}/run-triggers/{trigger_id}", json={"watched_outputs": watched})


def _triggers(auth_client: TestClient, upstream_id: str) -> list[dict[str, Any]]:
    """The upstream's triggers, read through the admin agent key."""
    return auth_client.get(f"{WORKSPACES}/{upstream_id}/run-triggers").json()["items"]


def _refused(response: Any, error_code: str) -> None:
    """Assert a 403 carrying `error_code`."""
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == error_code


def test_runs_write_stays_out_of_every_run_token_grant() -> None:
    """The grantable set still excludes `runs:write`, `runs:apply`, admin and the runner scopes."""
    assert RUNS_WRITE not in RUN_API_TOKEN_SCOPES
    assert RUNS_APPLY not in RUN_API_TOKEN_SCOPES
    assert {"admin", "runner", "runner:registry", "state:download", "state:write"}.isdisjoint(RUN_API_TOKEN_SCOPES)


def test_an_admin_cannot_grant_runs_write_to_a_run(auth_client: TestClient, workspace: dict[str, Any]) -> None:
    """Not even an admin can put `runs:write` in a workspace's run API token grant."""
    response = auth_client.patch(
        f"{WORKSPACES}/{workspace['workspace_id']}", json={"run_api_token_scopes": [*FACTORY_GRANT, RUNS_WRITE]}
    )

    assert response.status_code == 422, response.text


@pytest.mark.usefixtures("api_origin")
def test_the_factory_creates_and_updates_a_trigger_between_other_workspaces(
    app: Any,
    auth_client: TestClient,
    created_run: dict[str, Any],
    runner_client: TestClient,
    make_workspace,
) -> None:
    """The factory's apply token declares a trigger between two workspaces it manages, and edits it."""
    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT)
    upstream, downstream = make_workspace("network"), make_workspace("app")

    with _as(app, token) as client:
        created = _create(client, upstream["workspace_id"], downstream["workspace_id"], watched_outputs=["vpc_id"])
        assert created.status_code == 201, created.text
        trigger_id = created.json()["trigger_id"]
        updated = _update(client, upstream["workspace_id"], trigger_id, ["vpc_id", "subnet_ids"])

    assert updated.status_code == 200, updated.text
    stored = _triggers(auth_client, upstream["workspace_id"])
    assert [(item["downstream_workspace_id"], item["watched_outputs"]) for item in stored] == [
        (downstream["workspace_id"], ["subnet_ids", "vpc_id"])
    ]


@pytest.mark.usefixtures("api_origin")
def test_the_factory_creates_a_trigger_from_its_own_workspace(
    app: Any,
    auth_client: TestClient,
    created_run: dict[str, Any],
    runner_client: TestClient,
    make_workspace,
) -> None:
    """The factory workspace itself may be the upstream."""
    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT)
    downstream = make_workspace("app")

    with _as(app, token) as client:
        created = _create(client, created_run["workspace_id"], downstream["workspace_id"])

    assert created.status_code == 201, created.text


@pytest.mark.usefixtures("api_origin")
def test_the_factory_still_cannot_queue_or_apply_a_run(
    app: Any,
    auth_client: TestClient,
    created_run: dict[str, Any],
    runner_client: TestClient,
    uploaded_config_version: dict[str, Any],
) -> None:
    """Standing in for `runs:write` on triggers gives the factory no power over runs themselves."""
    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT)

    with _as(app, token) as client:
        queued = client.post(
            "/api/v1/runs",
            json={
                "workspace_id": created_run["workspace_id"],
                "config_version_id": uploaded_config_version["config_version_id"],
                "plan_only": False,
                "message": "Queued by a run.",
            },
        )
        confirmed = client.post(f"/api/v1/runs/{created_run['run_id']}/confirm", json={})
        cancelled = client.post(f"/api/v1/runs/{created_run['run_id']}/cancel", json={})

    _refused(queued, INSUFFICIENT_SCOPE)
    _refused(confirmed, INSUFFICIENT_SCOPE)
    _refused(cancelled, INSUFFICIENT_SCOPE)


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_without_the_factory_grant_cannot_create_or_update_a_trigger(
    app: Any,
    auth_client: TestClient,
    created_run: dict[str, Any],
    runner_client: TestClient,
    make_workspace,
) -> None:
    """A non-factory workspace's write token is refused even with its own workspace as the upstream."""
    token = _token(auth_client, runner_client, created_run, WRITE_GRANT)
    own = created_run["workspace_id"]
    downstream = make_workspace("app")
    existing = _create(auth_client, own, downstream["workspace_id"]).json()

    with _as(app, token) as client:
        created = _create(client, own, make_workspace("db")["workspace_id"])
        updated = _update(client, own, existing["trigger_id"], ["vpc_id"])

    _refused(created, RUN_TOKEN_STEP_UP_CODE)
    _refused(updated, RUN_TOKEN_STEP_UP_CODE)
    assert [item["watched_outputs"] for item in _triggers(auth_client, own)] == [existing["watched_outputs"]]


@pytest.mark.usefixtures("api_origin")
def test_a_revoked_factory_grant_stops_a_live_token_at_once(
    app: Any,
    auth_client: TestClient,
    created_run: dict[str, Any],
    runner_client: TestClient,
    make_workspace,
) -> None:
    """The grant is read live, so dropping `workspaces:factory` refuses a token minted with it."""
    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT)
    _grant(auth_client, created_run["workspace_id"], WRITE_GRANT)
    upstream, downstream = make_workspace("network"), make_workspace("app")

    with _as(app, token) as client:
        refused = _create(client, upstream["workspace_id"], downstream["workspace_id"])

    assert refused.status_code == 403, refused.text
    assert _triggers(auth_client, upstream["workspace_id"]) == []


@pytest.mark.usefixtures("api_origin")
def test_a_planning_factory_token_cannot_create_a_trigger(
    app: Any,
    auth_client: TestClient,
    created_run: dict[str, Any],
    runner_client: TestClient,
    make_workspace,
) -> None:
    """The plan phase's token drops `workspaces:write`, so the factory grant alone changes nothing."""
    token = _token(auth_client, runner_client, created_run, FACTORY_GRANT, phase="planning")
    upstream, downstream = make_workspace("network"), make_workspace("app")

    with _as(app, token) as client:
        refused = _create(client, upstream["workspace_id"], downstream["workspace_id"])

    _refused(refused, INSUFFICIENT_SCOPE)
    assert _triggers(auth_client, upstream["workspace_id"]) == []


def test_a_run_shaped_key_from_another_tenant_holds_nothing(
    app: Any,
    auth_client: TestClient,
    created_run: dict[str, Any],
    make_workspace,
) -> None:
    """A key claiming the factory workspace under any tenant but the plane's own is not a run token at all."""
    _grant(auth_client, created_run["workspace_id"], FACTORY_GRANT)
    foreign = mint(
        user_id=created_run["run_id"],
        tenant_id="another-tenant",
        scopes=tuple(FACTORY_GRANT),
        name="foreign run token",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        store=api_key_store(),
        kind=RUN_API_TOKEN_KIND,
        metadata={"workspace_id": created_run["workspace_id"]},
    )
    upstream, downstream = make_workspace("network"), make_workspace("app")

    with _as(app, foreign.plaintext) as client:
        refused = _create(client, upstream["workspace_id"], downstream["workspace_id"])

    _refused(refused, INSUFFICIENT_SCOPE)
    assert _triggers(auth_client, upstream["workspace_id"]) == []


def test_a_key_without_runs_write_cannot_update_a_trigger(
    scoped_client, auth_client: TestClient, make_workspace
) -> None:
    """A person's or agent's key still needs `runs:write`; the factory exemption is for run tokens alone."""
    upstream, downstream = make_workspace("network"), make_workspace("app")
    existing = _create(auth_client, upstream["workspace_id"], downstream["workspace_id"]).json()
    limited = scoped_client("workspaces:read", "workspaces:write")

    with limited:
        refused = _update(limited, upstream["workspace_id"], existing["trigger_id"], ["vpc_id"])

    _refused(refused, INSUFFICIENT_SCOPE)
    assert [item["watched_outputs"] for item in _triggers(auth_client, upstream["workspace_id"])] == [
        existing["watched_outputs"]
    ]
