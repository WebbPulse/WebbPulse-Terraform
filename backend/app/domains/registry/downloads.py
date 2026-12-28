"""Module archive downloads whose URL is worthless once Terraform has used it.

Terraform prints the location it was given whenever fetching a module fails, so
whatever that location holds ends up in CI logs. It sends no bearer to the location
either, so the location has to carry its own authorization. A presigned S3 URL would
put the function's session token and a replayable signature in those logs.

The location handed out here is relative to the download route and carries a ticket
instead: random, stored only as a hash, bound to one version of one module, spent by
the first request that presents it and dead after `TICKET_TTL`. The function reads the
archive with its own role and answers with the bytes, never with a redirect, because
Terraform prints the URL of a redirect that fails too.

A function response is capped at 6 MB after base64, so an archive over
`MAX_SERVED_BYTES` still gets a presigned URL, live for `service.DOWNLOAD_URL_TTL`.
"""

from __future__ import annotations

import logging
import secrets
import time
from typing import TYPE_CHECKING, Final
from urllib.parse import urlencode

from webbpulse.identity.storage import hash_token

from app.common.composition.settings import Settings, get_settings
from app.common.db import repositories

from . import service

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Mapping

_log = logging.getLogger(__name__)

TICKET_PK_PREFIX: Final = "DOWNLOAD#"
TICKET_SK: Final = "DOWNLOAD"
TICKET_BYTES: Final = 32
TICKET_TTL: Final = 60
"""Seconds between Terraform being handed the location and starting to fetch it."""

MAX_SERVED_BYTES: Final = 4_500_000
"""The largest archive whose base64 form still fits a buffered function response."""


class InvalidTicketError(Exception):
    """The ticket is unknown, spent, expired or was issued for another module version."""


def _ticket_key(ticket: str) -> dict[str, str]:
    """The key of one ticket's row, which holds only the ticket's hash."""
    return {"pk": TICKET_PK_PREFIX + hash_token(ticket), "sk": TICKET_SK}


def location(namespace: str, name: str, provider: str, version: str, *, settings: Settings | None = None) -> str:
    """Where Terraform fetches one published version's archive from.

    `archive=tar.gz` tells Terraform's getter how to unpack a path with no extension.

    Args:
        namespace: The module's namespace.
        name: The module's name.
        provider: The module's provider.
        version: The published version.
        settings: The settings to use in place of the process's own.

    Returns:
        A location relative to the download route, or a presigned URL for an archive
        too large for the function to answer with.

    Raises:
        RegistryModuleNotFoundError: The version does not exist or is not published.
    """
    resolved = settings or get_settings()
    size = service.archive_size(namespace, name, provider, version, settings=resolved)
    if size > MAX_SERVED_BYTES:
        _log.warning(
            "module archive is too large to serve, answering with a presigned url",
            extra={
                "event": "registry.module_download_presigned",
                "source": f"{namespace}/{name}/{provider}",
                "version": version,
                "size_bytes": size,
            },
        )
        return service.download_url(namespace, name, provider, version, settings=resolved)
    ticket = secrets.token_urlsafe(TICKET_BYTES)
    repositories.registry(resolved).put(
        {
            **_ticket_key(ticket),
            "module_pk": service.module_pk(namespace, name, provider),
            "version": version,
            "expires_at": int(time.time()) + TICKET_TTL,
        }
    )
    return "./download?" + urlencode({"archive": "tar.gz", "token": ticket})


def _spend(ticket: str, settings: Settings) -> Mapping[str, object]:
    """Delete one ticket and return its row, so only one request can ever hold it.

    Raises:
        InvalidTicketError: No such ticket is stored.
    """
    response = repositories.registry(settings).table.delete_item(Key=_ticket_key(ticket), ReturnValues="ALL_OLD")
    row = response.get("Attributes")
    if not row:
        raise InvalidTicketError
    return row


def redeem(  # noqa: PLR0913
    ticket: str, namespace: str, name: str, provider: str, version: str, *, settings: Settings | None = None
) -> bytes:
    """Spend a ticket for the archive it was issued for.

    The expiry is checked here because DynamoDB deletes expired rows late.

    Args:
        ticket: The ticket from the location.
        namespace: The requested module's namespace.
        name: The requested module's name.
        provider: The requested module's provider.
        version: The requested version.
        settings: The settings to use in place of the process's own.

    Returns:
        The archive's bytes.

    Raises:
        InvalidTicketError: The ticket does not admit this request.
        RegistryModuleNotFoundError: The version is no longer published.
    """
    resolved = settings or get_settings()
    row = _spend(ticket, resolved)
    issued_for = (row.get("module_pk"), row.get("version"))
    if issued_for != (service.module_pk(namespace, name, provider), version):
        raise InvalidTicketError
    if int(str(row.get("expires_at", 0))) <= time.time():
        raise InvalidTicketError
    return service.archive(namespace, name, provider, version, settings=resolved)


__all__ = [
    "MAX_SERVED_BYTES",
    "TICKET_PK_PREFIX",
    "TICKET_TTL",
    "InvalidTicketError",
    "location",
    "redeem",
]
