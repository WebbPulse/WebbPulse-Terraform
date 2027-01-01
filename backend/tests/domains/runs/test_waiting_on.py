"""What a pending run is waiting on, as `GET /runs/{run_id}` reports it."""

from collections.abc import Mapping
from typing import Any

import boto3
import pytest

from app.common.db.tables import RUNS, local_table_name
from app.domains.runs import service as runs_service
from app.domains.runs.waiting import waiting_on
from tests.conftest import ENVIRONMENT, REGION

BASE = "/api/v1/runs"


def run_body(workspace_id: str, config_version_id: str, *, plan_only: bool = False) -> dict[str, Any]:
    """A create body for one run."""
    return {
        "workspace_id": workspace_id,
        "config_version_id": config_version_id,
        "plan_only": plan_only,
        "message": "A run.",
    }


def remove_attribute(run_id: str, attribute: str) -> None:
    """Drop one attribute from the raw run row, as a lost dispatch would leave it."""
    table = boto3.resource("dynamodb", region_name=REGION).Table(local_table_name(RUNS, ENVIRONMENT))
    table.update_item(
        Key={"run_id": run_id},
        UpdateExpression="REMOVE #attribute",
        ExpressionAttributeNames={"#attribute": attribute},
    )


def no_runs(run_id: str) -> Mapping[str, Any]:
    """A run reader that finds nothing."""
    raise runs_service.RunNotFoundError(run_id)


@pytest.mark.usefixtures("state_machine")
def test_a_queued_run_names_the_run_ahead_and_its_status(auth_client, workspace, uploaded_config_version, created_run):
    """A run queued behind an applying run says which run that is and what it is doing."""
    queued = auth_client.post(
        BASE, json=run_body(workspace["workspace_id"], uploaded_config_version["config_version_id"])
    ).json()

    body = auth_client.get(f"{BASE}/{queued['run_id']}").json()

    assert body["status"] == "pending"
    assert body["waiting_on"] == {
        "kind": "run",
        "run_id": created_run["run_id"],
        "run_status": "planning",
        "reason": f"Queued behind {created_run['run_id']}, which is planning.",
    }


@pytest.mark.usefixtures("state_machine")
def test_a_started_run_waits_on_nothing(auth_client, created_run):
    """A run past `pending` carries no `waiting_on`."""
    body = auth_client.get(f"{BASE}/{created_run['run_id']}").json()

    assert body["status"] == "planning"
    assert body["waiting_on"] is None


@pytest.mark.usefixtures("state_machine")
def test_a_promoted_run_stops_waiting(auth_client, workspace, uploaded_config_version, created_run):
    """Once the run ahead finishes and the queued run starts, `waiting_on` clears."""
    queued = auth_client.post(
        BASE, json=run_body(workspace["workspace_id"], uploaded_config_version["config_version_id"])
    ).json()

    runs_service.finish_run(created_run["run_id"], "applied")

    assert auth_client.get(f"{BASE}/{queued['run_id']}").json()["waiting_on"] is None


@pytest.mark.usefixtures("state_machine")
def test_a_plan_past_the_cap_waits_on_a_slot_or_the_plan_holding_it(auth_client, workspace, uploaded_config_version):
    """A plan past its workspace's speculative cap names the plan that holds the slot."""
    workspace_id = workspace["workspace_id"]
    response = auth_client.patch(f"/api/v1/workspaces/{workspace_id}", json={"max_concurrent_speculative_plans": 1})
    assert response.status_code == 200, response.text
    config_version_id = uploaded_config_version["config_version_id"]
    first = auth_client.post(BASE, json=run_body(workspace_id, config_version_id, plan_only=True)).json()
    second = auth_client.post(BASE, json=run_body(workspace_id, config_version_id, plan_only=True)).json()

    waiting = auth_client.get(f"{BASE}/{second['run_id']}").json()["waiting_on"]

    assert waiting["kind"] == "run"
    assert waiting["run_id"] == first["run_id"]
    assert waiting["run_status"] == "planning"


@pytest.mark.usefixtures("state_machine")
def test_a_lost_dispatch_says_nothing_started_it(auth_client, workspace, uploaded_config_version, created_run):
    """A pending run with no run ahead and no execution reads as not dispatched."""
    queued = auth_client.post(
        BASE, json=run_body(workspace["workspace_id"], uploaded_config_version["config_version_id"])
    ).json()
    remove_attribute(queued["run_id"], "queued_behind")

    waiting = auth_client.get(f"{BASE}/{queued['run_id']}").json()["waiting_on"]

    assert waiting["kind"] == "dispatch"
    assert waiting["run_id"] is None
    assert "has not dispatched" in waiting["reason"]
    assert created_run["run_id"] not in waiting["reason"]


def test_a_speculative_slot_key_reads_as_waiting_for_a_slot():
    """A run queued behind the slot row itself waits for any plan slot to free."""
    run = {"status": "pending", "queued_behind": f"{runs_service.SPECULATIVE_SLOTS_PREFIX}ws-1"}

    reason = waiting_on(run, no_runs)

    assert reason is not None
    assert reason.kind == "speculative_slots"
    assert reason.run_id is None


def test_a_started_execution_that_has_not_picked_up_reads_as_starting():
    """A pending run that already has an execution is waiting on that execution."""
    reason = waiting_on({"status": "pending", "execution_arn": "arn:aws:states:execution"}, no_runs)

    assert reason is not None
    assert reason.kind == "start"


def test_a_run_ahead_that_is_gone_is_named_without_a_status():
    """A blocker whose row no longer exists is still named, with no status."""
    reason = waiting_on({"status": "pending", "queued_behind": "run-gone"}, no_runs)

    assert reason is not None
    assert (reason.kind, reason.run_id, reason.run_status) == ("run", "run-gone", None)
    assert "no longer exists" in reason.reason


@pytest.mark.parametrize("status", ["planning", "applied", "errored", "cancelled"])
def test_only_pending_runs_wait(status):
    """Every status but `pending` waits on nothing."""
    assert waiting_on({"status": status, "queued_behind": "run-ahead"}, no_runs) is None


def test_a_run_ahead_without_its_token_reads_as_planning():
    """The blocker is named with the status the API answers for it, not the stored `planned`."""
    waiting = waiting_on({"status": "pending", "queued_behind": "run-ahead"}, lambda _run_id: {"status": "planned"})
    assert waiting is not None
    assert waiting.run_status == "planning"
