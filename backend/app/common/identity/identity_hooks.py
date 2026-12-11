"""The control plane's `IdentityHooks`: how the package reads and writes `users`.

Looks a user up, decides whether they may sign in, supplies this product's claims,
and creates the row a package registration would need. Credentials, passkeys and
OAuth links are the package's own tables, so none of them appear here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from webbpulse.identity import AuthenticationRefused, LoginRejected
from webbpulse.identity.ephemeral_sweep import is_ephemeral_email

from app.common.core.auth import ALL_SCOPES
from app.common.db.users import User, UserRepository
from app.common.legal import (
    ACCEPTANCE_ATTRIBUTE,
    ACCEPTANCE_REQUIRED_CODE,
    LegalAcceptanceRequiredError,
    acceptances_at,
    require_current_versions,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

REFUSAL_MESSAGE: Final = "This account may not sign in."
"""One message for every refusal, so a caller cannot tell a disabled account from
an unverified one and use the difference to enumerate addresses."""

ADMIN_ROLE: Final = "admin"
"""The role the `is_admin` flag maps to in the `roles` claim."""

READ_SCOPES: Final = tuple(scope for scope in ALL_SCOPES if scope.endswith(":read"))
"""What a non-admin holds: every read scope and no write or apply one. Derived from
`ALL_SCOPES` rather than listed again, so a new scope cannot be forgotten here."""

REGISTRATION_ATTRIBUTES: Final = ("display_name", "email_verified", ACCEPTANCE_ATTRIBUTE)
"""The register `attributes` keys a sign-up may set. `build_identity_settings` hands
them to the package as `registration_attributes`, so the register route drops every
other key, and `create_user` copies only the profile ones as a backstop. The package sets
`email_verified` itself, so `is_admin` and `disabled` always take the model default.
`accepted_legal_versions` is never stored as sent: `create_user` checks it against the
current versions and records acceptances of its own."""

PROFILE_ATTRIBUTES: Final = ("display_name", "email_verified")
"""The register attributes copied onto the users row as they arrive."""

EPHEMERAL_ATTRIBUTES: Final = (*PROFILE_ATTRIBUTES, "is_admin")
"""What an `e2e-<run>@e2e.invalid` row may also carry. Only the admin-gated ephemeral
route can create such an address while registration is off, and the e2e suite needs its
login user to be an admin to exercise the write routes."""


class ControlPlaneIdentityHooks:
    """The control plane's `IdentityHooks`, satisfying the protocol structurally.

    Stateless apart from one repository, so a single instance is shared per process.
    Constructing it makes no AWS call and caches no boto3 object.
    """

    def __init__(self, users: UserRepository | None = None) -> None:
        """Take an injected users repository, or build this product's own."""
        self._users = users if users is not None else UserRepository()

    def load_user_by_id(self, user_id: str) -> Mapping[str, Any] | None:
        """The user whose id is this `sub`, or `None`."""
        user = self._users.get(user_id)
        return _as_mapping(user) if user is not None else None

    def load_user_by_email(self, email: str) -> Mapping[str, Any] | None:
        """The user holding this address, or `None`.

        The address arrives lowercased and stripped, and the repository queries the
        lowercased index, so a miss costs the same single query a hit does.
        """
        user = self._users.get_by_email(email)
        return _as_mapping(user) if user is not None else None

    def may_authenticate(self, user: Mapping[str, Any]) -> None:
        """Permit an enabled, verified account and refuse everything else.

        Returns `None` to permit and raises to refuse, which is the protocol's shape
        and the one where forgetting to return lands on the refusing side.
        """
        if user.get("disabled"):
            raise AuthenticationRefused(REFUSAL_MESSAGE, error_code="ACCOUNT_DISABLED")
        if not user.get("email_verified"):
            raise AuthenticationRefused(REFUSAL_MESSAGE, error_code="EMAIL_NOT_VERIFIED")

    def claims_for(self, user: Mapping[str, Any]) -> Mapping[str, Any]:
        """This product's claims: the roles list, the display name, the email and the scopes.

        The email is what a run's actor renders when the account has no display name,
        so a confirmation reads as a person rather than an opaque id.

        `roles` is always a list so a consumer's check is one shape. Consumers must
        test membership and never index. `scope` is the space-joined string the JWT
        specification gives that claim, which `coerce_claims` splits back into the
        `scopes` list `require_scopes` reads, so a token without it is refused every
        guarded route.
        """
        roles: list[str] = [ADMIN_ROLE] if user.get("is_admin") else []
        return {
            "roles": roles,
            "display_name": user.get("display_name", ""),
            "email": user.get("email", ""),
            "scope": scope_claim_for_roles(roles),
        }

    def create_user(self, *, email: str, attributes: Mapping[str, Any]) -> Mapping[str, Any]:
        """Create a users row for a package registration and return it.

        Registration is disabled in every deployed environment, so nothing calls this
        through an HTTP route today. It is implemented rather than raising because
        the protocol requires it and `scripts/create_user.py` writes through the same
        repository this returns.

        A sign-up must name the current terms and privacy versions under
        `accepted_legal_versions`, and is refused with `LEGAL_ACCEPTANCE_REQUIRED`
        before any row is written otherwise; the acceptance is recorded on the new row,
        stamped with its creation time. The admin-gated ephemeral route is exempt: an
        e2e account accepts nothing, and the signed-in prompt asks it like anyone else.

        The package's register route already keeps only `REGISTRATION_ATTRIBUTES`, and
        this copies only the profile ones too, so no other create path can set
        `is_admin` or `disabled` either. The ephemeral route passes its attributes
        through unfiltered, so an ephemeral e2e address may also carry `is_admin`, per
        `EPHEMERAL_ATTRIBUTES`. The display name falls back to the address's local part.

        Args:
            email: The normalised address of the new account.
            attributes: What the sign-up supplied alongside it.

        Returns:
            The stored row as a plain mapping.

        Raises:
            LoginRejected: When a non-ephemeral sign-up has not accepted the current versions.
        """
        ephemeral = is_ephemeral_email(email)
        allowed = EPHEMERAL_ATTRIBUTES if ephemeral else PROFILE_ATTRIBUTES
        record = {key: attributes[key] for key in allowed if key in attributes}
        record["email"] = email
        record["display_name"] = str(record.get("display_name") or _display_name_from(email))
        user = User(**record)
        if not ephemeral:
            try:
                accepted = require_current_versions(attributes.get(ACCEPTANCE_ATTRIBUTE))
            except LegalAcceptanceRequiredError as refusal:
                raise LoginRejected(str(refusal), error_code=ACCEPTANCE_REQUIRED_CODE, status_code=400) from refusal
            user.legal_acceptances = acceptances_at(accepted, user.created_at)
        return _as_mapping(self._users.create(user))

    def mark_email_verified(self, user_id: str) -> None:
        """Record that this user's address is confirmed, on the `users` row.

        Raises `ValueError` for a missing row rather than passing silently: the link
        is already spent, so a failure has to be visible.
        """
        if self._users.get(user_id) is None:
            msg = (
                f"mark_email_verified found no user with id {user_id!r}. The link was consumed, "
                "so the address is not verified and the user needs a new one."
            )
            raise ValueError(msg)
        self._users.update(user_id, email_verified=True)

    def delete_user(self, user_id: str) -> bool:
        """Hard-delete this product's users row, returning whether one was there.

        Only the users row. The identity rows belong to the identity module's tables,
        which this product does not purge from here.
        """
        return self._users.delete(user_id)

    def on_user_created(self, user: Mapping[str, Any], via: str) -> None:
        """No side effects to run.

        No email is sent because this deployment configures no sender, and a new
        control plane account owns no default rows.
        """
        del user, via

    def has_other_sign_in_method(self, user_id: str) -> bool:
        """Whether this user holds a sign-in method the package cannot see.

        The control plane keeps none: every credential, passkey and OAuth link lives
        in the package's own tables, which `unlink` counts for itself.
        """
        del user_id
        return False

    def user_repository(self) -> object:
        """This product's users repository. Typed `object`, as the protocol has it."""
        return self._users


def scope_claim_for_roles(roles: Sequence[str]) -> str:
    """The `scope` claim these roles earn, as the space-joined string the claim takes.

    An admin holds every scope in `ALL_SCOPES`. Anyone else holds the read scopes
    only, so a signed-in non-admin can see the control plane without changing it.
    The `runner` scope is not in `ALL_SCOPES` and so reaches neither.
    """
    granted = ALL_SCOPES if ADMIN_ROLE in roles else READ_SCOPES
    return " ".join(granted)


def _as_mapping(user: User) -> Mapping[str, Any]:
    """A user row as the plain mapping the hooks protocol returns.

    `mode="json"` so the id reaches the package as the string it becomes in the
    `sub` claim.
    """
    return user.model_dump(mode="json")


def _display_name_from(email: str) -> str:
    """A display name derived from the address's local part."""
    return email.partition("@")[0].strip() or "user"
