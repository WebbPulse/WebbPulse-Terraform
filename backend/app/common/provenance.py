"""Who created a record and with which credential, stored on the record itself.

A config version carries `created_by`: the principal, the kind of credential it
presented, that credential's id and the surface it came through. The id is the
handle a person revokes the credential by (an API key's `key_id`, a session's
`jti`, a device grant's `sid`, a webhook's delivery id), never the secret, so a
forensic read can name the exact key or session that put code on the plane.

A run carries the same `created_by`, and `status_moved_by` for a confirm,
discard or cancel a signed-in request made, so the audit trail of its status
changes can name the credential behind each one.

Resolving an API key's id reads its row, and that read is best effort: a failure
records an empty id rather than failing the write it describes.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final, Literal, TypedDict

from webbpulse.identity.api_keys import verify
from webbpulse.identity.device_liveness import DEVICE_GRANT_CLAIM
from webbpulse.identity.scopes import bearer_credential, is_api_key_actor

from .core.auth import api_key_store, is_run_api_claims

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi import Request

    from .composition.settings import Settings

_log = logging.getLogger(__name__)

PROVENANCE_FIELD: Final = "created_by"
"""The attribute a record's provenance is stored under."""

MOVED_BY_FIELD: Final = "status_moved_by"
"""The attribute naming who made a run's latest status move on a signed-in request, and to which status."""

TFE_PREFIX: Final = "/api/v2"
"""The path prefix the Terraform CLI and go-tfe call, which marks the surface as the CLI."""

DEVICE_GRANT_VALUE: Final = "device"
"""The `grant` claim a device login's access token carries."""

TokenType = Literal[
    "api_key",
    "run_token",
    "session",
    "device_grant",
    "github_webhook",
    "github_workflow",
    "run_trigger",
    "aws_connect",
    "drift_detection",
]
"""The kind of credential a principal presented, or the system path that acted for none."""

Surface = Literal["api", "cli", "web", "system"]
"""Where the request came in: the v1 API, the Terraform CLI's `tfe.v2` surface, the web app, or a consumer."""


class Provenance(TypedDict):
    """Who created a record, the credential they presented and the surface it came through."""

    principal: str
    token_type: TokenType
    token_id: str
    surface: Surface


def _key_id(request: Request, *, settings: Settings | None) -> str:
    """The presented API key's revoke handle, or `""` when it cannot be read back.

    The key verified once already on the way in; it is verified again here rather than
    looked up by hash alone, so a row that no longer matches answers nothing.
    """
    presented = bearer_credential(request)
    if not presented:
        return ""
    try:
        record = verify(presented, api_key_store(settings))
    except Exception:  # noqa: BLE001
        _log.warning("provenance_key_unreadable")
        return ""
    return record.revoke_handle if record is not None else ""


def _surface(request: Request | None, token_type: TokenType) -> Surface:
    """The surface a request came through: the CLI on `tfe.v2`, the web for a session, else the API."""
    path = request.url.path if request is not None else ""
    if path.startswith(TFE_PREFIX):
        return "cli"
    if token_type in {"session", "device_grant"}:
        return "web"
    return "api"


def from_request(
    request: Request | None,
    claims: Mapping[str, Any] | None,
    *,
    settings: Settings | None = None,
) -> Provenance:
    """The provenance of a record a signed-in request is creating.

    Args:
        request: The request, whose bearer names an API key and whose path names the surface.
        claims: The request's verified claims.
        settings: The settings the API keys table is read through, the process's own when `None`.

    Returns:
        The subject, the credential kind and id, and the surface. A run's API token is
        `run_token`, any other `wpk_` key `api_key`, a device login `device_grant` and any
        other signed-in token `session`.
    """
    current = claims or {}
    principal = str(current.get("sub", "") or "").strip() or "unknown"
    kind: TokenType
    if is_api_key_actor(current):
        kind = "run_token" if is_run_api_claims(current) else "api_key"
        token_id = _key_id(request, settings=settings) if request is not None else ""
    elif str(current.get(DEVICE_GRANT_CLAIM, "") or "") == DEVICE_GRANT_VALUE:
        kind = "device_grant"
        token_id = str(current.get("sid", "") or "")
    else:
        kind = "session"
        token_id = str(current.get("jti", "") or current.get("sid", "") or "")
    return Provenance(principal=principal, token_type=kind, token_id=token_id, surface=_surface(request, kind))


class MovedBy(Provenance):
    """Who moved a run to `to` on a signed-in request, written in the same update as the status."""

    to: str


def moved_by(status: str, who: Provenance) -> MovedBy:
    """The record of a status move a signed-in request made, stored beside the status it set.

    The status is kept with the principal so a later write the state machine makes,
    which leaves this attribute in place, is never credited to the same person.

    Args:
        status: The status the request moved the run to.
        who: The provenance of the request that moved it.

    Returns:
        The provenance with the status it applies to.
    """
    return MovedBy(
        principal=who["principal"],
        token_type=who["token_type"],
        token_id=who["token_id"],
        surface=who["surface"],
        to=status,
    )


def system(principal: str, token_type: TokenType, token_id: str) -> Provenance:
    """The provenance of a record a consumer creates on no signed-in request.

    Args:
        principal: Who the consumer acted for, such as a GitHub login, or the consumer itself.
        token_type: The system path, such as `github_webhook`.
        token_id: What identifies that one occurrence, such as a webhook's delivery id.

    Returns:
        The provenance, on the `system` surface.
    """
    return Provenance(principal=principal or "unknown", token_type=token_type, token_id=token_id, surface="system")


__all__ = [
    "MOVED_BY_FIELD",
    "PROVENANCE_FIELD",
    "MovedBy",
    "Provenance",
    "Surface",
    "TokenType",
    "from_request",
    "moved_by",
    "system",
]
