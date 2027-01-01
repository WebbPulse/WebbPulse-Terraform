"""Every sign-in flow under the rate limiter and lockout that refuse what they cannot count.

The limiter reads `DYNAMODB_TABLE_PREFIX` and the per-route limits are off under the
`local` environment, so these tests build the app under `test` with the prefix set, as
production has them. A broken counter is a table that is really gone, not a stubbed
limiter. Google and the single sign-on connection are configured here only, because this
product offers neither, so the package's refusals are proven against the product's hooks.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import parse_qs, urlsplit

import boto3
import cbor2
import pytest
import webbpulse.identity
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from webbpulse.dynamodb import TABLE_PREFIX_ENV, Repository
from webbpulse.identity import LOGIN_ATTEMPTS_TABLE, PASSKEYS_TABLE, DynamoPasskeyStore
from webbpulse.identity.crypto import SealedSecret
from webbpulse.identity.oauth import OAuthIdentity, OAuthService
from webbpulse.identity.sso import OidcConnectionConfig, SsoConnection, SsoHooks, SsoIdentity, SsoService
from webbpulse.identity.sso_oidc import OidcSsoClient
from webbpulse.identity.storage import PasskeyRecord
from webbpulse.ratelimit import RATE_LIMIT_TABLE

from app.common.composition import settings as settings_module
from app.common.composition.app import build_app
from app.common.db.users import UserRepository
from scripts.create_user import create_user
from tests.conftest import REGION, TABLE_PREFIX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from httpx2 import Response
    from webbpulse.identity import IdentityHooks, IdentitySettings, IdentityStores

ORIGIN = "https://example.test"

RP_ID = "example.test"

EMAIL = "someone@example.com"

CONNECTION_ID = "acme"

PASSWORD_CHANGES_ALLOWED = 10

ROUTES_THAT_LIMIT = (
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/login/passkey/options"),
    ("POST", "/api/auth/login/passkey/verify"),
    ("GET", "/api/auth/oauth/google/start"),
    ("POST", "/api/auth/sso/start"),
    ("POST", "/api/auth/password"),
)
"""Each way into the account, and the password change, all of which count callers."""


def _b64url(raw: bytes) -> str:
    """Unpadded base64url, as WebAuthn carries every binary field."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _drop(logical_name: str) -> None:
    """Delete one of the stack's tables, so every call on it fails as it would when missing."""
    boto3.client("dynamodb", region_name=REGION).delete_table(TableName=f"{TABLE_PREFIX}-{logical_name}")


def _query(response: Response) -> dict[str, list[str]]:
    """The query parameters of the page a redirect points at."""
    return parse_qs(urlsplit(response.headers["location"]).query)


@dataclass
class Authenticator:
    """A software passkey holding one P-256 key, which signs assertions as a device would."""

    credential_id: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    key: ec.EllipticCurvePrivateKey = field(default_factory=lambda: ec.generate_private_key(ec.SECP256R1()))

    def enrol(self, user_id: str) -> None:
        """Store this passkey against an account, as a finished registration leaves it.

        Args:
            user_id: The account that owns the passkey.
        """
        numbers = self.key.public_key().public_numbers()
        cose = {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}
        repository = Repository(PASSKEYS_TABLE, prefix=TABLE_PREFIX, region_name=REGION)
        DynamoPasskeyStore(repository).put(
            PasskeyRecord(
                user_id=user_id,
                credential_id=_b64url(self.credential_id),
                public_key=_b64url(cbor2.dumps(cose)),
                user_verified=True,
            )
        )

    def assertion(self, challenge: str) -> dict[str, Any]:
        """Sign a login challenge, with the user verified.

        Args:
            challenge: The challenge from the login options, as base64url.

        Returns:
            The credential the browser would post.
        """
        client_data = json.dumps({"type": "webauthn.get", "challenge": challenge, "origin": ORIGIN}).encode()
        authenticator_data = hashlib.sha256(RP_ID.encode()).digest() + b"\x05" + (1).to_bytes(4, "big")
        signed = authenticator_data + hashlib.sha256(client_data).digest()
        return {
            "id": _b64url(self.credential_id),
            "rawId": _b64url(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64url(client_data),
                "authenticatorData": _b64url(authenticator_data),
                "signature": _b64url(self.key.sign(signed, ec.ECDSA(hashes.SHA256()))),
            },
        }


class AcmeConnections(SsoHooks):
    """One tenant's OIDC connection, trusted for this module's email domain."""

    def load_connection(self, connection_id: str) -> SsoConnection | None:
        """The one connection, or `None` for any other id."""
        if connection_id != CONNECTION_ID:
            return None
        sealed = SealedSecret(ciphertext="", nonce="", wrapped_key="")
        return SsoConnection(
            connection_id=CONNECTION_ID,
            tenant_id="acme",
            protocol="oidc",
            verified_domains=("example.com",),
            oidc=OidcConnectionConfig(issuer="https://idp.test", client_id="client", sealed_client_secret=sealed),
        )


class AcmeProvider(OidcSsoClient):
    """An identity provider that signs in the test account without any network."""

    def __init__(self) -> None:
        """Take none of the real client's cipher or HTTP client, which nothing here uses."""

    def authorization_url(self, connection: SsoConnection, *, state: str, **_: str) -> str:
        """The provider's page, carrying the state the callback must bring back."""
        del connection
        return f"https://idp.test/authorize?state={state}"

    def identity_from_callback(self, connection: SsoConnection, **_: str) -> SsoIdentity:
        """The test account, as the provider would assert it."""
        return SsoIdentity(connection.connection_id, "oidc", "subject-1", EMAIL, email_verified=True)


def _router_with_providers(
    build: Callable[..., Any],
    settings: IdentitySettings,
    hooks: IdentityHooks,
    stores: IdentityStores,
    **kwargs: Any,
) -> Any:
    """The product's own router call with a Google client secret and a single sign-on service added."""
    assert stores.oauth_states is not None
    assert stores.oauth_links is not None

    def unused_cipher() -> NoReturn:
        """Fail if the stub provider ever needed a sealed secret opened."""
        raise AssertionError

    sso = SsoService(
        settings,
        hooks,
        AcmeConnections(),
        states=stores.oauth_states,
        links=stores.oauth_links,
        cipher=unused_cipher,  # type: ignore[arg-type]
        oidc_client=AcmeProvider(),
    )
    return build(settings, hooks, stores, **{**kwargs, "sso": sso, "oauth_client_secrets": {"google": "secret"}})


def _google_identity(*_: object, **__: object) -> OAuthIdentity:
    """The test account, as Google would assert it."""
    return OAuthIdentity("google", "subject-1", EMAIL, email_verified=True)


@pytest.fixture
def client(identity_environment: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The app with its limits on, its `rate-limits` table present and every sign-in mounted."""
    del identity_environment
    monkeypatch.setenv(TABLE_PREFIX_ENV, TABLE_PREFIX)
    monkeypatch.setenv("IDENTITY_ENVIRONMENT", "test")
    monkeypatch.setenv("IDENTITY_FRONTEND_BASE_URL", ORIGIN)
    monkeypatch.setenv("IDENTITY_GOOGLE_CLIENT_ID", "client")
    monkeypatch.setattr(OAuthService, "identity_from_callback", _google_identity)
    monkeypatch.setattr(
        webbpulse.identity,
        "build_identity_router",
        functools.partial(_router_with_providers, webbpulse.identity.build_identity_router),
    )
    settings_module.reset_settings_cache()
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=f"{TABLE_PREFIX}-{RATE_LIMIT_TABLE}",
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
    )
    app = build_app(settings_module.get_settings())
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as built:
        yield built


@dataclass(frozen=True)
class Account:
    """The stored user the tests sign in as."""

    user_id: str
    password: str


@pytest.fixture
def account(client: TestClient) -> Account:
    """An enabled, verified user with a password, created once the tables exist."""
    del client
    password = secrets.token_urlsafe(24)
    return Account(create_user(EMAIL, password, settings_module.get_settings()), password)


def _sign_in(client: TestClient, account: Account) -> Response:
    """Post the account's own password to the login route."""
    return client.post("/api/auth/login", json={"email": EMAIL, "password": account.password})


def _authenticate(client: TestClient, account: Account) -> None:
    """Sign in and carry the access token on every later request."""
    response = _sign_in(client, account)
    assert response.status_code == 200, response.text
    client.headers["Authorization"] = f"Bearer {response.json()['access_token']}"


def _passkey_sign_in(client: TestClient, authenticator: Authenticator) -> Response:
    """Run the passwordless ceremony from its options to its assertion."""
    options = client.post("/api/auth/login/passkey/options", json={})
    assert options.status_code == 200, options.text
    body = options.json()
    return client.post(
        "/api/auth/login/passkey/verify",
        json={
            "challenge_id": body["challenge_id"],
            "credential": authenticator.assertion(body["publicKey"]["challenge"]),
        },
    )


def _google_sign_in(client: TestClient) -> Response:
    """Start a Google sign-in and bring its state back to the callback."""
    start = client.get("/api/auth/oauth/google/start")
    assert start.status_code == 302, start.text
    return client.get("/api/auth/oauth/callback", params={"state": _query(start)["state"][0], "code": "code"})


def _sso_sign_in(client: TestClient) -> Response:
    """Start a single sign-on and bring its state back to the connection's callback."""
    start = client.post("/api/auth/sso/start", json={"connection_id": CONNECTION_ID})
    assert start.status_code == 200, start.text
    state = parse_qs(urlsplit(start.json()["authorization_url"]).query)["state"][0]
    return client.get(f"/api/auth/sso/oidc/{CONNECTION_ID}/callback", params={"state": state, "code": "code"})


def test_a_passkey_signs_in_while_the_limiter_counts(client: TestClient, account: Account) -> None:
    """A working counter lets a valid assertion through to a session."""
    authenticator = Authenticator()
    authenticator.enrol(account.user_id)
    response = _passkey_sign_in(client, authenticator)
    assert response.status_code == 200, response.text
    assert response.json()["access_token"]


def test_a_passkey_for_a_disabled_account_is_refused_with_the_hooks_code(client: TestClient, account: Account) -> None:
    """A valid assertion does not get a disabled account in, and no session cookie is set."""
    authenticator = Authenticator()
    authenticator.enrol(account.user_id)
    UserRepository().update(account.user_id, disabled=True)
    response = _passkey_sign_in(client, authenticator)
    assert response.status_code == 401, response.text
    assert response.json()["error_code"] == "ACCOUNT_DISABLED"
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize(
    ("sign_in", "success", "error"),
    [(_google_sign_in, "oauth", "oauth_error"), (_sso_sign_in, "sso", "sso_error")],
    ids=["oauth", "sso"],
)
def test_a_provider_sign_in_honours_the_accounts_state(
    client: TestClient,
    account: Account,
    sign_in: Callable[[TestClient], Response],
    success: str,
    error: str,
) -> None:
    """A provider signs an enabled account in, and a disabled one goes back with the hook's code."""
    allowed = sign_in(client)
    assert allowed.status_code == 303, allowed.text
    assert _query(allowed) == {success: ["1"]}

    UserRepository().update(account.user_id, disabled=True)
    client.cookies.clear()
    refused = sign_in(client)
    assert refused.status_code == 303, refused.text
    assert _query(refused) == {error: ["ACCOUNT_DISABLED"]}
    assert not client.cookies


@pytest.mark.parametrize(("method", "path"), ROUTES_THAT_LIMIT)
def test_a_route_refuses_when_its_counter_is_unreachable(client: TestClient, method: str, path: str) -> None:
    """Without the `rate-limits` table a caller is told to retry rather than let through."""
    _drop(RATE_LIMIT_TABLE)
    response = client.request(method, path, json={} if method == "POST" else None)
    assert response.status_code == 429, response.text
    assert int(response.headers["Retry-After"]) >= 1


def test_a_sign_in_is_written_before_its_password_is_checked(client: TestClient, account: Account) -> None:
    """Each check leaves a pending row in `login-attempts`, which the function must be able to put."""
    assert _sign_in(client, account).status_code == 200
    rows = boto3.client("dynamodb", region_name=REGION).scan(TableName=f"{TABLE_PREFIX}-{LOGIN_ATTEMPTS_TABLE}")
    assert "pending" in json.dumps(rows["Items"])


def test_the_right_password_is_refused_when_attempts_cannot_be_recorded(client: TestClient, account: Account) -> None:
    """Without the `login-attempts` table no password is checked, so none can be guessed."""
    _drop(LOGIN_ATTEMPTS_TABLE)
    response = _sign_in(client, account)
    assert response.status_code == 429, response.text
    assert int(response.headers["Retry-After"]) >= 1


def test_password_changes_are_limited_per_address(client: TestClient, account: Account) -> None:
    """The eleventh change in a window is a 429, and the ten before it are answered."""
    _authenticate(client, account)
    current = account.password
    for _ in range(PASSWORD_CHANGES_ALLOWED):
        replacement = secrets.token_urlsafe(24)
        response = client.post("/api/auth/password", json={"current_password": current, "new_password": replacement})
        assert response.status_code == 200, response.text
        current = replacement
    refused = client.post(
        "/api/auth/password", json={"current_password": current, "new_password": secrets.token_urlsafe(24)}
    )
    assert refused.status_code == 429, refused.text


@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.parametrize(("state", "code"), [("deleted", "OAUTH_ACCOUNT_MISSING"), ("disabled", "ACCOUNT_DISABLED")])
def test_a_barred_account_cannot_link_or_unlink_a_provider(
    client: TestClient, account: Account, method: str, state: str, code: str
) -> None:
    """A missing account has the package's own code, and a disabled one this product's."""
    _authenticate(client, account)
    if state == "deleted":
        UserRepository().delete(account.user_id)
    else:
        UserRepository().update(account.user_id, disabled=True)
    response = client.request(method, "/api/auth/oauth/google/link")
    assert response.status_code == 401, response.text
    assert response.json()["error_code"] == code
