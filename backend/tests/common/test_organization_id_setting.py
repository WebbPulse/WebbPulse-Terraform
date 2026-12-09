"""The organization id setting that bounds an organization wide plan reader role."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.common.composition.settings import Settings


def test_the_organization_id_is_unset_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no environment variable the setting is empty, which refuses organization wide readers."""
    monkeypatch.delenv("ORGANIZATION_ID", raising=False)
    assert Settings().ORGANIZATION_ID == ""


def test_the_organization_id_is_read_and_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment variable Terraform sets is the setting."""
    monkeypatch.setenv("ORGANIZATION_ID", " o-dagzjjexew ")
    assert Settings().ORGANIZATION_ID == "o-dagzjjexew"


@pytest.mark.parametrize("value", ["dagzjjexew", "o-SHORT", "o-dag zjjexew", "123456789012"])
def test_a_malformed_organization_id_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """A value that is not an organization id fails loudly instead of bounding nothing."""
    monkeypatch.setenv("ORGANIZATION_ID", value)
    with pytest.raises(ValidationError):
        Settings()
