"""The sender reads a receiver's `Retry-After` as whole seconds the queue delay may not undercut."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from app.common.notifications import delivery, sender

URL = "https://receiver.example.com/hook"
ADDRESS = "44.229.211.1"


def _answer(monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]) -> sender.SendResult:
    """POST once to a receiver that answers 429 with `headers`.

    Args:
        monkeypatch: The test's monkeypatch.
        headers: The response headers the receiver sends.

    Returns:
        The sender's result.
    """
    monkeypatch.setattr(sender, "resolve", lambda *_args, **_kwargs: [ADDRESS])
    monkeypatch.setattr(
        sender,
        "_transport",
        lambda: httpx.MockTransport(lambda *_args, **_kwargs: httpx.Response(429, headers=headers)),
    )
    return sender.post(URL, b"{}", {})


@pytest.mark.parametrize(
    ("value", "expected"),
    [("120", 120), (" 45 ", 45), ("0", 0), ("1.5", 2)],
)
def test_delta_seconds_are_read_and_rounded_up(monkeypatch: pytest.MonkeyPatch, value: str, expected: int) -> None:
    """A delta-seconds header, fractional ones included, becomes whole seconds rounded up."""
    result = _answer(monkeypatch, {"Retry-After": value})
    assert result.retryable
    assert result.retry_after == expected


def test_an_http_date_is_read_as_the_seconds_until_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """An HTTP-date in the future waits until then, never less."""
    when = datetime.now(UTC) + timedelta(seconds=300)
    result = _answer(monkeypatch, {"Retry-After": format_datetime(when, usegmt=True)})
    assert result.retry_after is not None
    assert 295 <= result.retry_after <= 300


def test_a_past_http_date_asks_for_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A date already gone is zero, which leaves the schedule's own delay in force."""
    result = _answer(monkeypatch, {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    assert result.retry_after == 0
    assert delivery.retry_delay(1, result.retry_after) == delivery.RETRY_DELAYS_SECONDS[0]


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "soon"}, {"Retry-After": "-5"}])
def test_an_absent_or_unreadable_header_is_none(monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]) -> None:
    """No header, a word, or a negative number asks for nothing."""
    assert _answer(monkeypatch, headers).retry_after is None
