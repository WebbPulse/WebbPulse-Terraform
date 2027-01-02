"""The drift results consumer: a check's plan read into a result, and the notifications a change fires."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer

from app.common.db import repositories
from app.common.notifications import delivery, sender, store
from app.common.workspaces import drift
from app.domains.runs import service as runs_service
from app.domains.runs.consumers import dispatch
from app.domains.runs.consumers import drift as consumer
from tests.conftest import ARTIFACTS_BUCKET, REGION, TABLE_PREFIX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from app.common.composition.settings import Settings
    from app.common.notifications.payloads import Notification

WORKSPACE_ID = "ws-01ARZ3NDEKTSV4RRFFQ69G5FAV"
RUN_ID = "run-01ARZ3NDEKTSV4RRFFQ69G5FAW"
PREVIOUS_RUN_ID = "run-01ARZ3NDEKTSV4RRFFQ69G5FAX"
TRIGGERS = ["run:completed", "run:errored", "assessment:drifted", "assessment:failed"]


def _result(**overrides: Any) -> drift.DriftResult:
    """An earlier check's result, clean unless told otherwise."""
    result = drift.DriftResult(
        run_id=PREVIOUS_RUN_ID,
        succeeded=True,
        drifted=False,
        resources_drifted=0,
        error=None,
        checked_at="2026-12-26T10:00:00Z",
    )
    result.update(overrides)  # type: ignore[typeddict-item]
    return result


DRIFTED = _result(drifted=True, resources_drifted=2)
FAILED = _result(succeeded=False, error="The check's run ended errored.")


def _run(status: str, **extra: Any) -> dict[str, Any]:
    """A drift check's run row."""
    return {
        "run_id": RUN_ID,
        "workspace_id": WORKSPACE_ID,
        "collection": "run",
        "status": status,
        "message": "Scheduled drift check",
        "created_at": "2026-12-27T10:00:00Z",
        "updated_at": "2026-12-27T10:01:00Z",
        "finished_at": "2026-12-27T10:01:00Z",
        "source": "api",
        "actor": dict(drift.ACTOR),
        **extra,
    }


def _record(status: str, old: str = "planning", **extra: Any) -> dict[str, Any]:
    """The stream record of a check moving from `old` to `status`."""
    serializer = TypeSerializer()

    def image(values: dict[str, Any]) -> dict[str, Any]:
        """A DynamoDB stream image of `values`."""
        return {key: serializer.serialize(value) for key, value in values.items()}

    body = {"NewImage": image(_run(status, **extra)), "OldImage": image(_run(old, **extra)), "SequenceNumber": "1"}
    return {"eventID": "1", "eventName": "MODIFY", "eventSource": "aws:dynamodb", "dynamodb": body}


@pytest.fixture
def queue() -> Iterator[str]:
    """The notifications queue, found by name as the deployed function finds it."""
    delivery._queue_url_by_name.cache_clear()
    yield boto3.client("sqs", region_name=REGION).create_queue(QueueName=f"{TABLE_PREFIX}-run-notifications")[
        "QueueUrl"
    ]
    delivery._queue_url_by_name.cache_clear()


def _messages(queue_url: str) -> list[dict[str, Any]]:
    """The messages waiting on the queue, bodies parsed."""
    response = boto3.client("sqs", region_name=REGION).receive_message(
        QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=0
    )
    return [json.loads(message.get("Body", "")) for message in response.get("Messages", [])]


@pytest.fixture
def seed(settings: Settings) -> Callable[..., None]:
    """Stores the workspace, its check and a Slack configuration subscribed to every trigger under test."""

    def _seed(status: str, *, previous: drift.DriftResult | None = None, drifted: int | None = None) -> None:
        """Store the check in `status`, with a plan naming `drifted` changed resources when given."""
        stored: dict[str, Any] = {"enabled": True, "interval_hours": 24, "run_id": RUN_ID}
        if previous is not None:
            stored["result"] = dict(previous)
        repositories.workspaces(settings).put(
            {"workspace_id": WORKSPACE_ID, "name": "example", "drift_detection": stored}
        )
        repositories.runs(settings).put(_run(status))
        created = store.create_configuration(
            WORKSPACE_ID,
            {
                "name": "Receiver",
                "destination_type": "slack",
                "url": "https://hooks.slack.com/services/T000/B000/example",
                "triggers": ["run:completed"],
            },
        )
        stored_configuration = store.get_configuration(WORKSPACE_ID, created["notification_id"], settings=settings)
        repositories.notification_configurations(settings).put({**stored_configuration, "triggers": TRIGGERS})
        if drifted is not None:
            _upload_plan(
                [{"address": f"aws_s3_bucket.b{n}", "change": {"actions": ["update"]}} for n in range(drifted)]
            )

    return _seed


def _upload_plan(resource_drift: list[dict[str, Any]]) -> None:
    """Store the check's plan JSON where the runner uploads it."""
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET,
        Key=runs_service.plan_json_key(RUN_ID),
        Body=json.dumps({"resource_drift": resource_drift}).encode(),
    )


def _stored(settings: Settings) -> drift.DriftResult | None:
    """The result the workspace row holds."""
    row = repositories.workspaces(settings).get({"workspace_id": WORKSPACE_ID}, consistent=True)
    assert row is not None
    return drift.workspace_drift(row)["result"]


@pytest.mark.parametrize(
    ("status", "plan", "previous", "expected"),
    [
        ("planned_and_finished", {"drifted_addresses": []}, DRIFTED, (True, False, 0, None)),
        ("planned_and_finished", {"drifted_addresses": ["a", "b"]}, None, (True, True, 2, None)),
        ("planned_and_finished", None, None, (False, False, 0, "The check stored no plan.")),
        ("errored", None, None, (False, False, 0, "The check's run ended errored.")),
        ("canceled", None, DRIFTED, (False, True, 2, "The check's run ended canceled.")),
    ],
)
def test_check_result(
    status: str,
    plan: dict[str, Any] | None,
    previous: drift.DriftResult | None,
    expected: tuple[bool, bool, int, str | None],
) -> None:
    """A finished plan answers the question, and any other ending keeps the last answer and never the run's error."""
    result = consumer.check_result(_run(status, error="provider said something private"), plan, previous)

    assert (result["succeeded"], result["drifted"], result["resources_drifted"], result["error"]) == expected
    assert result["run_id"] == RUN_ID
    assert result["checked_at"] == "2026-12-27T10:01:00Z"


@pytest.mark.parametrize(
    ("previous", "result", "expected"),
    [
        (None, DRIFTED, "assessment:drifted"),
        (_result(), DRIFTED, "assessment:drifted"),
        (DRIFTED, DRIFTED, None),
        (DRIFTED, _result(), None),
        (None, FAILED, "assessment:failed"),
        (DRIFTED, FAILED, "assessment:failed"),
        (FAILED, FAILED, None),
        (FAILED, DRIFTED, "assessment:drifted"),
        (_result(succeeded=False, drifted=True, resources_drifted=2), DRIFTED, None),
    ],
)
def test_a_notification_fires_only_on_a_change(
    previous: drift.DriftResult | None, result: drift.DriftResult, expected: str | None
) -> None:
    """Newly drifted and newly failing notify once; staying that way or recovering is silent."""
    assert consumer.trigger_for_result(previous, result) == expected


def test_a_drifted_check_is_recorded_and_notified_once(
    seed: Callable[..., None], queue: str, settings: Settings
) -> None:
    """The stream record stores the count and queues one drift message, and a redelivery adds nothing."""
    seed("planned_and_finished", drifted=1)
    record = _record("planned_and_finished")

    dispatch.route_record(record, settings=settings)
    dispatch.route_record(record, settings=settings)

    stored = _stored(settings)
    assert stored is not None
    assert (stored["run_id"], stored["drifted"], stored["resources_drifted"]) == (RUN_ID, True, 1)
    (message,) = _messages(queue)
    assert message["trigger"] == "assessment:drifted"
    assert message["summary"] == "Drift: 1 resource changed outside Terraform."


def test_a_no_op_entry_is_not_drift(seed: Callable[..., None], queue: str, settings: Settings) -> None:
    """A refresh that recorded nothing but no-ops leaves the workspace clean and sends nothing."""
    seed("planned_and_finished")
    _upload_plan([{"address": "aws_s3_bucket.a", "change": {"actions": ["no-op"]}}])

    dispatch.route_record(_record("planned_and_finished"), settings=settings)

    stored = _stored(settings)
    assert stored is not None
    assert (stored["succeeded"], stored["drifted"]) == (True, False)
    assert _messages(queue) == []


def test_a_failed_check_notifies_and_keeps_the_last_answer(
    seed: Callable[..., None], queue: str, settings: Settings
) -> None:
    """An errored check reports itself as a failed check, never as an errored run."""
    seed("errored", previous=DRIFTED)

    dispatch.route_record(_record("errored"), settings=settings)

    stored = _stored(settings)
    assert stored is not None
    assert (stored["succeeded"], stored["drifted"], stored["resources_drifted"]) == (False, True, 2)
    assert [message["trigger"] for message in _messages(queue)] == ["assessment:failed"]


@pytest.mark.parametrize(
    "record",
    [
        _record("planning", old="pending"),
        _record("planned_and_finished", actor={"kind": "user", "id": "drift-detection"}),
        {**_record("planned_and_finished"), "eventName": "INSERT"},
        _record("errored", old="errored"),
    ],
)
def test_other_records_are_not_finished_checks(record: dict[str, Any]) -> None:
    """A check still running, a person's run, an insert and an unchanged status all record nothing."""
    assert consumer.finished_check(record) is None


def test_a_fault_never_reaches_the_other_consumers(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    """A check whose workspace is gone is logged and dropped rather than retrying the whole record."""
    consumer.handle_record(_record("errored"), settings=settings)

    assert consumer.FAILED_EVENT in [getattr(entry, "event", None) for entry in caplog.records]


def test_the_delivery_says_what_drifted(
    seed: Callable[..., None], queue: str, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delivered notification carries the drift headline and count, not the refresh-only plan's counts."""
    seed("planned_and_finished", drifted=2)
    dispatch.route_record(_record("planned_and_finished"), settings=settings)
    sent: list[Notification] = []

    def send(_configuration: object, notification: Notification, **_kwargs: object) -> sender.SendResult:
        """Record the notification and answer success."""
        sent.append(notification)
        return sender.SendResult(status_code=200, error=None)

    monkeypatch.setattr(delivery, "send", send)

    for message in _messages(queue):
        delivery.handle_message(message, settings=settings)

    (notification,) = sent
    assert notification.title == "Drift Detected"
    assert notification.counts == "Drift: 2 resources changed outside Terraform."
