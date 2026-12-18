"""The speculative lane: one pull request plan at a time per workspace, claimed by conditional write."""

import pytest

from app.domains.runs import service as runs_service

BASE = "/api/v1/runs"


def pull_request_plan(workspace_id: str, config_version_id: str, settings) -> dict:
    """Create a pull request plan through the service, as ingest does."""
    return runs_service.create_run(
        {"workspace_id": workspace_id, "config_version_id": config_version_id, "plan_only": True},
        actor=None,
        source=runs_service.PULL_REQUEST_SOURCE,
        settings=settings,
    )


def test_a_free_lane_is_claimed(settings, created_run):
    """The first claimer gets the lane and is recorded as its holder."""
    workspace_id = created_run["workspace_id"]
    assert runs_service.claim_speculative_lane(workspace_id, created_run["run_id"], settings=settings) is None
    assert runs_service.speculative_lane_holder(workspace_id, settings=settings) == created_run["run_id"]


def test_claiming_a_lane_already_held_is_a_no_op(settings, created_run):
    """A holder claiming again keeps the lane, so a retried start is safe."""
    workspace_id = created_run["workspace_id"]
    runs_service.claim_speculative_lane(workspace_id, created_run["run_id"], settings=settings)
    assert runs_service.claim_speculative_lane(workspace_id, created_run["run_id"], settings=settings) is None


def test_a_live_holder_keeps_the_lane(settings, created_run):
    """Another run is told who holds the lane and does not take it."""
    workspace_id = created_run["workspace_id"]
    runs_service.claim_speculative_lane(workspace_id, created_run["run_id"], settings=settings)
    assert runs_service.claim_speculative_lane(workspace_id, "run-other", settings=settings) == created_run["run_id"]
    assert runs_service.speculative_lane_holder(workspace_id, settings=settings) == created_run["run_id"]


def test_a_finished_holder_is_replaced(settings, created_run):
    """A holder whose run ended without releasing cannot keep the lane."""
    workspace_id = created_run["workspace_id"]
    runs_service.claim_speculative_lane(workspace_id, created_run["run_id"], settings=settings)
    runs_service.finish_run(created_run["run_id"], "errored", settings=settings)
    assert runs_service.claim_speculative_lane(workspace_id, "run-next", settings=settings) is None
    assert runs_service.speculative_lane_holder(workspace_id, settings=settings) == "run-next"


def test_a_vanished_holder_is_replaced(settings, workspace):
    """A holder naming no stored run frees the lane for the next claimer."""
    workspace_id = workspace["workspace_id"]
    runs_service.claim_speculative_lane(workspace_id, "run-gone", settings=settings)
    assert runs_service.claim_speculative_lane(workspace_id, "run-next", settings=settings) is None
    assert runs_service.speculative_lane_holder(workspace_id, settings=settings) == "run-next"


def test_only_the_holder_releases_the_lane(settings, workspace):
    """A run that does not hold the lane leaves it held, and the holder frees it."""
    workspace_id = workspace["workspace_id"]
    runs_service.claim_speculative_lane(workspace_id, "run-holder", settings=settings)
    assert runs_service.release_speculative_lane(workspace_id, "run-other", settings=settings) is False
    assert runs_service.speculative_lane_holder(workspace_id, settings=settings) == "run-holder"
    assert runs_service.release_speculative_lane(workspace_id, "run-holder", settings=settings) is True
    assert runs_service.speculative_lane_holder(workspace_id, settings=settings) is None


@pytest.mark.usefixtures("state_machine")
def test_a_pull_request_plan_queues_behind_the_running_one(settings, workspace, uploaded_config_version):
    """The second pull request plan on a workspace waits for the first to end."""
    workspace_id = workspace["workspace_id"]
    config_version_id = uploaded_config_version["config_version_id"]
    first = pull_request_plan(workspace_id, config_version_id, settings)
    second = pull_request_plan(workspace_id, config_version_id, settings)
    assert first["status"] == "planning"
    assert second["status"] == "pending"
    assert second["queued_behind"] == first["run_id"]

    runs_service.finish_run(first["run_id"], "planned_and_finished", settings=settings)

    promoted = runs_service.get_run(second["run_id"], settings=settings)
    assert promoted["status"] == "planning"
    assert not promoted.get("queued_behind")
    assert runs_service.speculative_lane_holder(workspace_id, settings=settings) == second["run_id"]


@pytest.mark.usefixtures("state_machine")
def test_cancelling_the_running_plan_starts_the_next(settings, workspace, uploaded_config_version):
    """A cancel releases the lane at once rather than waiting for the execution to wind down."""
    workspace_id = workspace["workspace_id"]
    config_version_id = uploaded_config_version["config_version_id"]
    first = pull_request_plan(workspace_id, config_version_id, settings)
    second = pull_request_plan(workspace_id, config_version_id, settings)

    runs_service.cancel_run(first["run_id"], settings=settings)

    assert runs_service.get_run(second["run_id"], settings=settings)["status"] == "planning"


@pytest.mark.usefixtures("state_machine")
def test_a_cancelled_waiting_plan_is_never_started(settings, workspace, uploaded_config_version):
    """Entering the lane leaves a plan that ended while it waited exactly as it is."""
    workspace_id = workspace["workspace_id"]
    config_version_id = uploaded_config_version["config_version_id"]
    first = pull_request_plan(workspace_id, config_version_id, settings)
    second = pull_request_plan(workspace_id, config_version_id, settings)
    runs_service.cancel_run(second["run_id"], settings=settings)
    runs_service.release_speculative_lane(workspace_id, first["run_id"], settings=settings)

    entered = runs_service.enter_speculative_lane(second["run_id"], settings=settings)

    assert entered["status"] == "cancelled"
    assert not entered.get("execution_arn")
    assert runs_service.speculative_lane_holder(workspace_id, settings=settings) is None


@pytest.mark.usefixtures("state_machine")
def test_api_plans_stay_outside_the_lane(auth_client, settings, workspace, uploaded_config_version):
    """A plan from the CLI or the API starts at once beside a running pull request plan."""
    workspace_id = workspace["workspace_id"]
    config_version_id = uploaded_config_version["config_version_id"]
    pull_request_plan(workspace_id, config_version_id, settings)
    response = auth_client.post(
        BASE,
        json={"workspace_id": workspace_id, "config_version_id": config_version_id, "plan_only": True},
    )
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "planning"
    assert response.json()["queued_behind"] is None


@pytest.mark.usefixtures("state_machine")
def test_the_lane_row_is_never_listed_as_a_run(settings, workspace, uploaded_config_version):
    """The lane row lives in the runs table but no listing returns it."""
    workspace_id = workspace["workspace_id"]
    plan = pull_request_plan(workspace_id, uploaded_config_version["config_version_id"], settings)
    listed = runs_service.list_runs(workspace_id, settings=settings)
    assert [run["run_id"] for run in listed] == [plan["run_id"]]
