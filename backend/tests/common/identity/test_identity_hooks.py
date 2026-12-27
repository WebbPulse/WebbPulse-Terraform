"""The hooks the identity package asks before it mints anything.

`may_authenticate` is the gate: it decides whether a row that exists is allowed to
become a session. It returns `None` to permit and raises to refuse, so the cases
that must refuse are the ones worth pinning.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from webbpulse.dynamodb import Repository
from webbpulse.identity import (
    TOTP_FACTORS_TABLE,
    AuthenticationRefused,
    DynamoTotpFactorStore,
    LoginRejected,
    TotpFactorRecord,
)
from webbpulse.identity.claims import coerce_claims
from webbpulse.identity.ephemeral_sweep import ephemeral_candidates
from webbpulse.identity.scopes import SCOPES_KEY

from app.common.core.auth import ALL_SCOPES, RUNNER_SCOPE
from app.common.db.users import User, UserRepository
from app.common.identity.identity_hooks import (
    ADMIN_ROLE,
    EPHEMERAL_ATTRIBUTES,
    READ_SCOPES,
    REGISTRATION_ATTRIBUTES,
    ControlPlaneIdentityHooks,
)
from app.common.legal import ACCEPTANCE_ATTRIBUTE, ACCEPTANCE_REQUIRED_CODE, CURRENT_LEGAL_VERSIONS
from app.domains.runs.actor import actor_from_claims

EMAIL = "Someone@Example.COM"

ACCEPTED: dict[str, object] = {ACCEPTANCE_ATTRIBUTE: dict(CURRENT_LEGAL_VERSIONS)}
"""The register attribute a sign-up form sends once the person ticks the acceptance box."""


@pytest.fixture
def hooks() -> ControlPlaneIdentityHooks:
    """Hooks over the mocked users table."""
    return ControlPlaneIdentityHooks(UserRepository())


def _store(hooks: ControlPlaneIdentityHooks, **overrides: object) -> User:
    """Write one user with the given overrides and return it."""
    fields: dict[str, object] = {"id": "user-1", "email": EMAIL, "email_verified": True}
    fields.update(overrides)
    repository = hooks.user_repository()
    assert isinstance(repository, UserRepository)
    return repository.create(User(**fields))  # type: ignore[arg-type]


def test_a_verified_enabled_user_may_authenticate(hooks: ControlPlaneIdentityHooks) -> None:
    """The permitting case returns None rather than raising."""
    _store(hooks)
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    assert hooks.may_authenticate(user) is None


def test_a_disabled_user_is_refused(hooks: ControlPlaneIdentityHooks) -> None:
    """A disabled account cannot sign in however good its password is."""
    _store(hooks, disabled=True)
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    with pytest.raises(AuthenticationRefused) as refusal:
        hooks.may_authenticate(user)
    assert refusal.value.error_code == "ACCOUNT_DISABLED"


def test_an_unverified_user_is_refused(hooks: ControlPlaneIdentityHooks) -> None:
    """An unverified address cannot sign in.

    This deployment sends no verification email, so the only way a row becomes
    verified is `scripts/create_user.py`, which sets it deliberately.
    """
    _store(hooks, email_verified=False)
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    with pytest.raises(AuthenticationRefused) as refusal:
        hooks.may_authenticate(user)
    assert refusal.value.error_code == "EMAIL_NOT_VERIFIED"


def test_the_refusals_do_not_distinguish_themselves(hooks: ControlPlaneIdentityHooks) -> None:
    """Both refusals carry one message, so neither enumerates an address."""
    _store(hooks, disabled=True, email_verified=False)
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    with pytest.raises(AuthenticationRefused) as refusal:
        hooks.may_authenticate(user)
    assert "may not sign in" in str(refusal.value)


def test_an_admin_carries_the_admin_role(hooks: ControlPlaneIdentityHooks) -> None:
    """`is_admin` becomes the `roles` claim consumers test membership against."""
    _store(hooks, is_admin=True, display_name="Someone")
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    claims = hooks.claims_for(user)
    assert claims["roles"] == [ADMIN_ROLE]
    assert claims["display_name"] == "Someone"


def test_the_email_rides_along_so_an_unnamed_actor_still_reads_as_a_person(hooks: ControlPlaneIdentityHooks) -> None:
    """An account with no display name is attributed by its email on a run decision."""
    _store(hooks, display_name="")
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    claims = hooks.claims_for(user)
    assert claims["email"] == EMAIL
    assert actor_from_claims({"sub": "user-1", **claims}) == {"kind": "user", "id": "user-1", "display_name": EMAIL}


def test_a_plain_user_carries_an_empty_roles_list(hooks: ControlPlaneIdentityHooks) -> None:
    """`roles` is always a list, so a consumer's check is one shape."""
    _store(hooks)
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    assert hooks.claims_for(user)["roles"] == []


def test_a_user_is_found_by_address_case_insensitively(hooks: ControlPlaneIdentityHooks) -> None:
    """Sign-in looks the address up lowercased, so the stored case cannot matter."""
    _store(hooks)
    assert hooks.load_user_by_email("someone@example.com") is not None
    assert hooks.load_user_by_email("nobody@example.com") is None


def test_marking_an_unknown_user_verified_is_an_error(hooks: ControlPlaneIdentityHooks) -> None:
    """A spent verification link naming no row has to fail visibly."""
    with pytest.raises(ValueError, match="found no user"):
        hooks.mark_email_verified("user-missing")


def test_an_admin_token_carries_every_scope(hooks: ControlPlaneIdentityHooks) -> None:
    """An admin holds the whole contract, so no guarded route refuses them."""
    _store(hooks, is_admin=True)
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    assert hooks.claims_for(user)["scope"].split() == list(ALL_SCOPES)


def test_a_non_admin_token_carries_the_read_scopes_only(hooks: ControlPlaneIdentityHooks) -> None:
    """A plain account sees the control plane and changes nothing in it."""
    _store(hooks)
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    granted = hooks.claims_for(user)["scope"].split()
    assert granted == [scope for scope in ALL_SCOPES if scope.endswith(":read")]
    assert not [scope for scope in granted if not scope.endswith(":read")]


def test_the_runner_scope_reaches_no_person(hooks: ControlPlaneIdentityHooks) -> None:
    """The run token's scope is never granted to a human, admin or not."""
    _store(hooks, is_admin=True)
    user = hooks.load_user_by_id("user-1")
    assert user is not None
    assert RUNNER_SCOPE not in hooks.claims_for(user)["scope"].split()


def test_the_claims_round_trip_into_the_scopes_list(hooks: ControlPlaneIdentityHooks) -> None:
    """`coerce_claims` splits the claim into the `scopes` list `require_scopes` reads."""
    _store(hooks, is_admin=True)
    admin = hooks.load_user_by_id("user-1")
    assert admin is not None
    assert coerce_claims(hooks.claims_for(admin))[SCOPES_KEY] == list(ALL_SCOPES)

    repository = hooks.user_repository()
    assert isinstance(repository, UserRepository)
    repository.create(User(id="user-2", email="plain@example.com", email_verified=True))
    plain = hooks.load_user_by_id("user-2")
    assert plain is not None
    assert coerce_claims(hooks.claims_for(plain))[SCOPES_KEY] == list(READ_SCOPES)


def test_delete_user_removes_the_row_and_reports_it(hooks: ControlPlaneIdentityHooks) -> None:
    """The ephemeral e2e user route's hook: the row goes, and the answer is `True`."""
    _store(hooks)
    assert hooks.delete_user("user-1") is True
    assert hooks.load_user_by_id("user-1") is None


def test_delete_user_answers_false_for_an_unknown_id(hooks: ControlPlaneIdentityHooks) -> None:
    """A delete of a row that is not there reports it rather than raising."""
    assert hooks.delete_user("user-missing") is False


def test_delete_user_releases_the_address(hooks: ControlPlaneIdentityHooks) -> None:
    """The address is free afterwards, so an e2e run can reuse it on the next pass."""
    _store(hooks)
    hooks.delete_user("user-1")
    assert hooks.load_user_by_email(EMAIL.lower()) is None


def test_delete_user_is_idempotent(hooks: ControlPlaneIdentityHooks) -> None:
    """A second delete reports `False` rather than raising.

    Teardown runs even when the test body already failed, so the route has to
    tolerate being called twice for one user.
    """
    _store(hooks)
    assert hooks.delete_user("user-1") is True
    assert hooks.delete_user("user-1") is False


def test_delete_user_succeeds_with_a_totp_factor_stored(hooks: ControlPlaneIdentityHooks, identity_tables: str) -> None:
    """A user carrying a TOTP factor row still deletes cleanly.

    In the staging run where `POST /api/auth/totp/enrol` answered 500, the e2e
    teardown delete for that same user answered 500 moments later, which reads as
    the hook choking on a half enrolled user. It does not. The factor lives in the
    identity module's own table and this hook removes only the `users` row, so an
    enrolment left inactive by a failed seal cannot reach the delete. The two
    failures had separate causes and this pins the half of it that is ours.
    """

    _store(hooks)
    factors = DynamoTotpFactorStore(Repository(TOTP_FACTORS_TABLE, prefix=identity_tables))
    factors.put(
        TotpFactorRecord(
            user_id="user-1",
            secret_ciphertext="ciphertext",  # noqa: S106
            secret_nonce="nonce",  # noqa: S106
            wrapped_data_key="",
            created_at="2026-09-20T02:55:43Z",
            secret_scheme="hkdf-aes256gcm",  # noqa: S106
        )
    )

    assert factors.get("user-1") is not None

    assert hooks.delete_user("user-1") is True
    assert hooks.load_user_by_id("user-1") is None


def test_the_ephemeral_sweep_finds_only_old_marked_users(hooks: ControlPlaneIdentityHooks) -> None:
    """The sweep scans the users table behind the hooks and takes only old `e2e-` users."""
    now = datetime.now(UTC)
    old = now - timedelta(hours=4)
    _store(hooks, id="user-old", email="e2e-run-1@e2e.invalid", created_at=old)
    _store(hooks, id="user-new", email="e2e-run-2@e2e.invalid", created_at=now)
    _store(hooks, id="user-real", email="someone@example.com", created_at=old)

    found = [row["id"] for row in ephemeral_candidates(hooks, created_before=now - timedelta(hours=3))]

    assert found == ["user-old"]


def test_registration_ignores_privileged_attributes(hooks: ControlPlaneIdentityHooks) -> None:
    """`is_admin`, `disabled` and an `id` in the register attributes take server defaults."""
    created = hooks.create_user(
        email="new@example.com",
        attributes={"is_admin": True, "disabled": True, "id": "chosen-id", "email_verified": False, **ACCEPTED},
    )

    stored = hooks.load_user_by_id(str(created["id"]))
    assert stored is not None
    assert created["id"] != "chosen-id"
    assert stored["is_admin"] is False
    assert stored["disabled"] is False
    assert hooks.claims_for(stored)["roles"] == []


def test_registration_keeps_the_allowlisted_attributes(hooks: ControlPlaneIdentityHooks) -> None:
    """The display name and verification flag the package supplies pass through."""
    created = hooks.create_user(
        email="new@example.com",
        attributes={"display_name": "New Person", "email_verified": True, "name": "Ignored", **ACCEPTED},
    )

    assert created["display_name"] == "New Person"
    assert created["email_verified"] is True
    assert created["email"] == "new@example.com"
    assert set(REGISTRATION_ATTRIBUTES) == {"display_name", "email_verified", ACCEPTANCE_ATTRIBUTE}


def test_registration_falls_back_to_the_local_part_for_a_display_name(hooks: ControlPlaneIdentityHooks) -> None:
    """With no display name supplied, the address's local part stands in."""
    created = hooks.create_user(email="someone.new@example.com", attributes=ACCEPTED)

    assert created["display_name"] == "someone.new"
    assert created["email_verified"] is False


def test_an_ephemeral_user_may_be_created_as_an_admin(hooks: ControlPlaneIdentityHooks) -> None:
    """The admin-gated ephemeral route's `is_admin` survives for an `e2e.invalid` address."""
    created = hooks.create_user(
        email="e2e-run-3@e2e.invalid",
        attributes={"is_admin": True, "email_verified": True, "disabled": True},
    )

    stored = hooks.load_user_by_id(str(created["id"]))
    assert stored is not None
    assert stored["is_admin"] is True
    assert stored["disabled"] is False
    assert hooks.claims_for(stored)["roles"] == ["admin"]
    assert set(EPHEMERAL_ATTRIBUTES) == {"display_name", "email_verified", "is_admin"}


def test_a_sign_up_that_accepted_nothing_is_refused(hooks: ControlPlaneIdentityHooks) -> None:
    """Without `accepted_legal_versions` the sign-up is refused and no row is written."""
    with pytest.raises(LoginRejected) as refused:
        hooks.create_user(email="new@example.com", attributes={"display_name": "New Person"})

    assert refused.value.error_code == ACCEPTANCE_REQUIRED_CODE
    assert refused.value.status_code == 400
    assert hooks.load_user_by_email("new@example.com") is None


def test_a_sign_up_that_accepted_an_old_version_is_refused(hooks: ControlPlaneIdentityHooks) -> None:
    """Accepting anything but the current version of every document is no acceptance."""
    stale = {**CURRENT_LEGAL_VERSIONS, "terms": "2000-01-01"}

    with pytest.raises(LoginRejected) as refused:
        hooks.create_user(email="new@example.com", attributes={ACCEPTANCE_ATTRIBUTE: stale})

    assert refused.value.error_code == ACCEPTANCE_REQUIRED_CODE
    assert hooks.load_user_by_email("new@example.com") is None


def test_a_sign_up_records_what_it_accepted_and_when(hooks: ControlPlaneIdentityHooks) -> None:
    """The accepted versions land on the row, stamped with the row's creation time."""
    created = hooks.create_user(email="new@example.com", attributes=ACCEPTED)

    stored = UserRepository().get(str(created["id"]))
    assert stored is not None
    assert {document: record.version for document, record in stored.legal_acceptances.items()} == dict(
        CURRENT_LEGAL_VERSIONS
    )
    assert all(record.accepted_at == stored.created_at for record in stored.legal_acceptances.values())


def test_an_ephemeral_user_needs_no_acceptance(hooks: ControlPlaneIdentityHooks) -> None:
    """The admin-gated e2e route creates its users without the sign-up form's acceptance."""
    created = hooks.create_user(email="e2e-run-4@e2e.invalid", attributes={"email_verified": True})

    assert created["legal_acceptances"] == {}
