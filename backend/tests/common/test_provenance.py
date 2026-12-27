"""How a request's claims become a record's provenance."""

from __future__ import annotations

from webbpulse.identity.api_keys import ACTOR_API_KEY, ACTOR_CLAIM

from app.common import provenance


def test_a_session_is_named_by_its_token_id() -> None:
    """A signed-in person's token is `session`, identified by its `jti`, on the web."""
    found = provenance.from_request(None, {"sub": "user-1", "jti": "jti-1"})

    assert found == {"principal": "user-1", "token_type": "session", "token_id": "jti-1", "surface": "web"}


def test_a_device_login_is_named_by_its_grant() -> None:
    """A `wp-tf login` token is `device_grant`, identified by the grant it was issued from."""
    found = provenance.from_request(None, {"sub": "user-1", "grant": "device", "sid": "grant-1", "jti": "jti-1"})

    assert found == {"principal": "user-1", "token_type": "device_grant", "token_id": "grant-1", "surface": "web"}


def test_a_key_with_no_request_keeps_an_empty_id() -> None:
    """An API key with no request to read its bearer from is still named a key, with no id."""
    found = provenance.from_request(None, {"sub": "user-1", ACTOR_CLAIM: ACTOR_API_KEY})

    assert found == {"principal": "user-1", "token_type": "api_key", "token_id": "", "surface": "api"}


def test_no_subject_reads_unknown() -> None:
    """Claims with no subject still produce a provenance, naming nobody in particular."""
    assert provenance.from_request(None, None)["principal"] == "unknown"


def test_a_system_path_is_on_the_system_surface() -> None:
    """A consumer's provenance names who it acted for and the occurrence that drove it."""
    found = provenance.system("octocat", "github_webhook", "delivery-1")

    assert found == {
        "principal": "octocat",
        "token_type": "github_webhook",
        "token_id": "delivery-1",
        "surface": "system",
    }
