"""Runs whose one dispatch was lost: the races that lose it, and the sweep that recovers it."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from webbpulse.pagination import PageResult

from app.common.composition.settings import Settings
from app.common.db.tables import RUNS, RUNS_BY_WORKSPACE_INDEX, local_table_name
from app.domains.runs import dispatch_sweep
from app.domains.runs import service as runs_service
from tests.conftest import ENVIRONMENT, REGION

LATER = timedelta(minutes=30)


class StaleIndexRepository:
    """A runs repository whose `by_workspace` index still shows an earlier snapshot."""

    def __init__(self, inner: Any, snapshot: list[dict[str, Any]]) -> None:
        self._inner = inner
        self._snapshot = snapshot

    def query_pages(self, *args: Any, **kwargs: Any) -> Any:
        """Answer the snapshot for the workspace index, and the real pages for any other."""
        if kwargs.get("index_name") != RUNS_BY_WORKSPACE_INDEX:
            return self._inner.query_pages(*args, **kwargs)
        rows = self._snapshot if kwargs.get("ascending", True) else self._snapshot[::-1]
        return lambda _cursor: PageResult(items=[dict(row) for row in rows], next_cursor=None)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _table() -> Any:
    """The raw runs table, around the service."""
    return boto3.resource("dynamodb", region_name=REGION).Table(local_table_name(RUNS, ENVIRONMENT))


def _throttled(*_args: Any, **_kwargs: Any) -> Any:
    """Raise as a throttled `StartExecution` does."""
    raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}}, "StartExecution")


def _sweep(settings: Settings) -> dispatch_sweep.DispatchSweepResult:
    """Sweep as if `LATER` had passed since the runs were created."""
    return dispatch_sweep.sweep(settings=settings, now=datetime.now(UTC) + LATER)


@pytest.fixture
def create(request, workspace, uploaded_config_version) -> Callable[..., dict[str, Any]]:
    """Creates one run on the workspace through the service, with a real state machine behind it."""
    request.getfixturevalue("state_machine")

    def _create(*, plan_only: bool = False) -> dict[str, Any]:
        """Create a run that can apply unless told otherwise."""
        return runs_service.create_run(
            {
                "workspace_id": workspace["workspace_id"],
                "config_version_id": uploaded_config_version["config_version_id"],
                "plan_only": plan_only,
                "message": "A run.",
            },
            actor=None,
        )

    return _create


@pytest.fixture
def orphan(create, monkeypatch) -> dict[str, Any]:
    """An applying run whose create stored it and then failed to start it."""
    with monkeypatch.context() as patched:
        patched.setattr(runs_service, "prune_semaphore", _throttled)
        with pytest.raises(ClientError):
            create()
    (row,) = [item for item in _table().scan()["Items"] if item.get("status") == "pending"]
    return row


def test_a_run_queued_behind_one_that_just_ended_starts_itself(create, monkeypatch):
    """The blocker ending between the check and the put no longer strands the new run."""
    first = create()
    original = runs_service.active_run

    def ends_after_the_check(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
        """Find the blocker, then end it before the caller stores its run."""
        blocking = original(*args, **kwargs)
        monkeypatch.setattr(runs_service, "active_run", original)
        runs_service.finish_run(first["run_id"], "applied")
        return blocking

    monkeypatch.setattr(runs_service, "active_run", ends_after_the_check)
    second = create()

    assert second["status"] == "planning"
    assert "queued_behind" not in second


def test_a_promotion_ignores_a_stale_index(create, monkeypatch, workspace):
    """An index still showing the ended run as executing does not skip the promotion."""
    first = create()
    second = create()
    assert second["queued_behind"] == first["run_id"]
    snapshot = _table().query(
        IndexName=RUNS_BY_WORKSPACE_INDEX,
        KeyConditionExpression=Key("workspace_id").eq(workspace["workspace_id"]),
    )["Items"]
    original = runs_service._runs
    monkeypatch.setattr(runs_service, "_runs", lambda settings: StaleIndexRepository(original(settings), snapshot))

    runs_service.finish_run(first["run_id"], "applied")

    assert runs_service.get_run(second["run_id"], consistent=True)["status"] == "planning"


def test_a_cancel_during_the_start_stands(create, monkeypatch):
    """A run cancelled while its execution starts stays cancelled and its execution is stopped."""
    first = create()
    second = create()
    original = runs_service.prune_semaphore

    def cancelled_meanwhile(**kwargs: Any) -> None:
        """Cancel the run after the start read it as pending."""
        original(**kwargs)
        monkeypatch.setattr(runs_service, "prune_semaphore", original)
        runs_service.cancel_run(second["run_id"])

    _table().update_item(
        Key={"run_id": first["run_id"]},
        UpdateExpression="SET #status = :status",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":status": "applied"},
    )
    monkeypatch.setattr(runs_service, "prune_semaphore", cancelled_meanwhile)
    started = runs_service.start_run(second["run_id"])

    assert started["status"] == "cancelled"
    client = boto3.client("stepfunctions", region_name=REGION)
    arn = first["execution_arn"].replace(first["run_id"], second["run_id"])
    assert client.describe_execution(executionArn=arn)["status"] == "ABORTED"


def test_a_run_that_already_ended_never_starts(create):
    """Starting a cancelled run leaves it cancelled."""
    create()
    second = create()
    runs_service.cancel_run(second["run_id"])

    assert runs_service.start_run(second["run_id"])["status"] == "cancelled"


def test_the_sweep_starts_a_run_its_create_never_started(orphan, settings, caplog):
    """An undispatched run is started, logged for the alarm, and not found again."""
    with caplog.at_level(logging.WARNING, logger=dispatch_sweep.__name__):
        result = _sweep(settings)

    assert result == {"found": 1, "waiting": 0, "started": 1, "errored": 0, "failed": 0}
    assert runs_service.get_run(orphan["run_id"], consistent=True)["status"] == "planning"
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == dispatch_sweep.STUCK_EVENT]
    assert getattr(record, "run_id", "") == orphan["run_id"]
    assert getattr(record, "outcome", "") == "started"
    assert _sweep(settings)["found"] == 0


@pytest.mark.usefixtures("orphan")
def test_the_sweep_leaves_a_fresh_run_alone(settings):
    """A run pending for less than the threshold is not looked at."""
    result = dispatch_sweep.sweep(settings=settings, now=datetime.now(UTC))

    assert result == {"found": 0, "waiting": 0, "started": 0, "errored": 0, "failed": 0}


def test_the_sweep_leaves_a_queued_run_waiting(create, settings, caplog):
    """A run behind an executing one keeps waiting and raises no alarm, however long it waits."""
    first = create()
    second = create()

    with caplog.at_level(logging.WARNING, logger=dispatch_sweep.__name__):
        result = _sweep(settings)

    assert result == {"found": 0, "waiting": 1, "started": 0, "errored": 0, "failed": 0}
    waiting = runs_service.get_run(second["run_id"], consistent=True)
    assert (waiting["status"], waiting["queued_behind"]) == ("pending", first["run_id"])
    assert not [r for r in caplog.records if getattr(r, "event", "") == dispatch_sweep.STUCK_EVENT]


def test_the_sweep_starts_only_the_oldest_of_a_stranded_queue(create, orphan, settings):
    """A run queued behind an undispatched one waits for it once the sweep starts it."""
    behind = create()
    assert behind["queued_behind"] == orphan["run_id"]

    result = _sweep(settings)

    assert (result["started"], result["waiting"]) == (1, 1)
    assert runs_service.get_run(orphan["run_id"], consistent=True)["status"] == "planning"
    assert runs_service.get_run(behind["run_id"], consistent=True)["status"] == "pending"


def test_the_sweep_leaves_a_promotion_in_progress_alone(create, settings, monkeypatch):
    """A run whose blocker ended moments ago is left to that ending, then picked up later."""
    first = create()
    second = create()
    with monkeypatch.context() as patched:
        patched.setattr(runs_service, "_promote_queue", lambda *_args, **_kwargs: None)
        runs_service.finish_run(first["run_id"], "applied")
    _table().update_item(
        Key={"run_id": second["run_id"]},
        UpdateExpression="SET created_at = :created",
        ExpressionAttributeValues={":created": "2026-01-01T00:00:00Z"},
    )

    assert dispatch_sweep.sweep(settings=settings, now=datetime.now(UTC))["waiting"] == 1
    assert _sweep(settings)["started"] == 1


def test_the_sweep_fails_a_run_it_can_never_start(orphan, create, settings, monkeypatch):
    """Repeated failures mark the run errored, which frees the run queued behind it."""
    behind = create()
    original = runs_service.start_run

    def start(run_id: str, **kwargs: Any) -> dict[str, Any]:
        """Refuse the orphan and start anything else."""
        return _throttled() if run_id == orphan["run_id"] else original(run_id, **kwargs)

    monkeypatch.setattr(runs_service, "start_run", start)
    for _ in range(dispatch_sweep.MAX_ATTEMPTS - 1):
        assert _sweep(settings)["failed"] == 1
        assert runs_service.get_run(orphan["run_id"], consistent=True)["status"] == "pending"

    assert _sweep(settings)["errored"] == 1
    failed = runs_service.get_run(orphan["run_id"], consistent=True)
    assert (failed["status"], failed["error"]) == ("errored", dispatch_sweep.UNDISPATCHED_MESSAGE)
    assert "dispatch_attempts" not in runs_service.render_run(failed)
    assert runs_service.get_run(behind["run_id"], consistent=True)["status"] == "planning"


def test_the_sweep_fails_a_run_whose_execution_closed_at_once(orphan, settings, monkeypatch):
    """An execution name that is already used up is not retried."""

    def closed(*_args: Any, **_kwargs: Any) -> Any:
        """Raise as a start does once the run's execution has closed."""
        raise ClientError({"Error": {"Code": "ExecutionAlreadyExists", "Message": "exists"}}, "StartExecution")

    monkeypatch.setattr(runs_service, "start_run", closed)

    assert _sweep(settings)["errored"] == 1
    assert runs_service.get_run(orphan["run_id"], consistent=True)["status"] == "errored"


def test_a_stuck_plan_respects_the_speculative_cap(create, auth_client, workspace, settings, monkeypatch):
    """A stranded plan waits while the cap is full and starts once a slot is free."""
    workspace_id = workspace["workspace_id"]
    response = auth_client.patch(f"/api/v1/workspaces/{workspace_id}", json={"max_concurrent_speculative_plans": 1})
    assert response.status_code == 200, response.text
    first = create(plan_only=True)
    second = create(plan_only=True)
    assert second["status"] == "pending"

    assert _sweep(settings)["waiting"] == 1
    with monkeypatch.context() as patched:
        patched.setattr(runs_service, "_promote_queue", lambda *_args, **_kwargs: None)
        runs_service.finish_run(first["run_id"], "planned_and_finished")

    assert _sweep(settings)["started"] == 1
    assert runs_service.speculative_slot_holders(workspace_id) == {second["run_id"]}
