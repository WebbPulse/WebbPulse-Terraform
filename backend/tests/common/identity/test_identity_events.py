"""Device grants recorded in the audit trail through the package's identity event sink.

The store is built the way the identity glue builds it, so a grant written by the
device flow lands one `device_grant.opened` row, and a sink that fails is the store's
problem to swallow rather than the grant's.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from webbpulse.audit import AuditQuery
from webbpulse.dynamodb import Repository
from webbpulse.identity import DEVICE_GRANTS_TABLE, DeviceGrantRecord, DynamoDeviceGrantStore

from app.common import audit
from app.common.composition import settings as settings_module
from app.common.db.identity_tables import identity_table_prefix
from app.common.identity.identity_events import ControlPlaneIdentityEvents

if TYPE_CHECKING:
    from webbpulse.audit import AuditEvent

GRANT_ID = "grant-audited"
USER_ID = "user-device"
CLIENT_ID = "wp-tf"
SCOPES = ("workspaces:read", "runs:write")


@pytest.fixture
def store(identity_tables: str) -> DynamoDeviceGrantStore:
    """The device grant store over the identity tables, told of grants by the control plane's sink."""
    del identity_tables
    settings = settings_module.get_settings()
    repository = Repository(
        DEVICE_GRANTS_TABLE,
        prefix=identity_table_prefix(settings),
        region_name=settings.AWS_REGION_NAME or None,
        endpoint_url=settings.dynamodb_endpoint_url,
    )
    return DynamoDeviceGrantStore(repository, events=ControlPlaneIdentityEvents())


def _grant() -> DeviceGrantRecord:
    """A live device grant for the test user."""
    return DeviceGrantRecord(
        grant_id=GRANT_ID,
        user_id=USER_ID,
        client_id=CLIENT_ID,
        scopes=SCOPES,
        created_at=datetime.now(UTC).isoformat(),
        expires_at=int(time.time()) + 3600,
        refresh_hash="refresh-hash",
    )


def _opened() -> list[AuditEvent]:
    """Every `device_grant.opened` event in the trail."""
    query = AuditQuery(action=audit.DEVICE_GRANT_OPENED)
    return audit.store().list_events(audit.AUDIT_TENANT, query, limit=10).events


def test_a_written_grant_is_recorded_as_opened_by_its_user_on_the_cli(store: DynamoDeviceGrantStore) -> None:
    """One row names the person, the client and the scopes, and never the refresh hash."""
    store.put(_grant())

    [event] = _opened()
    assert event.actor.id == USER_ID
    assert event.actor.kind == "user"
    assert event.actor.source == "cli"
    assert event.target.type == audit.DEVICE_GRANT
    assert event.target.id == GRANT_ID
    assert event.target.label == CLIENT_ID
    assert event.payload == {"client_id": CLIENT_ID, "scopes": list(SCOPES)}
    assert "refresh-hash" not in repr(event)


def test_a_failing_sink_does_not_fail_the_grant(store: DynamoDeviceGrantStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The grant is written and readable even when recording it raises."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        """Fail the way an unreachable audit table would."""
        message = "audit table unreachable"
        raise RuntimeError(message)

    monkeypatch.setattr(audit, "record", refuse)

    store.put(_grant())

    written = store.get(GRANT_ID)
    assert written is not None
    assert written.user_id == USER_ID
    assert _opened() == []
