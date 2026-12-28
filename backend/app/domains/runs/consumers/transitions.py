"""The transitions consumer: one audit event for every run status change, from the runs stream.

The stream is the one place every status write passes, whether the API, a consumer or
the state machine made it, so the trail of a run's statuses is recorded here rather
than at each writer. An insert is the move into the run's first status, and a modify
counts only when the status itself moved.

Who moved it comes from the row. An insert names the run's `created_by`. A modify
names `status_moved_by` when the same write set it for the status it set, which is
how a confirm, discard or cancel a signed-in request made is told apart from a
later write the state machine made over the same row; any other move is the
plane's own. Only ids are recorded, the credential's type and revoke handle, never
a secret or anything derived from one.

The event id derives from the run, the move and the row's `updated_at`, so a stream
retry writes nothing twice. It never raises: an audit write must not hold the shard
or repeat the consumers that ran before it.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, TypedDict

from webbpulse.audit import SYSTEM_ACTOR, AuditActor, AuditEventExists, AuditTarget
from webbpulse.events import deserialize_image

from app.common import audit, provenance
from app.common.db.tables import RUNS_COLLECTION

from .ingest import deterministic_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    from webbpulse.audit import AuditEvent

    from app.common.composition.settings import Settings

_log = logging.getLogger(__name__)

LOG_EVENT: Final = "runs.transitions.audit_failed"
"""The structured `event` a failed audit write is logged under."""

ACTOR_KINDS: Final[Mapping[str, str]] = {
    "api_key": "api_key",
    "run_token": "run_token",
    "session": "user",
    "device_grant": "user",
}
"""The audit actor kind each signed-in credential type records as; every other type is `system`."""

TOKEN_TYPES: Final[Mapping[str, provenance.TokenType]] = {
    "api_key": "api_key",
    "run_token": "run_token",
    "session": "session",
    "device_grant": "device_grant",
    "github_webhook": "github_webhook",
    "github_workflow": "github_workflow",
    "run_trigger": "run_trigger",
    "aws_connect": "aws_connect",
    "drift_detection": "drift_detection",
}
"""Every credential type a stored provenance may name, by its stored string."""

SURFACES: Final[Mapping[str, provenance.Surface]] = {"api": "api", "cli": "cli", "web": "web", "system": "system"}
"""Every surface a stored provenance may name."""


class Transition(TypedDict):
    """One run status change a stream record shows."""

    run_id: str
    workspace_id: str
    from_status: str | None
    to_status: str
    updated_at: str
    who: provenance.Provenance | None


def _provenance(value: object) -> provenance.Provenance | None:
    """A stored provenance map as a typed one, or `None` when the row holds none."""
    if not isinstance(value, dict) or not value.get("principal"):
        return None
    stored: dict[str, Any] = value
    kind = TOKEN_TYPES.get(str(stored.get("token_type") or ""))
    where = SURFACES.get(str(stored.get("surface") or ""))
    if kind is None or where is None:
        return None
    return provenance.Provenance(
        principal=str(stored["principal"]),
        token_type=kind,
        token_id=str(stored.get("token_id") or ""),
        surface=where,
    )


def _mover(old: Mapping[str, Any], new: Mapping[str, Any]) -> provenance.Provenance | None:
    """Who a modify credits with the move: `status_moved_by` when this write set it for this status."""
    moved = new.get(provenance.MOVED_BY_FIELD)
    if not isinstance(moved, dict) or moved == old.get(provenance.MOVED_BY_FIELD):
        return None
    stored: dict[str, Any] = moved
    if str(stored.get("to") or "") != str(new.get("status") or ""):
        return None
    return _provenance(stored)


def transition(record: Mapping[str, Any]) -> Transition | None:
    """The status change one stream record shows, or `None` when its status did not move.

    Only real run rows count: the semaphore and slot rows share the table but carry no
    `collection`.
    """
    event_name = str(record.get("eventName", ""))
    if event_name not in {"INSERT", "MODIFY"}:
        return None
    new = deserialize_image(record, "NewImage")
    if new.get("collection") != RUNS_COLLECTION or not new.get("run_id") or not new.get("status"):
        return None
    old = deserialize_image(record, "OldImage") if event_name == "MODIFY" else {}
    from_status = str(old["status"]) if old.get("status") else None
    to_status = str(new["status"])
    if event_name == "MODIFY" and from_status == to_status:
        return None
    who = _provenance(new.get(provenance.PROVENANCE_FIELD)) if event_name == "INSERT" else _mover(old, new)
    return Transition(
        run_id=str(new["run_id"]),
        workspace_id=str(new.get("workspace_id") or ""),
        from_status=from_status,
        to_status=to_status,
        updated_at=str(new.get("updated_at") or new.get("created_at") or ""),
        who=who,
    )


def actor_for(who: provenance.Provenance | None) -> AuditActor:
    """The audit actor a move is credited to: the request's principal, or the plane itself."""
    if who is None:
        return SYSTEM_ACTOR
    return AuditActor(id=who["principal"], kind=ACTOR_KINDS.get(who["token_type"], "system"), source=who["surface"])


def _moment(updated_at: str) -> datetime:
    """When the move landed, from the row's `updated_at`, or now when it cannot be read."""
    try:
        parsed = datetime.fromisoformat(updated_at)
    except ValueError:
        return datetime.now(UTC)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def event_for(moved: Transition, *, settings: Settings | None = None) -> AuditEvent:
    """The audit event one status change records, with an id that is the same on every retry.

    Args:
        moved: The status change.
        settings: The settings the recorder is built from, the process's own when `None`.

    Returns:
        The scrubbed event, its id derived from the run, the move and when it landed.

    Raises:
        ValueError: When the event cannot be built, such as an action missing from the catalogue.
    """
    who = moved["who"]
    occurred = _moment(moved["updated_at"])
    seed = f"{moved['run_id']}:{moved['from_status'] or ''}:{moved['to_status']}:{moved['updated_at']}"
    built = audit.recorder(settings).build(
        audit.AUDIT_TENANT,
        audit.RUN_STATUS_CHANGED,
        actor=actor_for(who),
        target=AuditTarget(type=audit.RUN, id=moved["run_id"], label=moved["workspace_id"]),
        payload={
            "run_id": moved["run_id"],
            "workspace_id": moved["workspace_id"],
            "from_status": moved["from_status"],
            "to_status": moved["to_status"],
            "token_type": who["token_type"] if who is not None else "system",
            "token_id": who["token_id"] if who is not None else "",
        },
        occurred_at=occurred,
    )
    event_id = deterministic_id("", int(occurred.timestamp() * 1000), seed)
    return dataclasses.replace(built, event_id=event_id)


def handle_record(record: Mapping[str, Any], *, settings: Settings | None = None) -> AuditEvent | None:
    """Record the status change one stream record shows, never raising.

    Args:
        record: One runs table stream record.
        settings: The settings the audit table is reached through, the process's own when `None`.

    Returns:
        The event stored, or `None` when the record moved no status, the event was already
        stored by an earlier delivery, or the write failed.
    """
    try:
        moved = transition(record)
        if moved is None:
            return None
        event = event_for(moved, settings=settings)
        try:
            return audit.store(settings).append(event)
        except AuditEventExists:
            return None
    except Exception:  # noqa: BLE001
        _log.exception(
            "Recording a run status change failed; the change has no audit event.",
            extra={"event": LOG_EVENT},
        )
        return None


__all__ = [
    "ACTOR_KINDS",
    "LOG_EVENT",
    "SURFACES",
    "TOKEN_TYPES",
    "Transition",
    "actor_for",
    "event_for",
    "handle_record",
    "transition",
]
