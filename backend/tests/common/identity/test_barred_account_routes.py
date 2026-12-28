"""How the identity routes refuse an account this product's `may_authenticate` bars.

The package turns the hook's refusal into an HTTP answer, so these drive the served
routes with the real hooks and a session minted while the account was still allowed.
"""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

import pytest

from app.common.composition import settings as settings_module
from app.common.db.users import UserRepository
from scripts.create_user import create_user

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

EMAIL = "someone@example.com"

TOTP_ROUTES = ("/api/auth/totp/enrol", "/api/auth/totp/activate")

PASSKEY_OPTIONS_ROUTE = "/api/auth/passkeys/register/options"


@pytest.fixture
def user_id(identity_client: TestClient) -> str:
    """A signed-in account's id, with its bearer token set on `identity_client`.

    Args:
        identity_client: The client over the app with identity mounted.

    Returns:
        The id of the stored, enabled and verified user.
    """
    password = secrets.token_urlsafe(24)
    created = create_user(EMAIL, password, settings_module.get_settings())
    response = identity_client.post("/api/auth/login", json={"email": EMAIL, "password": password})
    assert response.status_code == 200, response.text
    identity_client.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
    return created


@pytest.mark.parametrize("path", [*TOTP_ROUTES, PASSKEY_OPTIONS_ROUTE])
def test_a_disabled_account_cannot_add_a_factor(identity_client: TestClient, user_id: str, path: str) -> None:
    """A token that outlives the account's access earns a 401 with the hook's own code."""
    UserRepository().update(user_id, disabled=True)
    response = identity_client.post(path, json={"code": "000000"})
    assert response.status_code == 401, response.text
    assert response.json()["error_code"] == "ACCOUNT_DISABLED"


@pytest.mark.parametrize("path", TOTP_ROUTES)
def test_a_deleted_account_cannot_set_up_totp(identity_client: TestClient, user_id: str, path: str) -> None:
    """A token whose account is gone earns a 404 rather than a factor for nobody."""
    UserRepository().delete(user_id)
    response = identity_client.post(path, json={"code": "000000"})
    assert response.status_code == 404, response.text
    assert response.json()["error_code"] == "USER_NOT_FOUND"


def test_an_enabled_account_can_begin_totp(identity_client: TestClient, user_id: str) -> None:
    """The refusals come from the account's state, not from the session or the route."""
    del user_id
    response = identity_client.post("/api/auth/totp/enrol")
    assert response.status_code == 200, response.text
    assert response.json()["secret"]
