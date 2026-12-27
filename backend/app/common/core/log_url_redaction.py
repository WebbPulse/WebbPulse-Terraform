"""Keep the token of a plan or apply log URL out of this service's own telemetry.

go-tfe reads a log from `/api/v2/{plans,applies}/{id}/logs/{token}` with no bearer, so
whoever holds that path can read the log until the token expires. The server span the
FastAPI instrumentation starts carries the raw URL, and the shared package's error
handlers log the raw path. Both are rewritten here to the route template's `{token}`.

webbpulse 0.237.0 redacts secrets in every span URL and logs route templates instead of
paths (PLAT-956). This module goes away when the backend is bumped to it.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Final

from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

HTTP_LOGGER: Final = "webbpulse.http"
"""The logger the shared package's request log and error handlers write to."""

_LOG_URL: Final = re.compile(r"(/api/v2/(?:plans|applies)/[^/?#\s]+/logs/)[^/?#\s]+")


def redact_log_tokens(text: str) -> str:
    """Replace the token of every plan or apply log URL in a text.

    Args:
        text: A path, a URL or any text quoting one.

    Returns:
        The text with each token replaced by the literal `{token}`.
    """
    return _LOG_URL.sub(r"\1{token}", text)


class LogUrlTokenFilter(logging.Filter):
    """Redact log URL tokens in the string fields a record was given through `extra`."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the record's string fields in place.

        Args:
            record: The record about to be handled.

        Returns:
            Always `True`: a record is redacted, never dropped.
        """
        for name, value in list(record.__dict__.items()):
            if isinstance(value, str):
                setattr(record, name, redact_log_tokens(value))
        return True


class LogUrlSpanMiddleware:
    """Redact log URL tokens on the request's server span before it can be exported."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap an application.

        Args:
            app: The ASGI application to serve.
        """
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Rewrite the current span's URL attributes, then serve the request.

        Args:
            scope: The ASGI scope, left untouched so routing still sees the token.
            receive: The ASGI receive channel.
            send: The ASGI send channel.
        """
        if scope["type"] == "http":
            span = trace.get_current_span()
            if isinstance(span, ReadableSpan) and span.is_recording():
                for key, value in dict(span.attributes or {}).items():
                    if isinstance(value, str) and (redacted := redact_log_tokens(value)) != value:
                        span.set_attribute(key, redacted)
        await self.app(scope, receive, send)


def install_log_filter() -> None:
    """Attach the filter to the shared package's HTTP logger, once per process."""
    logger = logging.getLogger(HTTP_LOGGER)
    if not any(isinstance(existing, LogUrlTokenFilter) for existing in logger.filters):
        logger.addFilter(LogUrlTokenFilter())
