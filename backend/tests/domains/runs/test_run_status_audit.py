"""Every run status change is audited with who moved it, and a run names the credential that created it (TF-279)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from boto3.dynamodb.types import TypeSerializer
from fastapi.testclient import TestClient
from webbpulse.audit import AuditQuery, AuditTarget
from webbpulse.identity.api_keys import hash_key

from app.common import audit
from app.common.core.auth import ALL_SCOPES, api_key_store
from app.common.db import repositories
from app.domains.runs import service as runs_service
from app.domains.runs.consumers import dispatch, transitions
from app.domains.workspaces import service as workspaces_service
from tests.conftest import WORKSPACE_PAYLOAD, mint_key

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from fastapi import FastAPI

RUN_ID = "run-01ARZ3NDEKTSV4RRFFQ69G5FAW"
WORKSPACE_ID = "ws-01ARZ3NDEKTSV4RRFFQ69G5FAV"
JSON_API = "application/vnd.api+json"


class _Keyed:
    """A client signed in with a key whose id the test knows."""

    def __init__(self, client: TestClient, key_id: str) -> None:
        """Hold the client and its key's id.

        Args:
            client: The client sending the key.
            key_id: The key's revoke handle.
        """
        self.client = client
        self.key_id = key_id


class _StepFunctions:
    """The task token calls recorded instead of sent, everything else passed to moto."""

    def __init__(self, factory: Callable[[Any], Any]) -> None:
        """Wrap the service's client factory.

        Args:
            factory: The factory building the moto backed client.
        """
        self.factory = factory
        self.client: Any = None

    def bind(self, settings: Any) -> _StepFunctions:
        """Stand in for the client factory, keeping the real client for every other call."""
        self.client = self.factory(settings)
        return self

    def __getattr__(self, name: str) -> Any:
        """Every other call goes to the moto backed client."""
        return getattr(self.client, name)

    def send_task_success(self, **_: Any) -> None:
        """Accept the confirmation's token."""

    def send_task_failure(self, **_: Any) -> None:
        """Accept the discard's token."""


@pytest.fixture
def keyed(app: FastAPI) -> Iterator[_Keyed]:
    """A client holding every human scope through a freshly minted key."""
    token = mint_key(*ALL_SCOPES, user_id="user-operator")
    record = api_key_store().get(hash_key(token))
    assert record is not None
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield _Keyed(client, record.revoke_handle)


@pytest.fixture
def step_functions(monkeypatch: pytest.MonkeyPatch) -> _StepFunctions:
    """Task token calls that always succeed, so a fake token can be confirmed or discarded."""
    wrapper = _StepFunctions(runs_service._stepfunctions)
    monkeypatch.setattr(runs_service, "_stepfunctions", wrapper.bind)
    return wrapper


@pytest.fixture
def started(keyed: _Keyed, state_machine: str) -> dict[str, Any]:  # noqa: ARG001
    """A run the keyed client created and started."""
    workspace = keyed.client.post("/api/v1/workspaces", json=WORKSPACE_PAYLOAD)
    assert workspace.status_code == 201, workspace.text
    workspace_id = workspace.json()["workspace_id"]
    config = keyed.client.post(f"/api/v1/workspaces/{workspace_id}/config-versions", json={"size_bytes": 1024})
    assert config.status_code == 201, config.text
    config_version_id = config.json()["config_version"]["config_version_id"]
    workspaces_service.mark_config_version_uploaded(config_version_id)
    response = keyed.client.post(
        "/api/v1/runs",
        json={"workspace_id": workspace_id, "config_version_id": config_version_id, "plan_only": False},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _awaiting(run_id: str) -> dict[str, Any]:
    """Drive a started run to a plan with changes holding its confirmation token."""
    runs_service.record_phase_result(
        run_id, {"phase": "plan", "exit_code": 0, "changes": {"add": 1, "change": 0, "destroy": 0}, "error": ""}
    )
    runs_service.store_confirm_task_token(
        run_id, "task-token", expected_statuses=frozenset(runs_service.CONFIRMABLE_STATUSES)
    )
    return runs_service.get_run(run_id)


def _image(values: dict[str, Any]) -> dict[str, Any]:
    """A DynamoDB stream image of `values`."""
    serializer = TypeSerializer()
    return {key: serializer.serialize(value) for key, value in values.items()}


def _record(new: dict[str, Any], old: dict[str, Any] | None = None) -> dict[str, Any]:
    """The stream record one runs table write produces: an insert without `old`, else a modify."""
    body: dict[str, Any] = {"NewImage": _image(new), "SequenceNumber": "1"}
    if old is not None:
        body["OldImage"] = _image(old)
    event = "INSERT" if old is None else "MODIFY"
    return {"eventID": "1", "eventName": event, "eventSource": "aws:dynamodb", "dynamodb": body}


def _row(status: str, **extra: Any) -> dict[str, Any]:
    """A run row as the runs table holds it."""
    return {
        "run_id": RUN_ID,
        "workspace_id": WORKSPACE_ID,
        "collection": "run",
        "status": status,
        "created_at": "2026-12-27T10:00:00+00:00",
        "updated_at": "2026-12-27T10:01:00+00:00",
        **extra,
    }


def _moved(to: str, key_id: str = "key-1") -> dict[str, str]:
    """A `status_moved_by` an API key request wrote for `to`."""
    return {"principal": "user-1", "token_type": "api_key", "token_id": key_id, "surface": "api", "to": to}


def _events(run_id: str = RUN_ID) -> list[Any]:
    """The run's status change events, oldest first."""
    page = audit.store().list_events(
        audit.AUDIT_TENANT,
        AuditQuery(action=audit.RUN_STATUS_CHANGED, target=AuditTarget(type=audit.RUN, id=run_id)),
    )
    return sorted(page.events, key=lambda event: event.event_id)


def _stored(run_id: str) -> dict[str, Any]:
    """The run row as stored, with the fields the API never renders."""
    row = repositories.runs().get({"run_id": run_id})
    assert row is not None
    return row


def test_a_created_run_names_its_key(keyed: _Keyed, started: dict[str, Any]) -> None:
    """A run created with an API key stores the key's id and never renders it."""
    assert _stored(started["run_id"])["created_by"] == {
        "principal": "user-operator",
        "token_type": "api_key",
        "token_id": keyed.key_id,
        "surface": "api",
    }
    assert "created_by" not in started
    fetched = keyed.client.get(f"/api/v1/runs/{started['run_id']}").json()
    assert "created_by" not in fetched


def test_a_cancel_names_its_key(keyed: _Keyed, started: dict[str, Any]) -> None:
    """A cancel stores who moved the run to cancelled, beside the status it set."""
    response = keyed.client.post(f"/api/v1/runs/{started['run_id']}/cancel")
    assert response.status_code == 200, response.text
    assert "status_moved_by" not in response.json()
    row = _stored(started["run_id"])
    assert row["status"] == "cancelled"
    assert row["status_moved_by"] == {
        "principal": "user-operator",
        "token_type": "api_key",
        "token_id": keyed.key_id,
        "surface": "api",
        "to": "cancelled",
    }


@pytest.mark.usefixtures("step_functions")
def test_a_confirm_names_its_key(keyed: _Keyed, started: dict[str, Any]) -> None:
    """A confirm stores who moved the run to applying."""
    _awaiting(started["run_id"])
    response = keyed.client.post(f"/api/v1/runs/{started['run_id']}/confirm")
    assert response.status_code == 200, response.text
    moved = _stored(started["run_id"])["status_moved_by"]
    assert moved["to"] == "applying"
    assert moved["token_id"] == keyed.key_id


@pytest.mark.usefixtures("step_functions")
def test_a_cli_discard_names_its_key_and_surface(keyed: _Keyed, started: dict[str, Any]) -> None:
    """A discard through the CLI's surface stores the key and the `cli` surface."""
    _awaiting(started["run_id"])
    response = keyed.client.post(
        f"/api/v2/runs/{started['run_id']}/actions/discard", headers={"Content-Type": JSON_API}
    )
    assert response.status_code == 202, response.text
    moved = _stored(started["run_id"])["status_moved_by"]
    assert moved == {
        "principal": "user-operator",
        "token_type": "api_key",
        "token_id": keyed.key_id,
        "surface": "cli",
        "to": "discarded",
    }


def test_a_cancel_through_the_stream_is_audited_against_its_key(keyed: _Keyed, started: dict[str, Any]) -> None:
    """The stream record of an API cancel records the key's principal and id, from and to."""
    before = _stored(started["run_id"])
    keyed.client.post(f"/api/v1/runs/{started['run_id']}/cancel")
    after = _stored(started["run_id"])

    dispatch.route_record(_record(after, before))

    [event] = _events(started["run_id"])
    assert event.actor.id == "user-operator"
    assert event.actor.kind == "api_key"
    assert event.actor.source == "api"
    assert event.payload == {
        "run_id": started["run_id"],
        "workspace_id": started["workspace_id"],
        "from_status": before["status"],
        "to_status": "cancelled",
        "token_type": "api_key",
        "token_id": keyed.key_id,
    }


def test_an_insert_is_audited_against_its_creator() -> None:
    """A new run is a move into its first status, credited to its `created_by`."""
    created_by = {"principal": "user-1", "token_type": "session", "token_id": "jti-1", "surface": "web"}

    transitions.handle_record(_record(_row("pending", created_by=created_by)))

    [event] = _events()
    assert event.actor.id == "user-1"
    assert event.actor.kind == "user"
    assert event.actor.source == "web"
    assert event.payload["from_status"] is None
    assert event.payload["to_status"] == "pending"
    assert event.payload["token_id"] == created_by["token_id"]


def test_a_consumer_created_run_is_audited_as_the_system_path() -> None:
    """A run a webhook created names the GitHub user and the delivery, as a system actor."""
    created_by = {"principal": "octocat", "token_type": "github_webhook", "token_id": "delivery-1", "surface": "system"}

    transitions.handle_record(_record(_row("pending", created_by=created_by)))

    [event] = _events()
    assert event.actor.id == "octocat"
    assert event.actor.kind == "system"
    assert event.payload["token_type"] == created_by["token_type"]
    assert event.payload["token_id"] == created_by["token_id"]


def test_a_state_machine_write_is_the_planes_own() -> None:
    """A move the state machine wrote over an older `status_moved_by` is never credited to that person."""
    moved = _moved("applying")
    old = _row("applying", status_moved_by=moved)
    new = _row("applied", status_moved_by=moved, updated_at="2026-12-27T10:05:00+00:00")

    transitions.handle_record(_record(new, old))

    [event] = _events()
    assert event.actor.id == "system"
    assert event.actor.kind == "system"
    assert event.payload["from_status"] == "applying"
    assert event.payload["to_status"] == "applied"
    assert (event.payload["token_type"], event.payload["token_id"]) == ("system", "")


def test_a_moved_by_for_another_status_is_not_credited() -> None:
    """A `status_moved_by` naming a status other than the one written credits the plane."""
    transitions.handle_record(_record(_row("errored", status_moved_by=_moved("applying")), _row("planning")))

    [event] = _events()
    assert event.actor.id == "system"


def test_a_write_that_leaves_the_status_records_nothing() -> None:
    """A modify that keeps the status, such as a log or report stamp, is no transition."""
    assert transitions.handle_record(_record(_row("planning", message="x"), _row("planning"))) is None
    assert _events() == []


def test_a_row_that_is_not_a_run_records_nothing() -> None:
    """The semaphore and slot rows share the table but are not runs."""
    row = _row("pending")
    del row["collection"]
    assert transitions.handle_record(_record(row)) is None
    assert _events() == []


def test_a_redelivered_record_is_recorded_once() -> None:
    """A stream retry derives the same event id, so the trail holds one event."""
    record = _record(_row("planning"), _row("pending"))

    first = transitions.handle_record(record)
    second = transitions.handle_record(record)

    assert first is not None
    assert second is None
    assert len(_events()) == 1


def test_a_failed_write_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """An audit table fault is logged, never raised, so the shard is never held."""

    def broken(*_: Any, **__: Any) -> Any:
        """A store that cannot be reached."""
        msg = "The audit table is unreachable."
        raise RuntimeError(msg)

    monkeypatch.setattr(audit, "store", broken)
    assert transitions.handle_record(_record(_row("planning"), _row("pending"))) is None


def test_the_payload_never_holds_a_secret() -> None:
    """A credential-shaped token id is scrubbed by the trail's redaction, whatever the row holds."""
    leaked = "wpk_" + "a" * 40
    created_by = {"principal": "user-1", "token_type": "api_key", "token_id": leaked, "surface": "api"}
    transitions.handle_record(_record(_row("pending", created_by=created_by)))

    [event] = _events()
    assert event.payload["token_id"] != leaked
