"""The per workspace speculative plan cap, and stopping a cancelled plan's runner task."""

from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from app.common.composition import settings as settings_module
from app.common.db.tables import RUNS, local_table_name
from app.domains.runs import service as runs_service
from tests.conftest import ENVIRONMENT, REGION, WORKSPACE_PAYLOAD

BASE = "/api/v1/runs"
CLUSTER_ARN = "arn:aws:ecs:us-west-2:123456789012:cluster/webbpulse-terraform-test-runner"
TASK_ID = "0123456789abcdef0123456789abcdef"


def plan_body(workspace_id: str, config_version_id: str) -> dict[str, Any]:
    """A create body for one plan only run."""
    return {
        "workspace_id": workspace_id,
        "config_version_id": config_version_id,
        "plan_only": True,
        "message": "A speculative plan.",
    }


def apply_body(workspace_id: str, config_version_id: str) -> dict[str, Any]:
    """A create body for one run that can apply."""
    return {
        "workspace_id": workspace_id,
        "config_version_id": config_version_id,
        "plan_only": False,
        "message": "An applying run.",
    }


def set_cap(auth_client, workspace_id: str, cap: int | None) -> dict[str, Any]:
    """Set or clear the workspace's speculative plan cap through the API."""
    response = auth_client.patch(f"/api/v1/workspaces/{workspace_id}", json={"max_concurrent_speculative_plans": cap})
    assert response.status_code == 200, response.text
    return response.json()


def write_run(run_id: str, attribute: str, value: str) -> None:
    """Set one attribute on the raw run row, around the service, as another writer would."""
    table = boto3.resource("dynamodb", region_name=REGION).Table(local_table_name(RUNS, ENVIRONMENT))
    table.update_item(
        Key={"run_id": run_id},
        UpdateExpression="SET #attribute = :value",
        ExpressionAttributeNames={"#attribute": attribute},
        ExpressionAttributeValues={":value": value},
    )


def status_of(auth_client, run_id: str) -> str:
    """The run's status as the API reports it."""
    return str(auth_client.get(f"{BASE}/{run_id}").json()["status"])


@pytest.fixture
def ids(workspace, uploaded_config_version) -> tuple[str, str]:
    """The workspace id and an uploaded config version id on it."""
    return workspace["workspace_id"], uploaded_config_version["config_version_id"]


def test_the_cap_is_unset_by_default(workspace):
    """A new workspace has no speculative plan cap."""
    assert workspace["max_concurrent_speculative_plans"] is None


def test_the_cap_can_be_set_on_create(auth_client):
    """A workspace created with a cap reads it back."""
    response = auth_client.post(
        "/api/v1/workspaces",
        json=WORKSPACE_PAYLOAD | {"name": "capped", "max_concurrent_speculative_plans": 2},
    )

    assert response.status_code == 201, response.text
    assert response.json()["max_concurrent_speculative_plans"] == 2


def test_the_cap_is_set_and_cleared_through_the_api(auth_client, workspace):
    """A PATCH sets the cap and an explicit null removes it."""
    workspace_id = workspace["workspace_id"]

    assert set_cap(auth_client, workspace_id, 1)["max_concurrent_speculative_plans"] == 1
    assert set_cap(auth_client, workspace_id, None)["max_concurrent_speculative_plans"] is None


@pytest.mark.parametrize("cap", [0, -1, 51])
def test_a_cap_out_of_range_is_refused(auth_client, workspace, cap):
    """A cap below one or above the limit is a 422."""
    response = auth_client.patch(
        f"/api/v1/workspaces/{workspace['workspace_id']}", json={"max_concurrent_speculative_plans": cap}
    )

    assert response.status_code == 422


@pytest.mark.usefixtures("state_machine")
def test_uncapped_plans_run_in_parallel(auth_client, ids):
    """Without a cap every plan only run starts at once."""
    plans = [auth_client.post(BASE, json=plan_body(*ids)).json() for _ in range(3)]

    assert [plan["status"] for plan in plans] == ["planning"] * 3


@pytest.mark.usefixtures("state_machine")
def test_a_plan_past_the_cap_queues_and_starts_when_a_slot_frees(auth_client, ids):
    """With a cap of one a second plan waits behind the first and starts when it ends."""
    set_cap(auth_client, ids[0], 1)
    first = auth_client.post(BASE, json=plan_body(*ids)).json()
    second = auth_client.post(BASE, json=plan_body(*ids)).json()

    assert first["status"] == "planning"
    assert second["status"] == "pending"
    assert second["queued_behind"] == first["run_id"]

    runs_service.finish_run(first["run_id"], "planned_and_finished")

    promoted = auth_client.get(f"{BASE}/{second['run_id']}").json()
    assert promoted["status"] == "planning"
    assert promoted["queued_behind"] is None


@pytest.mark.usefixtures("state_machine")
def test_the_speculative_queue_is_fifo_and_never_runs_past_the_cap(auth_client, ids):
    """Each ending starts only the oldest queued plan, so at most the cap execute."""
    set_cap(auth_client, ids[0], 2)
    plans = [auth_client.post(BASE, json=plan_body(*ids)).json() for _ in range(4)]

    assert [plan["status"] for plan in plans] == ["planning", "planning", "pending", "pending"]

    runs_service.finish_run(plans[0]["run_id"], "planned_and_finished")

    assert [status_of(auth_client, plan["run_id"]) for plan in plans[1:]] == ["planning", "planning", "pending"]


@pytest.mark.usefixtures("state_machine")
def test_cancelling_the_running_plan_starts_the_queued_one(auth_client, ids):
    """A cancel frees the slot like any other ending."""
    set_cap(auth_client, ids[0], 1)
    first = auth_client.post(BASE, json=plan_body(*ids)).json()
    second = auth_client.post(BASE, json=plan_body(*ids)).json()

    runs_service.cancel_run(first["run_id"])

    assert status_of(auth_client, first["run_id"]) == "cancelled"
    assert status_of(auth_client, second["run_id"]) == "planning"


@pytest.mark.usefixtures("state_machine")
def test_cancelling_a_queued_plan_starts_nothing_past_the_cap(auth_client, ids):
    """A queued plan holds no slot, so cancelling it leaves the running plan alone and starts no other."""
    set_cap(auth_client, ids[0], 1)
    first = auth_client.post(BASE, json=plan_body(*ids)).json()
    second = auth_client.post(BASE, json=plan_body(*ids)).json()
    third = auth_client.post(BASE, json=plan_body(*ids)).json()

    runs_service.cancel_run(second["run_id"])

    assert status_of(auth_client, first["run_id"]) == "planning"
    assert status_of(auth_client, third["run_id"]) == "pending"


@pytest.mark.usefixtures("state_machine")
def test_applies_never_wait_behind_capped_plans(auth_client, ids):
    """An applying run starts while the speculative queue is full and stays serial on its own."""
    set_cap(auth_client, ids[0], 1)
    auth_client.post(BASE, json=plan_body(*ids))
    queued_plan = auth_client.post(BASE, json=plan_body(*ids)).json()
    applying = auth_client.post(BASE, json=apply_body(*ids)).json()
    second_applying = auth_client.post(BASE, json=apply_body(*ids)).json()

    assert queued_plan["status"] == "pending"
    assert applying["status"] == "planning"
    assert applying["queued_behind"] is None
    assert second_applying["status"] == "pending"
    assert second_applying["queued_behind"] == applying["run_id"]

    runs_service.finish_run(applying["run_id"], "applied")

    assert status_of(auth_client, second_applying["run_id"]) == "planning"
    assert status_of(auth_client, queued_plan["run_id"]) == "pending"


@pytest.mark.usefixtures("state_machine")
def test_removing_the_cap_starts_every_queued_plan_on_the_next_ending(auth_client, ids):
    """A cap cleared while plans wait lets the next ending start all of them."""
    set_cap(auth_client, ids[0], 1)
    plans = [auth_client.post(BASE, json=plan_body(*ids)).json() for _ in range(3)]
    set_cap(auth_client, ids[0], None)

    runs_service.finish_run(plans[0]["run_id"], "planned_and_finished")

    assert [status_of(auth_client, plan["run_id"]) for plan in plans[1:]] == ["planning", "planning"]


@pytest.mark.usefixtures("state_machine")
def test_a_leaked_slot_heals_on_the_next_create(auth_client, ids):
    """A holder whose run ended without releasing its slot is pruned before the next plan asks."""
    set_cap(auth_client, ids[0], 1)
    first = auth_client.post(BASE, json=plan_body(*ids)).json()
    write_run(first["run_id"], "status", "errored")

    second = auth_client.post(BASE, json=plan_body(*ids)).json()

    assert second["status"] == "planning"


def test_the_slot_row_is_never_read_as_a_run(workspace):
    """Asking for a workspace's slot row by id is a not found, not a run."""
    with pytest.raises(runs_service.RunNotFoundError):
        runs_service.get_run(runs_service.speculative_slots_key(workspace["workspace_id"]))


class _Ecs:
    """A stubbed ECS client recording `stop_task` calls."""

    def __init__(self, error: ClientError | None = None) -> None:
        """Record calls, raising `error` from each one when given."""
        self.calls: list[dict[str, Any]] = []
        self.error = error

    def stop_task(self, **kwargs: Any) -> dict[str, Any]:
        """Record the call and answer as ECS does."""
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"task": {}}


@pytest.fixture
def cluster(monkeypatch):
    """The runner cluster a cancel stops tasks on."""
    monkeypatch.setenv("RUNNER_CLUSTER_ARN", CLUSTER_ARN)
    settings_module.reset_settings_cache()
    yield CLUSTER_ARN
    settings_module.reset_settings_cache()


@pytest.fixture
def ecs(monkeypatch) -> _Ecs:
    """A stubbed ECS client in place of the runs service's."""
    fake = _Ecs()
    monkeypatch.setattr(runs_service, "_ecs", lambda *_args, **_kwargs: fake)
    return fake


def record_task(run_id: str) -> None:
    """Record a runner task on the run, as the token exchange does."""
    write_run(run_id, runs_service.RUNNER_TASK_ATTRIBUTE, TASK_ID)


@pytest.mark.usefixtures("cluster")
def test_cancelling_a_planning_run_stops_its_execution_and_runner_task(created_run, ecs, state_machine):
    """A cancel during the plan stops the Step Functions execution and the Fargate task."""
    record_task(created_run["run_id"])

    runs_service.cancel_run(created_run["run_id"])

    execution = boto3.client("stepfunctions", region_name=REGION).describe_execution(
        executionArn=created_run["execution_arn"]
    )
    assert state_machine
    assert execution["status"] == "ABORTED"
    assert len(ecs.calls) == 1
    assert ecs.calls[0]["cluster"] == CLUSTER_ARN
    assert ecs.calls[0]["task"] == TASK_ID
    assert runs_service.get_run(created_run["run_id"])["status"] == "cancelled"


@pytest.mark.usefixtures("cluster")
def test_cancelling_an_applying_run_leaves_its_task_to_finish(created_run, ecs):
    """An apply is never killed part way through its write."""
    record_task(created_run["run_id"])
    write_run(created_run["run_id"], "status", "applying")

    runs_service.cancel_run(created_run["run_id"])

    assert ecs.calls == []


@pytest.mark.usefixtures("cluster")
def test_a_plan_with_no_exchanged_task_stops_no_task(created_run, ecs):
    """A runner that never exchanged has no task id, so only the execution is stopped."""
    runs_service.cancel_run(created_run["run_id"])

    assert ecs.calls == []
    assert runs_service.get_run(created_run["run_id"])["status"] == "cancelled"


@pytest.mark.usefixtures("cluster")
def test_a_task_that_cannot_be_stopped_does_not_fail_the_cancel(created_run, monkeypatch):
    """ECS refusing the stop is logged, and the run still reads cancelled."""
    fake = _Ecs(ClientError({"Error": {"Code": "InvalidParameterException", "Message": "gone"}}, "StopTask"))
    monkeypatch.setattr(runs_service, "_ecs", lambda *_args, **_kwargs: fake)
    record_task(created_run["run_id"])

    cancelled = runs_service.cancel_run(created_run["run_id"])

    assert len(fake.calls) == 1
    assert cancelled["status"] == "cancelled"
