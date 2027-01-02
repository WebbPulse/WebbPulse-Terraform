"""The worker function's Lambda handler, routing each batch by the alias it was invoked through.

The domain functions receive their queues and the runs stream through the Lambda Web
Adapter's single pass-through path, one `/events` route per function. Put in one
process, those routes would collide on that path, so the worker takes the raw batch
instead and hands it to the same `consume_batch` each route calls today.

Every event source mapping targets its own alias of the worker, and so do the
schedules that run the dispatch, VCS reconcile and drift sweeps, so the qualifier of
`context.invoked_function_arn` names the consumer and nothing in the environment has
to. An invocation through any other qualifier, `live` and `$LATEST` included, or one
whose records come from a different kind of source than its alias expects, or a
scheduled event on a batch alias or a batch on the schedule's, raises:
the whole batch is then retried and eventually parked, rather than acknowledged
unhandled.

The identity users stream is not here. It stays on the workspaces function until the
identity purge can be called without the adapter (PLAT-135, PLAT-136).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from typing import Any, Final, Literal, Protocol

from webbpulse.composition import Domain, configure_logging, configure_tracing
from webbpulse.events import event_records

from app.common.composition.settings import Settings, get_settings
from app.common.composition.wiring import SERVICE_NAME_TEMPLATE
from app.domains.registry.consumers import dispatch as registry_dispatch
from app.domains.runs import dispatch_sweep, drift_sweep, reconcile
from app.domains.runs.consumers import dispatch as runs_dispatch

_log = logging.getLogger(__name__)

type EventSourceKind = Literal["aws:sqs", "aws:dynamodb", "aws.events"]
type BatchConsumer = Callable[[Mapping[str, Any], Settings], Mapping[str, Any]]

WORKER: Final = Domain(name="worker", service_name_template=SERVICE_NAME_TEMPLATE)
"""The worker's descriptor, which serves no routes and exists for its service name."""

SQS: Final[EventSourceKind] = "aws:sqs"
DYNAMODB: Final[EventSourceKind] = "aws:dynamodb"
SCHEDULE: Final[EventSourceKind] = "aws.events"
"""The `source` an EventBridge scheduled event carries, at the top level rather than per record."""

ALIAS_ARN_PARTS: Final = 8
"""Colon separated parts of a qualified function ARN: `arn:aws:lambda:<region>:<account>:function:<name>:<alias>`."""


class LambdaContext(Protocol):
    """The part of the Lambda context object the handler reads."""

    @property
    def invoked_function_arn(self) -> str:
        """The ARN the function was invoked through, qualified by the alias when there is one."""
        ...


class UnknownAliasError(Exception):
    """The function was invoked through a qualifier that names no consumer."""


class UnexpectedEventSourceError(Exception):
    """A record came from a different kind of source than its alias consumes."""


def _runs(event: Mapping[str, Any], settings: Settings) -> Mapping[str, Any]:
    """Hand one batch to the runs consumers.

    Args:
        event: One SQS or DynamoDB stream batch.
        settings: The worker's settings.

    Returns:
        The runs consumers' `batchItemFailures` envelope.
    """
    return runs_dispatch.consume_batch(event, settings=settings)


def _registry(event: Mapping[str, Any], settings: Settings) -> Mapping[str, Any]:
    """Hand one batch to the registry ingest consumers.

    Args:
        event: One SQS batch.
        settings: The worker's settings.

    Returns:
        The registry consumers' `batchItemFailures` envelope.
    """
    return registry_dispatch.consume_batch(event, settings=settings)


def _reconcile(event: Mapping[str, Any], settings: Settings) -> Mapping[str, Any]:
    """Run the drift sweep for its own scheduled event, and the dispatch and VCS reconcile sweeps for any other.

    The VCS sweep runs even when the dispatch sweep raises, and the invocation then
    still fails, so the error reaches the Lambda error alarm.

    Args:
        event: The EventBridge scheduled event, whose `detail-type` names the drift sweep.
        settings: The worker's settings.

    Returns:
        The drift sweep's counts, or the VCS sweep's with the dispatch sweep's under `dispatch`.
    """
    if event.get("detail-type") == drift_sweep.DETAIL_TYPE:
        return dict(drift_sweep.sweep(settings=settings))
    try:
        dispatched = dispatch_sweep.sweep(settings=settings)
    finally:
        reconciled = reconcile.sweep(settings=settings)
    return {**reconciled, "dispatch": dispatched}


@dataclass(frozen=True, slots=True)
class Route:
    """Where one alias's batches go and which kind of source may feed it."""

    source: EventSourceKind
    consume: BatchConsumer


ROUTES: Final[Mapping[str, Route]] = {
    "run-confirmations": Route(SQS, _runs),
    "run-task-failures": Route(SQS, _runs),
    "vcs-ingest": Route(SQS, _runs),
    "github-webhooks": Route(SQS, _runs),
    "workspace-cleanup": Route(SQS, _runs),
    "aws-connect": Route(SQS, _runs),
    "run-notifications": Route(SQS, _runs),
    "vcs-run-reports": Route(DYNAMODB, _runs),
    "registry-ingest": Route(SQS, _registry),
    "vcs-run-reconcile": Route(SCHEDULE, _reconcile),
}
"""Each worker alias, one per event source mapping, against the consumer it feeds."""


def invoked_alias(invoked_function_arn: str) -> str:
    """The alias qualifier of an invoked function ARN, or an empty string when unqualified.

    Args:
        invoked_function_arn: `context.invoked_function_arn`.

    Returns:
        The qualifier, such as `vcs-ingest`, `live` or `$LATEST`, or `""`.
    """
    parts = invoked_function_arn.split(":")
    if len(parts) != ALIAS_ARN_PARTS:
        return ""
    return parts[-1]


def route_for(invoked_function_arn: str) -> Route:
    """The route the alias an invocation came through names.

    Args:
        invoked_function_arn: `context.invoked_function_arn`.

    Returns:
        That alias's route.

    Raises:
        UnknownAliasError: The ARN carries no qualifier, or one no consumer owns.
    """
    alias = invoked_alias(invoked_function_arn)
    route = ROUTES.get(alias)
    if route is None:
        msg = (
            f"The worker was invoked through {invoked_function_arn!r}, whose qualifier "
            f"{alias or '(none)'!r} names no consumer; expected one of {', '.join(sorted(ROUTES))}."
        )
        raise UnknownAliasError(msg)
    return route


def dispatch(event: Mapping[str, Any], invoked_function_arn: str, *, settings: Settings) -> dict[str, Any]:
    """Hand one batch to the consumer its alias names, returning that consumer's failures.

    Every record is checked against the alias's source kind before any is handled, so a
    misrouted batch changes nothing before it is refused.

    Args:
        event: One SQS or DynamoDB stream batch, or one EventBridge scheduled event.
        invoked_function_arn: `context.invoked_function_arn`.
        settings: The settings the consumers resolve their tables and queues from.

    Returns:
        The `batchItemFailures` envelope the event source mapping retries from, or a
        scheduled sweep's counts.

    Raises:
        UnknownAliasError: The invocation came through no consumer's alias.
        UnexpectedEventSourceError: The event is not from the kind of source the alias consumes.
    """
    route = route_for(invoked_function_arn)
    _check_source(event, route, invoked_function_arn)
    return dict(route.consume(event, settings))


def _check_source(event: Mapping[str, Any], route: Route, invoked_function_arn: str) -> None:
    """Refuse an event that did not come from the kind of source its alias consumes.

    Args:
        event: One batch, or one scheduled event.
        route: The route the invoked alias names.
        invoked_function_arn: `context.invoked_function_arn`.

    Raises:
        UnexpectedEventSourceError: A scheduled event arrived on a batch alias, a batch
            on the schedule's alias, or a record's `eventSource` is not the alias's.
    """
    alias = invoked_alias(invoked_function_arn)
    records = event_records(event)
    if route.source == SCHEDULE:
        if event.get("source") != SCHEDULE or records:
            msg = f"The {alias!r} alias consumes scheduled events, but received {event.get('source')!r}."
            raise UnexpectedEventSourceError(msg)
        return
    if event.get("source") == SCHEDULE:
        msg = f"The {alias!r} alias consumes {route.source} records, but received a scheduled event."
        raise UnexpectedEventSourceError(msg)
    for record in records:
        source = record.get("eventSource")
        if source != route.source:
            msg = f"The {alias!r} alias consumes {route.source} records, but received one from {source!r}."
            raise UnexpectedEventSourceError(msg)


@cache
def _bootstrap() -> None:
    """Configure JSON logging and tracing once per cold start, before the first batch."""
    settings = get_settings()
    configure_logging(settings, service=WORKER.service_name)
    configure_tracing(WORKER, settings)


def handler(event: Mapping[str, Any], context: LambdaContext) -> dict[str, Any]:
    """The worker's Lambda handler, `app.worker.handler.handler`.

    Args:
        event: One SQS or DynamoDB stream batch from an event source mapping.
        context: The Lambda context, whose invoked ARN names the alias.

    Returns:
        The `batchItemFailures` envelope the event source mapping retries from.

    Raises:
        UnknownAliasError: The invocation came through no consumer's alias.
        UnexpectedEventSourceError: A record's `eventSource` is not the alias's.
    """
    _bootstrap()
    try:
        return dispatch(event, context.invoked_function_arn, settings=get_settings())
    except (UnknownAliasError, UnexpectedEventSourceError):
        _log.exception(
            "The worker refused a batch it has no consumer for; the whole batch will be retried.",
            extra={"event": "worker.batch_refused", "invoked_function_arn": context.invoked_function_arn},
        )
        raise


__all__ = [
    "ROUTES",
    "SCHEDULE",
    "WORKER",
    "LambdaContext",
    "Route",
    "UnexpectedEventSourceError",
    "UnknownAliasError",
    "dispatch",
    "handler",
    "invoked_alias",
    "route_for",
]
