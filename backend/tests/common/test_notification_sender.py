"""The notification sender's address choice for dual-stack receivers, and what it refuses."""

from __future__ import annotations

import httpx
import pytest

from app.common.notifications import sender

URL = "https://receiver.example.com/hook?token=t"
IPV6 = "2600:1f14:50b:9a01::1"
IPV4_HIGH = "52.42.98.59"
IPV4_LOW = "44.229.211.1"


def _transport(monkeypatch: pytest.MonkeyPatch, unreachable: set[str]) -> list[str]:
    """Answer 200 from every address except `unreachable`, recording the hosts tried."""
    tried: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the connection to an unreachable address, else answer."""
        tried.append(request.url.host)
        if request.url.host in unreachable:
            msg = "[Errno 97] Address family not supported by protocol"
            raise httpx.ConnectError(msg, request=request)
        return httpx.Response(200, text="ok")

    monkeypatch.setattr(sender, "_transport", lambda: httpx.MockTransport(handler))
    return tried


def test_ipv4_is_tried_before_ipv6(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dual-stack answer connects over IPv4 first, whatever the string order."""
    monkeypatch.setattr(sender, "resolve", lambda *_args, **_kwargs: sorted([IPV6, IPV4_HIGH, IPV4_LOW]))
    tried = _transport(monkeypatch, unreachable={IPV6})

    result = sender.post(URL, b"{}", {})

    assert result.ok
    assert tried == [IPV4_LOW]


def test_a_refused_connection_falls_through_to_the_next_checked_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """When one address cannot be reached the next checked one is tried."""
    monkeypatch.setattr(sender, "resolve", lambda *_args, **_kwargs: [IPV4_LOW, IPV6])
    tried = _transport(monkeypatch, unreachable={IPV4_LOW})

    result = sender.post(URL, b"{}", {})

    assert result.ok
    assert tried == [IPV4_LOW, IPV6]


def test_every_address_unreachable_is_a_retryable_connection_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no address reachable the outcome is `connection_failed`, which a retry may clear."""
    monkeypatch.setattr(sender, "resolve", lambda *_args, **_kwargs: [IPV4_LOW, IPV6])
    tried = _transport(monkeypatch, unreachable={IPV4_LOW, IPV6})

    result = sender.post(URL, b"{}", {})

    assert result.status_code is None
    assert result.error == sender.CONNECTION_FAILED
    assert result.retryable
    assert tried == [IPV4_LOW, IPV6]


def test_one_private_address_blocks_the_whole_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A private address anywhere in the answer refuses the delivery before any connection."""
    monkeypatch.setattr(sender, "resolve", lambda *_args, **_kwargs: [IPV4_LOW, "10.0.0.5"])
    tried = _transport(monkeypatch, unreachable=set())

    result = sender.post(URL, b"{}", {})

    assert result.error == sender.BLOCKED_ADDRESS
    assert tried == []


def test_the_host_header_names_the_receiver_not_the_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pinned address carries the original host, so the receiver routes it."""
    monkeypatch.setattr(sender, "resolve", lambda *_args, **_kwargs: [IPV4_LOW])
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the request."""
        seen.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(sender, "_transport", lambda: httpx.MockTransport(handler))

    assert sender.post(URL, b"{}", {}).ok
    assert seen[0].headers["host"] == "receiver.example.com"
    assert seen[0].url.query == b"token=t"


@pytest.mark.parametrize(
    ("url", "error"),
    [
        ("https://[::ffff:169.254.169.254]/latest", sender.BLOCKED_ADDRESS),
        ("https://2130706433/hook", sender.INVALID_URL),
        ("http://receiver.example.com/hook", sender.INVALID_URL),
    ],
)
def test_an_unsafe_url_is_refused_before_any_connection(monkeypatch: pytest.MonkeyPatch, url: str, error: str) -> None:
    """A mapped metadata address, a numeric host or plain HTTP never reaches the network."""
    tried = _transport(monkeypatch, unreachable=set())

    result = sender.post(url, b"{}", {})

    assert result.status_code is None
    assert result.error == error
    assert not result.retryable
    assert tried == []


def test_a_name_resolving_to_a_mapped_private_address_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """An IPv4-mapped IPv6 answer carrying the metadata address refuses the delivery."""
    monkeypatch.setattr(sender, "resolve", lambda *_args, **_kwargs: ["::ffff:169.254.169.254"])
    tried = _transport(monkeypatch, unreachable=set())

    result = sender.post(URL, b"{}", {})

    assert result.error == sender.BLOCKED_ADDRESS
    assert tried == []


def test_an_unresolvable_name_is_a_retryable_dns_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name the resolver cannot answer is `dns_failed`, which a later attempt may clear."""

    def fail(*_args: object, **_kwargs: object) -> list[str]:
        """Fail the lookup the way `getaddrinfo` does."""
        message = "Name or service not known"
        raise OSError(message)

    monkeypatch.setattr(sender, "resolve", fail)
    tried = _transport(monkeypatch, unreachable=set())

    result = sender.post(URL, b"{}", {})

    assert result.error == sender.DNS_FAILED
    assert result.retryable
    assert tried == []


def test_a_redirect_is_refused_and_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 3xx is reported as `redirect_refused` with no excerpt, and its location is never fetched."""
    monkeypatch.setattr(sender, "resolve", lambda *_args, **_kwargs: [IPV4_LOW])
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer every request with a redirect inside."""
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://169.254.169.254/"}, text="moved")

    monkeypatch.setattr(sender, "_transport", lambda: httpx.MockTransport(handler))

    result = sender.post(URL, b"{}", {})

    assert result.status_code == 302
    assert result.error == sender.REDIRECT_REFUSED
    assert result.response_excerpt is None
    assert len(seen) == 1


def test_a_long_answer_is_cut_to_the_excerpt(monkeypatch: pytest.MonkeyPatch) -> None:
    """A large error body is read only as far as the excerpt needs, never refused as too large."""
    monkeypatch.setattr(sender, "resolve", lambda *_args, **_kwargs: [IPV4_LOW])
    monkeypatch.setattr(
        sender, "_transport", lambda: httpx.MockTransport(lambda _request: httpx.Response(500, text="x" * 2_000_000))
    )

    result = sender.post(URL, b"{}", {})

    assert result.status_code == 500
    assert result.error == sender.HTTP_ERROR
    assert result.response_excerpt == "x" * sender.EXCERPT_CHARACTERS
