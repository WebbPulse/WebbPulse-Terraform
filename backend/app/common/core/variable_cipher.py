"""Encryption for sensitive workspace variable values.

A terraform variable value is a symmetric secret the runner has to receive in the
clear, so it cannot be hashed. The shared package's `PurposeEnvelope` seals it under
a per-value key derived with HKDF-SHA256 from the app secret's base64
`variables_master_key`, which keeps KMS off the read path.

The envelope uses `LegacyRawKey`, which reads and writes exactly the format the
earlier `SecretMasterKeyCipher` stored, so every value sealed before the move still
opens and no stored value is rewritten. The context binds a ciphertext to one
workspace and one variable key, and the purpose to one kind of secret, so a sealed
value moved to another row, another key or another purpose fails to authenticate.
"""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any, Final

from pydantic import SecretStr
from webbpulse.identity.crypto import (
    MASTER_KEY_BYTES,
    EnvelopeDecryptionFailed,
    LegacyRawKey,
    PurposeEnvelope,
    SealedSecret,
)
from webbpulse.security import derive_key as _hkdf

from app.common.composition.settings import Settings, get_settings

if TYPE_CHECKING:
    from collections.abc import Mapping

VARIABLE_PURPOSE: Final = "terraform-variable"
"""The `purpose` half of the encryption context, so a sealed variable value can
never be replayed as a TOTP seed and the reverse."""

DERIVED_KEY_INFO_PREFIX: Final = "webbpulse-terraform/"
"""The HKDF info prefix for `derive_key`. Changing it changes every derived key."""

DERIVED_KEY_BYTES: Final = 32
"""The length of a key `derive_key` returns."""

CIPHERTEXT_FIELDS: Final = ("secret_ciphertext", "secret_nonce", "wrapped_data_key", "secret_scheme")
"""The stored attributes a sealed value occupies. None is a secret on its own."""


class MasterKeyUnavailableError(Exception):
    """No usable `variables_master_key` for this environment.

    Raised rather than falling back to a plaintext write, because a sensitive
    variable stored in the clear is indistinguishable from one that was never
    sensitive and nothing later notices.
    """


def _master_key(settings: Settings) -> bytes:
    """The decoded HKDF master key, or a named failure."""
    configured = settings.variables_master_key()
    if not configured:
        msg = (
            "No variables_master_key is configured. Set VARIABLES_MASTER_KEY or add the "
            "entry to the APP_SECRETS_ARN secret; a sensitive variable is never stored in "
            "the clear."
        )
        raise MasterKeyUnavailableError(msg)
    try:
        raw = base64.b64decode(configured.encode("ascii"), validate=True)
    except Exception as error:
        msg = f"variables_master_key is not valid base64: {error}"
        raise MasterKeyUnavailableError(msg) from error
    if len(raw) != MASTER_KEY_BYTES:
        msg = f"variables_master_key decodes to {len(raw)} bytes, expected {MASTER_KEY_BYTES}."
        raise MasterKeyUnavailableError(msg)
    return raw


def envelope(purpose: str = VARIABLE_PURPOSE, settings: Settings | None = None) -> PurposeEnvelope:
    """The envelope sealing this environment's secrets of one purpose.

    The master key is checked here, so a missing or malformed one is this module's
    `MasterKeyUnavailableError` before anything is sealed or opened.

    Args:
        purpose: The kind of secret, bound into every derived key.
        settings: The settings to read the master key from; the process's by default.

    Returns:
        An envelope that reads and writes the stored `secret-hkdf-v1` format.

    Raises:
        MasterKeyUnavailableError: No usable master key is configured.
    """
    resolved = settings or get_settings()
    _master_key(resolved)
    return PurposeEnvelope.legacy(SecretStr(resolved.variables_master_key()), LegacyRawKey(purpose))


def derive_key(purpose: str, settings: Settings | None = None) -> bytes:
    """A 32 byte key for one named purpose, derived by HKDF-SHA256 from the master key.

    For a MAC rather than a seal, such as the signed `tfe.v2` log URLs. The purpose,
    behind `DERIVED_KEY_INFO_PREFIX`, is the HKDF info, so no derived key equals
    another or any sealing key. The salt is empty, which RFC 5869 reads as
    `HASH_LENGTH` zero bytes, so every key derived before the move onto
    `webbpulse.security.derive_key` is unchanged.

    Raises:
        MasterKeyUnavailableError: No usable master key is configured.
    """
    master = _master_key(settings or get_settings())
    return _hkdf(master, f"{DERIVED_KEY_INFO_PREFIX}{purpose}", length=DERIVED_KEY_BYTES)


def _context_subject(workspace_id: str, key: str) -> str:
    """The context a variable is sealed to: its workspace and its key together."""
    return f"{workspace_id}#{key}"


def seal(value: str, *, workspace_id: str, key: str, settings: Settings | None = None) -> dict[str, str]:
    """Seal one sensitive value into the attributes its row stores."""
    sealed = envelope(VARIABLE_PURPOSE, settings).seal(
        value.encode("utf-8"), context=_context_subject(workspace_id, key)
    )
    return sealed.as_item()


def open_sealed(item: Mapping[str, Any], *, workspace_id: str, key: str, settings: Settings | None = None) -> str:
    """Open one sealed value from its stored row.

    Raises:
        EnvelopeDecryptionFailed: When the row carries no usable ciphertext or the
            ciphertext does not authenticate against this workspace and key.
    """
    sealed = SealedSecret.from_item(item)
    if sealed is None:
        msg = "the stored variable carries no usable ciphertext"
        raise EnvelopeDecryptionFailed(msg)
    plaintext = envelope(VARIABLE_PURPOSE, settings).open(sealed, context=_context_subject(workspace_id, key))
    return plaintext.decode("utf-8")


__all__ = [
    "CIPHERTEXT_FIELDS",
    "DERIVED_KEY_BYTES",
    "DERIVED_KEY_INFO_PREFIX",
    "VARIABLE_PURPOSE",
    "EnvelopeDecryptionFailed",
    "MasterKeyUnavailableError",
    "derive_key",
    "envelope",
    "open_sealed",
    "seal",
]
