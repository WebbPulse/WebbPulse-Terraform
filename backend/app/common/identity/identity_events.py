"""The identity events the control plane records in its audit trail.

`wp-tf login` ends in the package's device grant service writing one grant. That
write is the moment a CLI gains a session, so the package's device grant store tells
this sink after the write lands, and the sink records it as `device_grant.opened`,
naming the person, the client and the scopes and never the refresh hash. The store
delivers best effort: a sink that raises is logged and never fails the grant.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from webbpulse.audit import AuditActor, AuditTarget
from webbpulse.identity import IgnoreIdentityEvents

from app.common import audit

if TYPE_CHECKING:
    from webbpulse.identity import DeviceGrantRecord


class ControlPlaneIdentityEvents(IgnoreIdentityEvents):
    """An `IdentityEventSink` that records each opened device grant and ignores the rest."""

    def on_device_grant_opened(self, record: DeviceGrantRecord) -> None:
        """Record the grant as opened by its user on the CLI.

        Args:
            record: The grant as it was written.
        """
        audit.record(
            audit.DEVICE_GRANT_OPENED,
            request=None,
            claims=None,
            actor=AuditActor(id=record.user_id, kind="user", source="cli"),
            target=AuditTarget(type=audit.DEVICE_GRANT, id=record.grant_id, label=record.client_id),
            payload={"client_id": record.client_id, "scopes": list(record.scopes)},
        )


__all__ = ["ControlPlaneIdentityEvents"]
