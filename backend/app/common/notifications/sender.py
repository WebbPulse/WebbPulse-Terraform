"""The one HTTP POST a notification delivery makes, guarded against reaching inside.

A generic webhook URL is chosen by whoever configures it, so the POST goes through
`webbpulse.http.safe_client`: the host is resolved once, any answer that is not a
public unicast address refuses the delivery, the connection is pinned to the checked
address with the original host as the TLS server name and `Host` header, and
redirects are never followed.

IPv4 addresses are tried before IPv6 ones and a refused connection falls through to
the next checked address, since Lambda outside a VPC has no IPv6 egress and many
receivers, Lambda function URLs among them, are dual-stack.

No error raised here or recorded from here quotes the URL, since its path is the
credential for Slack and Discord.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import httpx
from webbpulse.http import parse_retry_after
from webbpulse.http.safe_client import (
    SafeHttpError,
    category_for_response,
    classify,
    parse_destination,
    safe_client,
    system_resolver,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from webbpulse.http.safe_client import ErrorCategory, HostTransportFactory

TIMEOUT_SECONDS: Final = 10.0
"""Slack and Discord answer in well under a second; a slow generic receiver gets ten."""

EXCERPT_CHARACTERS: Final = 512
"""How much of a receiver's answer is kept to show beside the last delivery."""

READ_LIMIT_BYTES: Final = 4096

USER_AGENT: Final = "WebbPulse-Terraform-Notifications/1.0"

BLOCKED_ADDRESS: Final = "blocked_address"
DNS_FAILED: Final = "dns_failed"
TIMEOUT: Final = "timeout"
CONNECTION_FAILED: Final = "connection_failed"
TLS_ERROR: Final = "tls_error"
REDIRECT_REFUSED: Final = "redirect_refused"
INVALID_URL: Final = "invalid_url"
HTTP_ERROR: Final = "http_error"

RETRYABLE_ERRORS: Final = frozenset({DNS_FAILED, TIMEOUT, CONNECTION_FAILED, TLS_ERROR})
"""Faults a later attempt may not hit. A blocked address or a refused redirect will recur."""

STORED_ERRORS: Final[Mapping[ErrorCategory, str]] = {
    "invalid_url": INVALID_URL,
    "non_public": BLOCKED_ADDRESS,
    "dns_failure": DNS_FAILED,
    "timeout": TIMEOUT,
    "too_large": HTTP_ERROR,
    "connection_failed": CONNECTION_FAILED,
    "tls_error": TLS_ERROR,
    "redirect_refused": REDIRECT_REFUSED,
    "http_error": HTTP_ERROR,
}
"""The shared client's failure categories as this plane stores them on a delivery.

The stored strings predate the shared client and are kept, so a delivery recorded
before the move reads the same as one recorded after it."""


@dataclass(frozen=True)
class SendResult:
    """The outcome of one POST: the receiver's status, or the category of what failed."""

    status_code: int | None
    error: str | None = None
    response_excerpt: str | None = None
    retry_after: int | None = None

    @property
    def ok(self) -> bool:
        """Whether the receiver accepted the delivery."""
        return self.status_code is not None and HTTPStatus.OK <= self.status_code < HTTPStatus.MULTIPLE_CHOICES

    @property
    def retryable(self) -> bool:
        """Whether a later attempt could succeed: a transient fault, a 429 or a 5xx."""
        if self.status_code is None:
            return self.error in RETRYABLE_ERRORS
        return self.status_code == HTTPStatus.TOO_MANY_REQUESTS or self.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR


def resolve(host: str, port: int) -> Sequence[str]:
    """Every address the host resolves to, through the system resolver. Patched in tests.

    Args:
        host: The host name.
        port: The port the connection will use.

    Returns:
        The address texts, in the resolver's order.
    """
    return system_resolver(host, port)


def _transport() -> httpx.BaseTransport | None:
    """The transport each checked address is reached through, the shared client's own when `None`. Patched in tests."""
    return None


def _transport_for_host() -> HostTransportFactory | None:
    """The per-host transport factory handed to the shared client, from `_transport`."""
    transport = _transport()
    if transport is None:
        return None
    return lambda _host: transport


def _retry_after(response: httpx.Response) -> int | None:
    """Whole seconds a response's `Retry-After` asks for, rounded up, or `None`.

    Args:
        response: The receiver's answer.

    Returns:
        The wait `webbpulse.http.parse_retry_after` reads from either header form, rounded
        up so an SQS delay never undercuts it, or `None` when the header is absent or invalid.
    """
    seconds = parse_retry_after(response)
    return None if seconds is None else math.ceil(seconds)


def _excerpt(response: httpx.Response) -> str | None:
    """The start of a streamed response body, read no further than `READ_LIMIT_BYTES`.

    Args:
        response: The receiver's answer, not yet read.

    Returns:
        Up to `EXCERPT_CHARACTERS` of the decoded body, or `None` when it is empty.
    """
    raw = b""
    for chunk in response.iter_bytes():
        raw += chunk
        if len(raw) >= READ_LIMIT_BYTES:
            break
    return raw.decode("utf-8", errors="replace")[:EXCERPT_CHARACTERS].strip() or None


def _result(response: httpx.Response) -> SendResult:
    """The outcome a receiver's answer stands for, with its excerpt and `Retry-After`.

    Args:
        response: The receiver's answer, not yet read.

    Returns:
        The result; a refused redirect keeps no excerpt.
    """
    category = category_for_response(response)
    if category == "redirect_refused":
        return SendResult(status_code=response.status_code, error=REDIRECT_REFUSED)
    return SendResult(
        status_code=response.status_code,
        error=None if category is None else STORED_ERRORS[category],
        response_excerpt=_excerpt(response),
        retry_after=_retry_after(response),
    )


def post(url: str, body: bytes, headers: Mapping[str, str]) -> SendResult:
    """POST `body` to `url` and report what happened, never raising for a network fault.

    Args:
        url: The receiver's URL, which must be `https` to a public host.
        body: The JSON payload.
        headers: Extra request headers, such as a signature.

    Returns:
        The receiver's status, or the stored category of what failed.
    """
    request_headers = {"Content-Type": "application/json", **headers}
    try:
        parse_destination(url)
        with (
            safe_client(
                max_redirects=0,
                max_bytes=None,
                deadline_seconds=TIMEOUT_SECONDS,
                resolver=resolve,
                prefer_ipv4=True,
                headers={"User-Agent": USER_AGENT},
                transport_for_host=_transport_for_host(),
            ) as client,
            client.stream("POST", url, content=body, headers=request_headers) as response,
        ):
            return _result(response)
    except (SafeHttpError, httpx.HTTPError) as error:
        return SendResult(status_code=None, error=STORED_ERRORS[classify(error)])
    except httpx.InvalidURL:
        return SendResult(status_code=None, error=INVALID_URL)


__all__ = [
    "BLOCKED_ADDRESS",
    "CONNECTION_FAILED",
    "DNS_FAILED",
    "HTTP_ERROR",
    "INVALID_URL",
    "REDIRECT_REFUSED",
    "STORED_ERRORS",
    "TIMEOUT",
    "TLS_ERROR",
    "SendResult",
    "post",
    "resolve",
]
