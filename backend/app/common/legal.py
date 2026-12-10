"""The legal documents a person accepts, their current versions, and the acceptance check.

The text itself ships in the frontend bundle under `frontend/src/pages/legal/`, which
carries the same version strings as `CURRENT_LEGAL_VERSIONS`. A version names one
wording: changing the text means a new version here and there, and every person whose
recorded acceptance names an older one is asked to accept again.

The current versions are placeholders until the owner supplies the real text, and say
so in their names, so an acceptance recorded against them is never mistaken for one
against the real terms.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Final, Literal, get_args

from pydantic import BaseModel

LegalDocument = Literal["terms", "privacy"]
"""The documents a person accepts: the terms of service and the privacy policy."""

LEGAL_DOCUMENTS: Final[tuple[LegalDocument, ...]] = get_args(LegalDocument)
"""Every legal document, in the order a page lists them."""

CURRENT_LEGAL_VERSIONS: Final[Mapping[LegalDocument, str]] = {
    "terms": "2026-12-09-placeholder",
    "privacy": "2026-12-09-placeholder",
}
"""The version of each document a person must have accepted. Mirrors the frontend's
`LEGAL_VERSIONS`, which `tests/common/test_legal.py` holds it to."""

ACCEPTANCE_ATTRIBUTE: Final = "accepted_legal_versions"
"""The register `attributes` key carrying the versions the person accepted on the form."""

ACCEPTANCE_REQUIRED_CODE: Final = "LEGAL_ACCEPTANCE_REQUIRED"
"""The error code for a sign-up or acceptance naming anything but the current versions."""

ACCEPTANCE_REQUIRED_MESSAGE: Final = (
    "Accept the current terms of service and privacy policy to continue. "
    "If you just accepted them, reload the page: they have changed since it loaded."
)
"""The one message every refusal carries, whichever document or version was wrong."""


class LegalAcceptance(BaseModel):
    """One person's acceptance of one version of one document."""

    version: str
    """The version accepted, as `CURRENT_LEGAL_VERSIONS` named it at the time."""
    accepted_at: datetime
    """When it was accepted, timezone aware."""


class LegalAcceptanceRequired(ValueError):
    """Raised when the versions offered as accepted are not exactly the current ones."""

    def __init__(self) -> None:
        """Carry the shared refusal message."""
        super().__init__(ACCEPTANCE_REQUIRED_MESSAGE)


def require_current_versions(accepted: object) -> dict[LegalDocument, str]:
    """The current versions, when `accepted` names every document at exactly its current version.

    `accepted` comes from a request body or the anonymous register form, so it is checked
    for shape here rather than trusted: anything but a mapping from each document to its
    current version string is refused. Extra keys are refused too, so a client naming a
    document this deployment does not know about learns it is out of date.

    Args:
        accepted: The versions the person accepted, as the client sent them.

    Returns:
        Each document mapped to the version that is now recorded as accepted.

    Raises:
        LegalAcceptanceRequired: When a document is missing, extra or at another version.
    """
    if not isinstance(accepted, Mapping):
        raise LegalAcceptanceRequired()
    offered: dict[object, object] = dict(accepted)
    if set(offered) != set(LEGAL_DOCUMENTS):
        raise LegalAcceptanceRequired()
    for document in LEGAL_DOCUMENTS:
        if offered[document] != CURRENT_LEGAL_VERSIONS[document]:
            raise LegalAcceptanceRequired()
    return {document: CURRENT_LEGAL_VERSIONS[document] for document in LEGAL_DOCUMENTS}


def acceptances_at(versions: Mapping[LegalDocument, str], at: datetime) -> dict[str, LegalAcceptance]:
    """One acceptance record per document, all stamped with the same moment.

    Args:
        versions: The version accepted for each document.
        at: When the person accepted them.

    Returns:
        The records keyed by document, ready to store on the user's row.
    """
    return {document: LegalAcceptance(version=version, accepted_at=at) for document, version in versions.items()}


def outstanding_documents(acceptances: Mapping[str, LegalAcceptance]) -> list[LegalDocument]:
    """The documents whose current version this person has not accepted.

    A document never accepted is outstanding, and so is one accepted at an older
    version, which is how a version bump asks everyone to accept again.

    Args:
        acceptances: The person's recorded acceptances, keyed by document.

    Returns:
        The outstanding documents in `LEGAL_DOCUMENTS` order, empty when none are.
    """
    return [
        document
        for document in LEGAL_DOCUMENTS
        if (recorded := acceptances.get(document)) is None or recorded.version != CURRENT_LEGAL_VERSIONS[document]
    ]
