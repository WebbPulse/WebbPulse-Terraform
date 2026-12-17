"""Values sealed before the move onto `PurposeEnvelope` still open, unchanged.

`fixtures/legacy_cipher_vectors.json` was sealed by the `SecretMasterKeyCipher` code
this module replaced, under the fixed test master key it records, before that code
changed. Every sensitive variable, run variable set and notification secret stored in
production was written the same way, so if these open, those do.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

import pytest
from webbpulse.identity.crypto import SCHEME_SECRET_HKDF, EnvelopeDecryptionFailed

from app.common.composition.settings import Settings
from app.common.core import variable_cipher
from app.common.notifications import store

VECTORS: Final[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "legacy_cipher_vectors.json").read_text(encoding="utf-8")
)


@pytest.fixture
def vector_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Settings whose variables master key is the one the vectors were sealed under."""
    monkeypatch.setenv("VARIABLES_MASTER_KEY", VECTORS["master_key_b64"])
    return Settings()


def _notification_item() -> dict[str, Any]:
    """The configuration row the notification vectors were sealed for."""
    by_purpose = {vector["purpose"]: vector for vector in VECTORS["notifications"]}
    url = by_purpose[store.URL_PURPOSE]
    token = by_purpose[store.TOKEN_PURPOSE]
    return {
        "workspace_id": url["workspace_id"],
        "notification_id": url["notification_id"],
        store.URL_ATTRIBUTE: url["sealed"],
        store.TOKEN_ATTRIBUTE: token["sealed"],
    }


@pytest.mark.parametrize("vector", VECTORS["variables"], ids=lambda vector: str(vector["key"]))
def test_a_variable_sealed_by_the_old_cipher_still_opens(vector: dict[str, Any], vector_settings: Settings) -> None:
    """Each stored variable vector opens to the plaintext it was sealed from."""
    opened = variable_cipher.open_sealed(
        vector["sealed"], workspace_id=vector["workspace_id"], key=vector["key"], settings=vector_settings
    )
    assert opened == vector["plaintext"]


def test_notification_secrets_sealed_by_the_old_cipher_still_open(vector_settings: Settings) -> None:
    """A configuration's stored URL and token open through the delivery read path."""
    by_purpose = {vector["purpose"]: vector["plaintext"] for vector in VECTORS["notifications"]}
    url, token = store.secrets(_notification_item(), settings=vector_settings)
    assert url == by_purpose[store.URL_PURPOSE]
    assert token == by_purpose[store.TOKEN_PURPOSE]


def test_an_old_variable_moved_to_another_key_does_not_open(vector_settings: Settings) -> None:
    """The workspace and key are still bound into the derivation."""
    vector = VECTORS["variables"][0]
    with pytest.raises(EnvelopeDecryptionFailed):
        variable_cipher.open_sealed(
            vector["sealed"], workspace_id=vector["workspace_id"], key="another_key", settings=vector_settings
        )


def test_an_old_notification_url_does_not_open_as_a_variable(vector_settings: Settings) -> None:
    """The purpose is still bound in, so a sealed URL never opens as a variable."""
    url = next(vector for vector in VECTORS["notifications"] if vector["purpose"] == store.URL_PURPOSE)
    with pytest.raises(EnvelopeDecryptionFailed):
        variable_cipher.open_sealed(
            url["sealed"], workspace_id=url["workspace_id"], key=url["notification_id"], settings=vector_settings
        )


def test_new_seals_keep_the_stored_format(vector_settings: Settings) -> None:
    """A value sealed now carries the same scheme and attributes, and round-trips."""
    sealed = variable_cipher.seal("fresh", workspace_id="ws-new", key="token", settings=vector_settings)
    assert set(sealed) == set(variable_cipher.CIPHERTEXT_FIELDS)
    assert sealed["secret_scheme"] == SCHEME_SECRET_HKDF
    assert variable_cipher.open_sealed(sealed, workspace_id="ws-new", key="token", settings=vector_settings) == "fresh"


def test_no_master_key_is_the_named_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a master key sealing raises this module's error, never a plaintext write."""
    monkeypatch.setenv("VARIABLES_MASTER_KEY", "")
    monkeypatch.delenv("APP_SECRETS_ARN", raising=False)
    with pytest.raises(variable_cipher.MasterKeyUnavailableError):
        variable_cipher.seal("value", workspace_id="ws", key="k", settings=Settings())
