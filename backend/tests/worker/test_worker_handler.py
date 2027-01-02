"""The worker handler: one batch in, routed by the alias it was invoked through.

The same workspace cleanup message is handled on the `workspace-cleanup` alias and
fails on `registry-ingest`, which is what proves the alias, not the message, chose
the consumer. Failures come back as the `batchItemFailures` envelope the domain
functions' events routes return, so retries and dead letter queues behave the same.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

from app.worker import handler as worker

if TYPE_CHECKING:
    from app.common.composition.settings import Settings

FUNCTION_ARN = "arn:aws:lambda:us-west-2:123456789012:function:webbpulse-terraform-staging-worker"

CONSUMERS = {
    "run-confirmations": "runs",
    "run-task-failures": "runs",
    "vcs-ingest": "runs",
    "github-webhooks": "runs",
    "workspace-cleanup": "runs",
    "aws-connect": "runs",
    "run-notifications": "runs",
    "vcs-run-reports": "runs",
    "registry-ingest": "registry",
    "vcs-run-reconcile": "reconcile",
}

SCHEDULED_EVENT = {
    "version": "0",
    "id": "e-1",
    "detail-type": "Scheduled Event",
    "source": "aws.events",
    "time": "2026-12-10T02:00:00Z",
    "resources": ["arn:aws:events:us-west-2:123456789012:rule/webbpulse-terraform-staging-vcs-run-reconcile"],
    "detail": {},
}


@dataclass(frozen=True)
class FakeContext:
    """A Lambda context carrying only the invoked ARN."""

    invoked_function_arn: str


@pytest.fixture(autouse=True)
def _quiet_bootstrap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave the suite's logging configuration alone when the handler bootstraps."""
    monkeypatch.setattr(worker, "configure_logging", lambda *_args, **_kwargs: None)


def _context(alias: str | None) -> FakeContext:
    """The context of an invocation through `alias`, or through the unqualified ARN."""
    return FakeContext(FUNCTION_ARN if alias is None else f"{FUNCTION_ARN}:{alias}")


def _sqs(message_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """One SQS record carrying `body`."""
    return {"messageId": message_id, "eventSource": "aws:sqs", "body": json.dumps(body)}


def _cleanup(message_id: str) -> dict[str, Any]:
    """A cleanup message for a workspace that is already gone, which purges nothing."""
    return _sqs(message_id, {"kind": "workspace_cleanup", "workspace_id": "ws-gone", "run_ids": []})


def _stream(event_id: str, event_name: str = "REMOVE") -> dict[str, Any]:
    """One record from the runs table's stream."""
    return {
        "eventID": event_id,
        "eventName": event_name,
        "eventSource": "aws:dynamodb",
        "dynamodb": {"OldImage": {"run_id": {"S": "run-gone"}}, "SequenceNumber": event_id},
    }


def _failed(response: dict[str, Any]) -> list[str]:
    """The record ids a response asks the mapping to retry."""
    return [item["itemIdentifier"] for item in response["batchItemFailures"]]


def test_every_alias_names_its_consumer() -> None:
    """The alias table is the contract the Terraform side builds its aliases from."""
    assert {alias: route.consume.__name__.lstrip("_") for alias, route in worker.ROUTES.items()} == CONSUMERS
    assert worker.ROUTES["vcs-run-reports"].source == "aws:dynamodb"
    assert worker.ROUTES["vcs-run-reconcile"].source == "aws.events"
    batch_aliases = {alias for alias in worker.ROUTES if alias not in ("vcs-run-reports", "vcs-run-reconcile")}
    assert {worker.ROUTES[alias].source for alias in batch_aliases} == {"aws:sqs"}


DISPATCHED = {"found": 1, "waiting": 0, "started": 1, "errored": 0, "failed": 0}
RECONCILED = {"found": 1, "reported": 1, "failed": 0}


def test_a_scheduled_event_runs_both_sweeps(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    """The reconcile alias hands a scheduled event to both sweeps and answers their counts."""
    swept: list[tuple[str, Settings]] = []

    def fake_dispatch(*, settings: Settings) -> dict[str, int]:
        """Record the dispatch sweep and answer fixed counts."""
        swept.append(("dispatch", settings))
        return DISPATCHED

    def fake_reconcile(*, settings: Settings) -> dict[str, int]:
        """Record the reconcile sweep and answer fixed counts."""
        swept.append(("reconcile", settings))
        return RECONCILED

    monkeypatch.setattr(worker.dispatch_sweep, "sweep", fake_dispatch)
    monkeypatch.setattr(worker.reconcile, "sweep", fake_reconcile)

    result = worker.dispatch(SCHEDULED_EVENT, f"{FUNCTION_ARN}:vcs-run-reconcile", settings=settings)

    assert result == {**RECONCILED, "dispatch": DISPATCHED}
    assert swept == [("dispatch", settings), ("reconcile", settings)]


def test_the_drift_schedule_runs_only_the_drift_sweep(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    """The input the drift rule sends reaches the drift sweep, and neither of the other two."""
    counts = {"due": 1, "started": 1, "skipped": 0, "failed": 0, "deferred": 0}

    def unexpected(**_kwargs: Any) -> dict[str, int]:
        """Fail a sweep the drift schedule must not run."""
        pytest.fail("the drift schedule ran another sweep")

    monkeypatch.setattr(worker.drift_sweep, "sweep", lambda **_kwargs: counts)
    monkeypatch.setattr(worker.dispatch_sweep, "sweep", unexpected)
    monkeypatch.setattr(worker.reconcile, "sweep", unexpected)
    event = {"source": "aws.events", "detail-type": "drift-sweep"}

    assert worker.dispatch(event, f"{FUNCTION_ARN}:vcs-run-reconcile", settings=settings) == counts


def test_a_failed_dispatch_sweep_still_reconciles(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    """The VCS sweep runs and the invocation still fails when the dispatch sweep raises."""
    reconciled: list[Settings] = []

    def failing(*, settings: Settings) -> dict[str, int]:
        """Raise as a throttled table read would."""
        raise RuntimeError(settings.ENVIRONMENT)

    def fake_reconcile(*, settings: Settings) -> dict[str, int]:
        """Record the reconcile sweep and answer fixed counts."""
        reconciled.append(settings)
        return RECONCILED

    monkeypatch.setattr(worker.dispatch_sweep, "sweep", failing)
    monkeypatch.setattr(worker.reconcile, "sweep", fake_reconcile)

    with pytest.raises(RuntimeError):
        worker.dispatch(SCHEDULED_EVENT, f"{FUNCTION_ARN}:vcs-run-reconcile", settings=settings)
    assert reconciled == [settings]


def test_the_schedule_and_the_batches_never_cross(monkeypatch: pytest.MonkeyPatch) -> None:
    """A batch on the reconcile alias, or a scheduled event on a batch alias, raises before any sweep."""
    monkeypatch.setattr(worker.reconcile, "sweep", lambda **_kwargs: pytest.fail("swept"))

    with pytest.raises(worker.UnexpectedEventSourceError):
        worker.handler({"Records": [_cleanup("m-1")]}, _context("vcs-run-reconcile"))
    with pytest.raises(worker.UnexpectedEventSourceError):
        worker.handler({"source": "aws.s3"}, _context("vcs-run-reconcile"))
    with pytest.raises(worker.UnexpectedEventSourceError):
        worker.handler(SCHEDULED_EVENT, _context("vcs-run-reports"))


@pytest.mark.usefixtures("settings")
def test_a_batch_goes_to_the_consumer_its_alias_names() -> None:
    """A cleanup is handled through the cleanup alias and fails through the registry's."""
    event = {"Records": [_cleanup("m-1")]}

    assert _failed(worker.handler(event, _context("workspace-cleanup"))) == []
    assert _failed(worker.handler(event, _context("registry-ingest"))) == ["m-1"]


def test_the_registry_alias_reaches_the_registry_consumer(caplog: pytest.LogCaptureFixture) -> None:
    """The registry's batch summary is logged, so the registry loop handled it."""
    with caplog.at_level(logging.INFO):
        worker.handler({"Records": [_sqs("m-1", {"kind": "nonsense"})]}, _context("registry-ingest"))

    events = {getattr(record, "event", None) for record in caplog.records}
    assert "registry.events.batch" in events
    assert "runs.events.batch" not in events


@pytest.mark.usefixtures("settings")
def test_only_the_failing_records_are_retried() -> None:
    """A partial failure names the record that raised and only that one."""
    event = {"Records": [_cleanup("m-1"), _sqs("m-2", {"kind": "nonsense"}), _cleanup("m-3")]}

    assert _failed(worker.handler(event, _context("workspace-cleanup"))) == ["m-2"]


@pytest.mark.usefixtures("settings")
def test_a_stream_batch_reaches_the_runs_stream_consumers() -> None:
    """Records from the runs table's stream are handled through the reports alias."""
    event = {"Records": [_stream("1"), _stream("2", "INSERT")]}

    assert _failed(worker.handler(event, _context("vcs-run-reports"))) == []


@pytest.mark.usefixtures("settings")
def test_an_empty_batch_retries_nothing() -> None:
    """A batch with no records is acknowledged."""
    assert worker.handler({"Records": []}, _context("run-confirmations")) == {"batchItemFailures": []}


@pytest.mark.parametrize("alias", ["live", "$LATEST", "registry", "", None])
def test_an_unknown_or_missing_alias_is_refused(alias: str | None) -> None:
    """An invocation through no consumer's alias raises, so the whole batch is retried."""
    with pytest.raises(worker.UnknownAliasError):
        worker.handler({"Records": [_cleanup("m-1")]}, _context(alias))


def test_a_record_from_the_wrong_kind_of_source_is_refused() -> None:
    """A queue message on the stream's alias, or a stream record on a queue's, raises."""
    with pytest.raises(worker.UnexpectedEventSourceError):
        worker.handler({"Records": [_cleanup("m-1")]}, _context("vcs-run-reports"))
    with pytest.raises(worker.UnexpectedEventSourceError):
        worker.handler({"Records": [_stream("1")]}, _context("run-notifications"))


def test_a_refused_batch_changes_nothing_first(settings: Settings) -> None:
    """The source check runs over every record before any is handled."""
    event = {"Records": [_stream("1"), _cleanup("m-1")]}

    with pytest.raises(worker.UnexpectedEventSourceError):
        worker.dispatch(event, f"{FUNCTION_ARN}:vcs-run-reports", settings=settings)


@pytest.mark.parametrize(
    ("arn", "alias"),
    [
        (f"{FUNCTION_ARN}:vcs-ingest", "vcs-ingest"),
        (f"{FUNCTION_ARN}:$LATEST", "$LATEST"),
        (FUNCTION_ARN, ""),
    ],
)
def test_the_alias_is_the_arns_qualifier(arn: str, alias: str) -> None:
    """The qualifier is read from the ninth part of the ARN, or is empty without one."""
    assert worker.invoked_alias(arn) == alias
