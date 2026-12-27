"""The logs route, its stream naming and its paging token."""

import time

import boto3
import pytest

from app.domains.runs import service as runs_service
from app.domains.runs.schemas.run import Phase
from tests.conftest import REGION, RUNNER_LOG_GROUP

BASE = "/api/v1/runs"


def write_events(run_id: str, phase: Phase, messages: list[str]) -> int:
    """Put `messages` on the stream the runner would write for this phase.

    The timestamps are relative to now because CloudWatch Logs, and moto with it,
    silently discards events older than the group's retention window.
    """
    client = boto3.client("logs", region_name=REGION)
    stream = runs_service.log_stream_name(run_id, phase)
    client.create_log_stream(logGroupName=RUNNER_LOG_GROUP, logStreamName=stream)
    first = int(time.time() * 1000)
    client.put_log_events(
        logGroupName=RUNNER_LOG_GROUP,
        logStreamName=stream,
        logEvents=[{"timestamp": first + index * 1000, "message": message} for index, message in enumerate(messages)],
    )
    return first


def test_the_stream_name_follows_the_contract(created_run):
    """The stream is `<run_id>/<phase>`, which is what the runner writes to."""
    run_id = created_run["run_id"]
    assert runs_service.log_stream_name(run_id, "plan") == f"{run_id}/plan"
    assert runs_service.log_stream_name(run_id, "apply") == f"{run_id}/apply"


@pytest.mark.usefixtures("runner_log_group")
def test_logs_return_the_events(auth_client, created_run):
    """A phase's events come back in order with their timestamps."""
    run_id = created_run["run_id"]
    first = write_events(run_id, "plan", ["Initializing...", "Plan: 1 to add"])

    response = auth_client.get(f"{BASE}/{run_id}/logs")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["run_id"] == run_id
    assert body["phase"] == "plan"
    assert [event["message"] for event in body["events"]] == ["Initializing...", "Plan: 1 to add"]
    assert body["events"][0]["timestamp"] == first


@pytest.mark.usefixtures("runner_log_group")
def test_logs_default_to_the_plan_phase(auth_client, created_run):
    """No phase means the plan, which is the phase every run has."""
    run_id = created_run["run_id"]
    write_events(run_id, "plan", ["planning"])
    assert auth_client.get(f"{BASE}/{run_id}/logs").json()["phase"] == "plan"


@pytest.mark.usefixtures("runner_log_group")
def test_logs_read_the_apply_phase_when_asked(auth_client, created_run):
    """The apply phase reads from its own stream, not the plan's."""
    run_id = created_run["run_id"]
    write_events(run_id, "plan", ["planning"])
    write_events(run_id, "apply", ["applying"])

    body = auth_client.get(f"{BASE}/{run_id}/logs", params={"phase": "apply"}).json()
    assert body["phase"] == "apply"
    assert [event["message"] for event in body["events"]] == ["applying"]


@pytest.mark.usefixtures("runner_log_group")
def test_logs_carry_a_continuation_token(auth_client, created_run):
    """A page hands back the token that continues it."""
    run_id = created_run["run_id"]
    write_events(run_id, "plan", ["one", "two"])
    assert auth_client.get(f"{BASE}/{run_id}/logs").json()["next_after"]


@pytest.mark.usefixtures("runner_log_group")
def test_the_continuation_token_is_accepted(auth_client, created_run):
    """Passing the token back reads from where the last page stopped.

    A poller that could not resume would re-read the whole stream on every tick.
    """
    run_id = created_run["run_id"]
    write_events(run_id, "plan", ["one", "two"])
    first = auth_client.get(f"{BASE}/{run_id}/logs").json()

    second = auth_client.get(f"{BASE}/{run_id}/logs", params={"after": first["next_after"]})
    assert second.status_code == 200, second.text
    assert second.json()["events"] == []


@pytest.mark.usefixtures("runner_log_group")
def test_an_absent_stream_is_an_empty_page(auth_client, created_run):
    """A run whose task has not started yet reads empty, not 404.

    A 404 would look like a missing run to a poller and stop it polling before
    the runner ever wrote a line.
    """
    response = auth_client.get(f"{BASE}/{created_run['run_id']}/logs")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["events"] == []
    assert body["next_after"] is None


def test_an_absent_log_group_is_an_empty_page(auth_client, created_run):
    """With no group provisioned the route still answers, without erroring."""
    response = auth_client.get(f"{BASE}/{created_run['run_id']}/logs")
    assert response.status_code == 200, response.text
    assert response.json()["events"] == []


@pytest.mark.usefixtures("runner_log_group")
def test_logs_are_404_for_an_absent_run(auth_client):
    """Logs for a run that is not there is a 404."""
    assert auth_client.get(f"{BASE}/run-01JBQ0000000000000000000AA/logs").status_code == 404


def test_an_unknown_phase_is_422(auth_client, created_run):
    """Only the two contract phases are readable."""
    response = auth_client.get(f"{BASE}/{created_run['run_id']}/logs", params={"phase": "destroy"})
    assert response.status_code == 422


def test_logs_need_a_read_scope(client, created_run):
    """An unauthenticated caller cannot read a run's logs."""
    assert client.get(f"{BASE}/{created_run['run_id']}/logs").status_code == 401


class EmptyPagesClient:
    """A CloudWatch Logs client answering empty pages before the events behind them.

    CloudWatch does this for a stream with gaps in it; each response carries a new
    forward token until the events, then the same token once the stream ends.
    """

    def __init__(self, empty_pages: int, messages: list[str]) -> None:
        """Answer `empty_pages` empty pages, then `messages`, then the stream's end."""
        self.empty_pages = empty_pages
        self.messages = messages
        self.calls: list[dict[str, object]] = []

    def get_log_events(self, **kwargs: object) -> dict[str, object]:
        """One page, keyed off how many calls came before it."""
        self.calls.append(kwargs)
        token = str(kwargs.get("nextToken") or "f/0")
        position = int(token.split("/")[1])
        if position < self.empty_pages:
            return {"events": [], "nextForwardToken": f"f/{position + 1}"}
        if position == self.empty_pages:
            events = [{"timestamp": index, "message": message} for index, message in enumerate(self.messages)]
            return {"events": events, "nextForwardToken": f"f/{position + 1}"}
        return {"events": [], "nextForwardToken": token}


@pytest.mark.usefixtures("runner_log_group")
def test_empty_pages_are_read_past_to_the_events(auth_client, created_run, monkeypatch):
    """A page is empty only at the stream's end, so a client never stops at a gap."""
    stub = EmptyPagesClient(5, ["after the gap"])
    monkeypatch.setattr(runs_service, "_logs", lambda _settings: stub)

    body = auth_client.get(f"{BASE}/{created_run['run_id']}/logs").json()

    assert [event["message"] for event in body["events"]] == ["after the gap"]
    assert body["next_after"] == "f/6"
    assert len(stub.calls) == 6


@pytest.mark.usefixtures("runner_log_group")
def test_the_end_of_the_stream_hands_back_the_token_passed_in(auth_client, created_run, monkeypatch):
    """At the end the token does not move, so a poller resumes from the same place."""
    stub = EmptyPagesClient(0, [])
    monkeypatch.setattr(runs_service, "_logs", lambda _settings: stub)

    body = auth_client.get(f"{BASE}/{created_run['run_id']}/logs", params={"after": "f/3"}).json()

    assert body == {"run_id": created_run["run_id"], "phase": "plan", "events": [], "next_after": "f/3"}
    assert len(stub.calls) == 1


@pytest.mark.usefixtures("runner_log_group")
def test_empty_page_reads_are_bounded(auth_client, created_run, monkeypatch):
    """A long gap costs at most `LOG_PAGE_CALLS` calls, and the page continues where they stopped."""
    stub = EmptyPagesClient(100, ["far away"])
    monkeypatch.setattr(runs_service, "_logs", lambda _settings: stub)

    body = auth_client.get(f"{BASE}/{created_run['run_id']}/logs").json()

    assert body["events"] == []
    assert len(stub.calls) == runs_service.LOG_PAGE_CALLS
    assert body["next_after"] == f"f/{runs_service.LOG_PAGE_CALLS}"


@pytest.mark.usefixtures("runner_log_group")
def test_tail_returns_the_last_events_in_order(auth_client, created_run):
    """`tail` is the phase's last N events, oldest first."""
    run_id = created_run["run_id"]
    write_events(run_id, "plan", [f"line {index}" for index in range(10)])

    body = auth_client.get(f"{BASE}/{run_id}/logs", params={"tail": 3}).json()

    assert [event["message"] for event in body["events"]] == ["line 7", "line 8", "line 9"]
    assert body["next_after"]


@pytest.mark.usefixtures("runner_log_group")
def test_tail_continues_forward_from_its_events(auth_client, created_run):
    """The tail's `next_after` reads what follows it, not the stream again."""
    run_id = created_run["run_id"]
    write_events(run_id, "plan", ["one", "two"])
    tail = auth_client.get(f"{BASE}/{run_id}/logs", params={"tail": 1}).json()

    following = auth_client.get(f"{BASE}/{run_id}/logs", params={"after": tail["next_after"]}).json()

    assert [event["message"] for event in tail["events"]] == ["two"]
    assert following["events"] == []


@pytest.mark.usefixtures("runner_log_group")
def test_tail_longer_than_the_stream_returns_all_of_it(auth_client, created_run):
    """Asking for more than there is returns everything."""
    run_id = created_run["run_id"]
    write_events(run_id, "plan", ["one", "two"])

    body = auth_client.get(f"{BASE}/{run_id}/logs", params={"tail": 500}).json()

    assert [event["message"] for event in body["events"]] == ["one", "two"]


@pytest.mark.parametrize("tail", [0, 10_001])
def test_tail_out_of_bounds_is_422(auth_client, created_run, tail):
    """`tail` is 1 to 10000."""
    response = auth_client.get(f"{BASE}/{created_run['run_id']}/logs", params={"tail": tail})
    assert response.status_code == 422


def test_tail_and_after_together_are_422(auth_client, created_run):
    """A tail starts from the end, so it cannot also continue from a token."""
    response = auth_client.get(f"{BASE}/{created_run['run_id']}/logs", params={"tail": 5, "after": "f/1"})
    assert response.status_code == 422
    assert response.json()["error_code"] == "LOGS_AFTER_AND_TAIL"
