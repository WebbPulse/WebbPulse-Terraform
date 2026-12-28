"""The run trigger evaluator: an upstream apply that changed a watched output queues a downstream run."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import boto3
import httpx
import pytest
from boto3.dynamodb.types import TypeSerializer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from vcs_helpers import BASE_SHA, HEAD_SHA, REPO, REPOSITORY_ID

from app.common.composition import settings as settings_module
from app.common.db import repositories
from app.common.github import loader
from app.common.workspaces.reads import config_key
from app.domains.runs import reporting
from app.domains.runs import service as runs_service
from app.domains.runs.consumers import confirmations, run_triggers
from tests.conftest import ARTIFACTS_BUCKET, REGION, STATE_BUCKET, WORKSPACE_PAYLOAD
from tests.domains.runs.test_auto_apply import RecordingStepFunctions
from tests.domains.runs.test_webhooks_consumer import APP_ID, FakeGitHub

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi.testclient import TestClient

BASE = "/api/v1/workspaces"


@pytest.fixture(autouse=True)
def _versioned_state(state_machine):  # noqa: ARG001
    """Version the state bucket as the stack does, with a state machine for the runs to start."""
    boto3.client("s3", region_name=REGION).put_bucket_versioning(
        Bucket=STATE_BUCKET, VersioningConfiguration={"Status": "Enabled"}
    )


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, private_key_pem: str) -> Iterator[FakeGitHub]:
    """The App configured against a fake GitHub whose `main` is at `HEAD_SHA`."""
    fake = FakeGitHub(branch_tips={"main": HEAD_SHA})
    monkeypatch.setattr(reporting, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handle)))
    monkeypatch.setenv("GITHUB_APP_ID", str(APP_ID))
    monkeypatch.setenv("GITHUB_PRIVATE_KEY", private_key_pem)
    settings_module.reset_settings_cache()
    loader.invalidate()
    yield fake
    loader.invalidate()
    settings_module.reset_settings_cache()


@pytest.fixture(scope="session")
def private_key_pem() -> str:
    """One RSA key for the App, for the whole session."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def _workspace(client: TestClient, name: str, *, bound: bool) -> dict[str, Any]:
    """Create a workspace; a bound one tracks `main` of the test repository with its id recorded."""
    payload = WORKSPACE_PAYLOAD | {"name": name}
    if bound:
        payload |= {"vcs_repo": REPO, "tracked_branch": "main"}
    response = client.post(BASE, json=payload)
    assert response.status_code == 201, response.text
    created = response.json()
    if bound:
        repositories.workspaces().update(
            {"workspace_id": created["workspace_id"]},
            update_expression="SET vcs_repository_id = :id",
            expression_values={":id": REPOSITORY_ID},
        )
    return created


@pytest.fixture
def upstream(auth_client) -> dict[str, Any]:
    """The workspace whose applies fire triggers."""
    return _workspace(auth_client, "network", bound=False)


@pytest.fixture
def downstream(auth_client) -> dict[str, Any]:
    """A workspace tracking `main`, which triggered runs plan."""
    return _workspace(auth_client, "app", bound=True)


def _trigger(client: TestClient, upstream: dict[str, Any], downstream: dict[str, Any], **body: Any) -> None:
    """Create a trigger from `upstream` to `downstream`."""
    response = client.post(
        f"{BASE}/{upstream['workspace_id']}/run-triggers",
        json={"downstream_workspace_id": downstream["workspace_id"], **body},
    )
    assert response.status_code == 201, response.text


def _seed_state(workspace_id: str, outputs: dict[str, Any]) -> None:
    """Write a state version carrying `outputs` the way the engine does."""
    body = {"version": 4, "serial": 1, "lineage": "l", "outputs": outputs, "resources": []}
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=STATE_BUCKET, Key=runs_service.state_key(workspace_id), Body=json.dumps(body).encode()
    )


def _output(value: Any) -> dict[str, Any]:
    """One state output entry."""
    return {"value": value, "type": "string"}


def _apply(workspace_id: str, before: dict[str, Any] | None, after: dict[str, Any]) -> str:
    """Write the state before a run, start the run, then write the state its apply leaves. Returns `started_at`.

    S3 keeps version times to the second, so the run starts in the second after the earlier state.
    """
    if before is not None:
        _seed_state(workspace_id, before)
        time.sleep(1 - datetime.now(UTC).microsecond / 1_000_000 + 0.01)
    started_at = datetime.now(UTC).isoformat()
    _seed_state(workspace_id, after)
    return started_at


def _applied(
    workspace_id: str, run_id: str, started_at: str, *, old_status: str = "applying", second: int = 0
) -> dict[str, Any]:
    """The stream record of a run turning `applied`, `second` seconds into a fixed minute."""
    serializer = TypeSerializer()
    stamp = f"2026-12-18T10:00:{second:02d}+00:00"
    new = {
        "run_id": run_id,
        "workspace_id": workspace_id,
        "collection": "run",
        "status": "applied",
        "created_at": started_at,
        "started_at": started_at,
        "updated_at": stamp,
    }
    old = new | {"status": old_status}
    return {
        "eventID": run_id,
        "eventName": "MODIFY",
        "eventSource": "aws:dynamodb",
        "dynamodb": {
            "NewImage": {key: serializer.serialize(value) for key, value in new.items()},
            "OldImage": {key: serializer.serialize(value) for key, value in old.items()},
        },
    }


def _runs(workspace_id: str) -> list[dict[str, Any]]:
    """The workspace's runs, oldest first."""
    return list(reversed(runs_service.list_runs(workspace_id)))


UPSTREAM_RUN = "run-01JF0000000000000000000001"


def test_a_changed_watched_output_queues_a_run_on_the_tracked_branch_head(auth_client, upstream, downstream, github):
    """The run plans `main`'s newest commit, read from GitHub, through a config version of its own."""
    _trigger(auth_client, upstream, downstream, watched_outputs=["vpc_id"])
    started = _apply(upstream["workspace_id"], {"vpc_id": _output("vpc-1")}, {"vpc_id": _output("vpc-2")})

    fired = run_triggers.handle_record(_applied(upstream["workspace_id"], UPSTREAM_RUN, started))

    [run] = _runs(downstream["workspace_id"])
    assert fired == [run["run_id"]]
    assert run["source"] == "run_trigger"
    assert run["plan_only"] is False
    assert run["vcs"]["sha"] == HEAD_SHA
    assert run["vcs"]["branch"] == "main"
    assert run["vcs"]["ref"] == "refs/heads/main"
    assert run["actor"]["id"] == "run-trigger"
    [entry] = run["triggered_by"].values()
    assert entry["run_id"] == UPSTREAM_RUN
    assert entry["workspace_id"] == upstream["workspace_id"]
    assert entry["outputs"] == ["vpc_id"]
    assert "vpc_id" in run["message"]
    assert any(request.url.path == f"/repos/{REPO}/commits/main" for request in github.requests)
    assert any(request.url.path == f"/repos/{REPO}/tarball/{HEAD_SHA}" for request in github.requests)
    version = repositories.config_versions().get({"config_version_id": run["config_version_id"]})
    assert version is not None
    assert version["vcs"]["sha"] == HEAD_SHA
    assert version["vcs"]["sha"] != BASE_SHA
    assert version["speculative"] is False
    assert version["created_by"] == {
        "principal": "run-trigger",
        "token_type": "run_trigger",
        "token_id": UPSTREAM_RUN,
        "surface": "system",
    }
    assert run["created_by"] == version["created_by"]
    key = config_key(downstream["workspace_id"], run["config_version_id"])
    assert boto3.client("s3", region_name=REGION).head_object(Bucket=ARTIFACTS_BUCKET, Key=key)["ContentLength"] > 0


def test_an_unchanged_watched_output_queues_nothing(auth_client, upstream, downstream, github):
    """A change only to an output the trigger does not watch fires nothing and calls no GitHub."""
    _trigger(auth_client, upstream, downstream, watched_outputs=["vpc_id"])
    started = _apply(
        upstream["workspace_id"],
        {"vpc_id": _output("vpc-1"), "name": _output("a")},
        {"vpc_id": _output("vpc-1"), "name": _output("b")},
    )

    fired = run_triggers.handle_record(_applied(upstream["workspace_id"], UPSTREAM_RUN, started))

    assert fired == []
    assert _runs(downstream["workspace_id"]) == []
    assert github.requests == []


def test_a_trigger_watching_nothing_in_particular_fires_on_any_output(auth_client, upstream, downstream, github):  # noqa: ARG001
    """Without watched outputs any changed, added or removed output fires the trigger."""
    _trigger(auth_client, upstream, downstream)
    started = _apply(upstream["workspace_id"], {"name": _output("a")}, {"name": _output("a"), "new": _output("x")})

    run_triggers.handle_record(_applied(upstream["workspace_id"], UPSTREAM_RUN, started))

    [run] = _runs(downstream["workspace_id"])
    assert next(iter(run["triggered_by"].values()))["outputs"] == ["new"]


def test_an_identical_state_fires_nothing(auth_client, upstream, downstream, github):  # noqa: ARG001
    """An apply that rewrote the same outputs changed nothing."""
    _trigger(auth_client, upstream, downstream)
    outputs = {"vpc_id": _output("vpc-1")}
    started = _apply(upstream["workspace_id"], outputs, outputs)

    assert run_triggers.handle_record(_applied(upstream["workspace_id"], UPSTREAM_RUN, started)) == []
    assert _runs(downstream["workspace_id"]) == []


def test_the_first_apply_compares_against_no_outputs(auth_client, upstream, downstream, github):  # noqa: ARG001
    """With no state before the run, every output the apply wrote counts as changed."""
    _trigger(auth_client, upstream, downstream, watched_outputs=["vpc_id"])
    started = _apply(upstream["workspace_id"], None, {"vpc_id": _output("vpc-1")})

    run_triggers.handle_record(_applied(upstream["workspace_id"], UPSTREAM_RUN, started))

    assert len(_runs(downstream["workspace_id"])) == 1


def test_triggers_fold_into_the_one_waiting_run(auth_client, upstream, downstream, github):  # noqa: ARG001
    """The first trigger starts a run, the second queues behind it, and the third folds into the second."""
    _trigger(auth_client, upstream, downstream)
    started = _apply(upstream["workspace_id"], {"vpc_id": _output("vpc-1")}, {"vpc_id": _output("vpc-2")})
    upstream_runs = [f"run-01JF000000000000000000000{index}" for index in (1, 2, 3)]

    fired = [
        run_triggers.handle_record(_applied(upstream["workspace_id"], run_id, started, second=index))
        for index, run_id in enumerate(upstream_runs)
    ]

    first, second = _runs(downstream["workspace_id"])
    assert fired == [[first["run_id"]], [second["run_id"]], [second["run_id"]]]
    assert first["status"] == "planning"
    assert second["status"] == "pending"
    assert second["queued_behind"] == first["run_id"]
    assert set(first["triggered_by"]) == {upstream_runs[0]}
    assert set(second["triggered_by"]) == {upstream_runs[1], upstream_runs[2]}


def test_a_redelivered_record_queues_nothing_twice(auth_client, upstream, downstream, github):
    """The run and config version ids derive from the upstream run, so a replay finds both already there."""
    _trigger(auth_client, upstream, downstream)
    started = _apply(upstream["workspace_id"], {"vpc_id": _output("vpc-1")}, {"vpc_id": _output("vpc-2")})
    record = _applied(upstream["workspace_id"], UPSTREAM_RUN, started)

    first = run_triggers.handle_record(record)
    second = run_triggers.handle_record(record)

    assert first == second
    assert len(_runs(downstream["workspace_id"])) == 1
    assert github.tarball_fetches() == 1


def test_a_replay_after_the_folded_run_started_does_not_queue_again(auth_client, upstream, downstream, github):  # noqa: ARG001
    """An apply already recorded on a waiting run stays there even once that run has started."""
    _trigger(auth_client, upstream, downstream)
    started = _apply(upstream["workspace_id"], {"vpc_id": _output("vpc-1")}, {"vpc_id": _output("vpc-2")})
    records = [
        _applied(upstream["workspace_id"], f"run-01JF000000000000000000000{i}", started, second=i) for i in (1, 2, 3)
    ]
    for record in records:
        run_triggers.handle_record(record)
    _, waiting = _runs(downstream["workspace_id"])
    repositories.runs().update(
        {"run_id": waiting["run_id"]},
        update_expression="SET #status = :status",
        expression_names={"#status": "status"},
        expression_values={":status": "planning"},
    )

    assert run_triggers.handle_record(records[2]) == [waiting["run_id"]]
    assert len(_runs(downstream["workspace_id"])) == 2


def test_only_a_transition_into_applied_is_evaluated(auth_client, upstream, downstream, github):
    """A later write to an already applied run, such as its end time, fires nothing."""
    _trigger(auth_client, upstream, downstream)
    started = _apply(upstream["workspace_id"], {"vpc_id": _output("vpc-1")}, {"vpc_id": _output("vpc-2")})

    record = _applied(upstream["workspace_id"], UPSTREAM_RUN, started, old_status="applied")

    assert run_triggers.handle_record(record) == []
    assert _runs(downstream["workspace_id"]) == []
    assert github.requests == []


def test_a_failure_is_logged_and_never_raised(auth_client, upstream, downstream, caplog):
    """With no GitHub App the trigger queues nothing, and the record still succeeds."""
    _trigger(auth_client, upstream, downstream)
    started = _apply(upstream["workspace_id"], {"vpc_id": _output("vpc-1")}, {"vpc_id": _output("vpc-2")})

    assert run_triggers.handle_record(_applied(upstream["workspace_id"], UPSTREAM_RUN, started)) == []
    assert _runs(downstream["workspace_id"]) == []
    assert any(getattr(record, "event", None) == "runs.run_trigger.no_app" for record in caplog.records)


def test_a_triggered_run_waits_for_a_person_on_an_auto_apply_workspace(
    auth_client,
    upstream,
    downstream,
    github,  # noqa: ARG001
    monkeypatch,
):
    """A triggered run plans and stops for confirmation even where the downstream auto-applies."""
    recorder = RecordingStepFunctions(runs_service._stepfunctions)
    monkeypatch.setattr(runs_service, "_stepfunctions", recorder.bind)
    response = auth_client.patch(f"{BASE}/{downstream['workspace_id']}", json={"auto_apply": True})
    assert response.status_code == 200, response.text
    _trigger(auth_client, upstream, downstream)
    started = _apply(upstream["workspace_id"], {"vpc_id": _output("vpc-1")}, {"vpc_id": _output("vpc-2")})
    [run_id] = run_triggers.handle_record(_applied(upstream["workspace_id"], UPSTREAM_RUN, started))
    assert runs_service.get_run(run_id)["auto_apply"] is False
    runs_service.record_phase_result(
        run_id,
        {"phase": "plan", "exit_code": 0, "changes": {"add": 1, "change": 0, "destroy": 0}, "error": ""},
    )

    body = {"kind": confirmations.CONFIRMATION_KIND, "run_id": run_id, "task_token": "trigger-task-token"}
    confirmations.handle_record({"messageId": f"msg-{run_id}", "body": json.dumps(body)})

    assert runs_service.get_run(run_id)["status"] == "awaiting_confirmation"
    assert recorder.successes == []
