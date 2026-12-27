"""The run triggers API: create, list, read, update and delete, and the refusals around them."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.common.core.auth import ALL_SCOPES, STEP_UP_MAX_AGE_SECONDS
from app.common.workspaces.run_triggers import MAX_RUN_TRIGGERS_PER_WORKSPACE
from tests.conftest import WORKSPACE_PAYLOAD, person_headers, seed_user

BASE = "/api/v1/workspaces"


@pytest.fixture
def make_workspace(auth_client):
    """A factory creating a workspace, bound to a repository and branch unless told otherwise."""

    def create(name: str, *, bound: bool = True) -> dict[str, Any]:
        payload = WORKSPACE_PAYLOAD | {"name": name}
        if bound:
            payload |= {"vcs_repo": "WebbPulse/example-infra", "tracked_branch": "main"}
        response = auth_client.post(BASE, json=payload)
        assert response.status_code == 201, response.text
        return response.json()

    return create


def _trigger(client: TestClient, upstream: dict[str, Any], downstream: dict[str, Any], **body: Any):
    """POST one trigger from `upstream` to `downstream`."""
    return client.post(
        f"{BASE}/{upstream['workspace_id']}/run-triggers",
        json={"downstream_workspace_id": downstream["workspace_id"], **body},
    )


def test_a_trigger_round_trips(auth_client, make_workspace):
    """Create, list, read, update and delete a trigger, watched outputs normalized to a sorted set."""
    upstream, downstream = make_workspace("network"), make_workspace("app")

    created = _trigger(auth_client, upstream, downstream, watched_outputs=["vpc_id", "subnet_ids", "vpc_id"])

    assert created.status_code == 201, created.text
    body = created.json()
    assert body["trigger_id"].startswith("rt-")
    assert body["upstream_workspace_id"] == upstream["workspace_id"]
    assert body["downstream_workspace_id"] == downstream["workspace_id"]
    assert body["watched_outputs"] == ["subnet_ids", "vpc_id"]
    path = f"{BASE}/{upstream['workspace_id']}/run-triggers/{body['trigger_id']}"
    assert auth_client.get(f"{BASE}/{upstream['workspace_id']}/run-triggers").json()["items"] == [body]
    assert auth_client.get(path).json() == body

    updated = auth_client.patch(path, json={"watched_outputs": None})

    assert updated.status_code == 200, updated.text
    assert updated.json()["watched_outputs"] is None
    assert updated.json()["updated_at"]
    assert auth_client.delete(path).status_code == 204
    assert auth_client.get(path).status_code == 404
    assert auth_client.delete(path).status_code == 404


def test_the_workspace_never_renders_its_triggers(auth_client, make_workspace):
    """The trigger map stays off the workspace response; only the trigger routes show it."""
    upstream, downstream = make_workspace("network"), make_workspace("app")
    assert _trigger(auth_client, upstream, downstream).status_code == 201

    assert "run_triggers" not in auth_client.get(f"{BASE}/{upstream['workspace_id']}").json()


def test_a_trigger_that_closes_a_cycle_is_refused(auth_client, make_workspace):
    """a -> b -> c is fine; c -> a would loop, and the error names the loop."""
    first, second, third = make_workspace("a"), make_workspace("b"), make_workspace("c")
    assert _trigger(auth_client, first, second).status_code == 201
    assert _trigger(auth_client, second, third).status_code == 201

    refused = _trigger(auth_client, third, first)

    assert refused.status_code == 422
    assert "RUN_TRIGGER_CYCLE" in refused.text
    loop = [third["workspace_id"], first["workspace_id"], second["workspace_id"], third["workspace_id"]]
    assert " -> ".join(loop) in refused.text


def test_a_workspace_cannot_trigger_itself(auth_client, make_workspace):
    """A self edge is the shortest cycle."""
    only = make_workspace("solo")

    refused = _trigger(auth_client, only, only)

    assert refused.status_code == 422
    assert "RUN_TRIGGER_CYCLE" in refused.text


def test_a_downstream_without_a_tracked_branch_is_refused(auth_client, make_workspace):
    """A triggered run plans the tracked branch, so a workspace with none cannot be a downstream."""
    upstream, unbound = make_workspace("network"), make_workspace("manual", bound=False)

    refused = _trigger(auth_client, upstream, unbound)

    assert refused.status_code == 422
    assert "RUN_TRIGGER_DOWNSTREAM_INVALID" in refused.text
    assert "tracked branch" in refused.text


def test_an_unknown_downstream_is_refused(auth_client, make_workspace):
    """A downstream that does not exist is a 422, and an unknown upstream a 404."""
    upstream = make_workspace("network")
    ghost = {"workspace_id": "ws-01ARZ3NDEKTSV4RRFFQ69G5FAV"}

    assert _trigger(auth_client, upstream, ghost).status_code == 422
    assert _trigger(auth_client, ghost, upstream).status_code == 404


def test_a_second_trigger_to_the_same_downstream_conflicts(auth_client, make_workspace):
    """One trigger per pair; the watched outputs are edited instead."""
    upstream, downstream = make_workspace("network"), make_workspace("app")
    assert _trigger(auth_client, upstream, downstream).status_code == 201

    refused = _trigger(auth_client, upstream, downstream, watched_outputs=["vpc_id"])

    assert refused.status_code == 409
    assert "RUN_TRIGGER_DUPLICATE" in refused.text


def test_the_cap_on_triggers_per_workspace_holds(auth_client, make_workspace):
    """The trigger past the cap conflicts."""
    upstream = make_workspace("network")
    for index in range(MAX_RUN_TRIGGERS_PER_WORKSPACE):
        assert _trigger(auth_client, upstream, make_workspace(f"app-{index}")).status_code == 201

    refused = _trigger(auth_client, upstream, make_workspace("one-too-many"))

    assert refused.status_code == 409
    assert "RUN_TRIGGER_LIMIT" in refused.text


@pytest.mark.parametrize(
    "body",
    [
        {"watched_outputs": []},
        {"watched_outputs": ["not a name"]},
        {"watched_outputs": ["ok"], "extra": True},
        {"downstream_workspace_id": "not-a-workspace"},
    ],
)
def test_a_malformed_body_is_refused(auth_client, make_workspace, body):
    """An empty or invalid output list, an unknown field or a malformed id fails validation."""
    upstream, downstream = make_workspace("network"), make_workspace("app")

    response = auth_client.post(
        f"{BASE}/{upstream['workspace_id']}/run-triggers",
        json={"downstream_workspace_id": downstream["workspace_id"]} | body,
    )

    assert response.status_code == 422


def test_a_stale_login_reads_but_cannot_change_triggers(app, auth_client, make_workspace):
    """Changing a trigger needs a fresh login, like every other step-up write."""
    upstream, downstream = make_workspace("network"), make_workspace("app")
    seed_user("user-trigger")
    stale = TestClient(
        app,
        headers=person_headers(user_id="user-trigger", scopes=ALL_SCOPES, auth_age=STEP_UP_MAX_AGE_SECONDS + 60),
    )

    with stale:
        assert stale.get(f"{BASE}/{upstream['workspace_id']}/run-triggers").status_code == 200
        refused = _trigger(stale, upstream, downstream)

    assert refused.status_code in {401, 403}
    assert auth_client.get(f"{BASE}/{upstream['workspace_id']}/run-triggers").json()["items"] == []


def test_creating_a_trigger_needs_runs_write(scoped_client, auth_client, make_workspace):
    """A trigger starts runs, so a key that cannot start runs cannot create one, though it may delete one."""
    upstream, downstream = make_workspace("network"), make_workspace("app")
    limited = scoped_client("workspaces:read", "workspaces:write")

    with limited:
        refused = _trigger(limited, upstream, downstream)
        created = _trigger(auth_client, upstream, downstream).json()
        deleted = limited.delete(f"{BASE}/{upstream['workspace_id']}/run-triggers/{created['trigger_id']}")

    assert refused.status_code == 403
    assert deleted.status_code == 204
