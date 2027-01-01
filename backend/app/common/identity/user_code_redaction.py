"""Keep a device login's user code out of this service's own spans.

`GET /api/auth/device?user_code=...` is the page where a person approves a device login,
so its server span carries the code they are about to approve. The shared package's URL
redaction does not know the parameter, and a user code is too short for it to be caught
by its shape. This module goes away once `webbpulse.url_redaction` lists `user_code` (PLAT-1051).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from webbpulse.url_redaction import REDACTED

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

_USER_CODE: Final = re.compile(r"(user(?:_|%5F)code(?:=|%3D))[^&#\s]+", re.IGNORECASE)


def redact_user_codes(text: str) -> str:
    """Replace the value of every `user_code` parameter in a URL or query string.

    Args:
        text: A URL, a query string or any text quoting one, percent-encoded or not.

    Returns:
        The text with each user code replaced by the shared package's `REDACTED` marker.
    """
    return _USER_CODE.sub(lambda match: f"{match.group(1)}{REDACTED}", text)


class UserCodeSpanMiddleware:
    """Redact user codes on the request's server span before it can be exported."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap an application.

        Args:
            app: The ASGI application to serve.
        """
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Rewrite the current span's attributes, then serve the request.

        Args:
            scope: The ASGI scope, left untouched so the route still reads the code.
            receive: The ASGI receive channel.
            send: The ASGI send channel.
        """
        if scope["type"] == "http":
            span = trace.get_current_span()
            if isinstance(span, ReadableSpan) and span.is_recording():
                for key, value in dict(span.attributes or {}).items():
                    if isinstance(value, str) and (redacted := redact_user_codes(value)) != value:
                        span.set_attribute(key, redacted)
        await self.app(scope, receive, send)
