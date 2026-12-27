"""The acceptance check, the outstanding documents, and the frontend carrying the same versions."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.common.legal import (
    CURRENT_LEGAL_VERSIONS,
    LEGAL_DOCUMENTS,
    LegalAcceptance,
    LegalAcceptanceRequiredError,
    acceptances_at,
    outstanding_documents,
    require_current_versions,
)

FRONTEND_VERSIONS = Path(__file__).resolve().parents[3] / "frontend" / "src" / "pages" / "legal" / "legalDocuments.ts"

NOW = datetime(2026, 12, 9, tzinfo=UTC)


def test_the_current_versions_are_accepted() -> None:
    """Every document at its current version is an acceptance."""
    assert require_current_versions(dict(CURRENT_LEGAL_VERSIONS)) == dict(CURRENT_LEGAL_VERSIONS)


@pytest.mark.parametrize(
    "offered",
    [
        None,
        "terms",
        {},
        {"terms": CURRENT_LEGAL_VERSIONS["terms"]},
        {**CURRENT_LEGAL_VERSIONS, "privacy": "older"},
        {**CURRENT_LEGAL_VERSIONS, "refunds": "2026-12-09"},
        {**CURRENT_LEGAL_VERSIONS, "terms": 1},
    ],
    ids=["none", "not-a-mapping", "empty", "missing", "stale", "extra", "not-a-string"],
)
def test_anything_else_is_refused(offered: object) -> None:
    """A sign-up or acceptance naming anything but every current version is refused."""
    with pytest.raises(LegalAcceptanceRequiredError):
        require_current_versions(offered)


def test_nothing_accepted_leaves_every_document_outstanding() -> None:
    """A person with no records owes every document."""
    assert outstanding_documents({}) == list(LEGAL_DOCUMENTS)


def test_the_current_acceptance_leaves_nothing_outstanding() -> None:
    """Accepting every current version settles them all."""
    assert outstanding_documents(acceptances_at(CURRENT_LEGAL_VERSIONS, NOW)) == []


def test_an_older_version_is_outstanding_again() -> None:
    """A version bump makes an earlier acceptance of that document stop counting."""
    acceptances = acceptances_at(CURRENT_LEGAL_VERSIONS, NOW)
    acceptances["privacy"] = LegalAcceptance(version="2000-01-01", accepted_at=NOW)

    assert outstanding_documents(acceptances) == ["privacy"]


def test_the_frontend_bundle_carries_the_same_versions() -> None:
    """The text a person reads names the versions the backend holds them to."""
    source = FRONTEND_VERSIONS.read_text(encoding="utf-8")
    block = re.search(r"export const LEGAL_VERSIONS = \{(?P<body>[^}]*)\}", source)
    assert block is not None
    found = dict(re.findall(r"^\s*(\w+): '([^']+)',$", block.group("body"), flags=re.MULTILINE))

    assert found == dict(CURRENT_LEGAL_VERSIONS)
