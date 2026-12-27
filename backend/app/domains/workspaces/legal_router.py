"""The legal acceptance routes: where the caller stands, and recording that they accepted.

A signed-in person reads which documents they still have to accept, and accepts the
current versions in one call. The record lives on their own `users` row, keyed by
document, so a version bump makes the document outstanding again and the frontend
asks them to accept the new text.

Only a person accepts. An API key or a run token acts on someone's behalf and has
read nothing, so it is refused the write.
"""

from __future__ import annotations

from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, status
from webbpulse.identity.claims import AuthorizerClaims
from webbpulse.identity.scopes import is_api_key_actor

from app.common.core.auth import claims
from app.common.db.users import User, UserRepository, utc_now
from app.common.legal import (
    ACCEPTANCE_REQUIRED_CODE,
    CURRENT_LEGAL_VERSIONS,
    LEGAL_DOCUMENTS,
    LegalAcceptanceRequiredError,
    outstanding_documents,
    require_current_versions,
)

from .schemas.legal import LegalAcceptanceCreate, LegalAcceptanceStatus, LegalDocumentStatus

router = APIRouter()

ACTOR_CODE: Final = "LEGAL_ACCEPTANCE_PERSON_ONLY"
"""The error code for an API key or run token trying to accept on a person's behalf."""

NO_ACCOUNT_CODE: Final = "ACCOUNT_NOT_FOUND"
"""The error code for a caller whose `users` row is gone."""


def _caller(current: AuthorizerClaims) -> User:
    """The caller's own users row, or a 404 when the subject has none.

    Args:
        current: The request's claims.

    Returns:
        The caller's row.

    Raises:
        HTTPException: 404 when no row carries the caller's subject.
    """
    user = UserRepository().get(str(current.get("sub", "") or "").strip())
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"message": "No account carries this session's subject.", "error_code": NO_ACCOUNT_CODE},
        )
    return user


def render_status(user: User) -> LegalAcceptanceStatus:
    """Where this user stands on every legal document.

    Args:
        user: The user whose acceptances to read.

    Returns:
        Each document's current and accepted version, and which are outstanding.
    """
    documents: list[LegalDocumentStatus] = []
    for document in LEGAL_DOCUMENTS:
        recorded = user.legal_acceptances.get(document)
        documents.append(
            LegalDocumentStatus(
                document=document,
                current_version=CURRENT_LEGAL_VERSIONS[document],
                accepted_version=recorded.version if recorded is not None else None,
                accepted_at=recorded.accepted_at if recorded is not None else None,
            )
        )
    return LegalAcceptanceStatus(documents=documents, outstanding=outstanding_documents(user.legal_acceptances))


@router.get("/legal/acceptance", response_model=LegalAcceptanceStatus)
def read_legal_acceptance(current: Annotated[AuthorizerClaims, Depends(claims)]) -> LegalAcceptanceStatus:
    """Which legal documents the caller has accepted, and which they still must.

    Args:
        current: The request's claims.

    Returns:
        The caller's acceptance status.
    """
    return render_status(_caller(current))


@router.post("/legal/acceptance", response_model=LegalAcceptanceStatus)
def accept_legal_documents(
    payload: LegalAcceptanceCreate, current: Annotated[AuthorizerClaims, Depends(claims)]
) -> LegalAcceptanceStatus:
    """Record that the caller accepted the current version of every legal document.

    The body names the versions the page showed, so a tab left open across a
    version bump is refused with 409 `LEGAL_ACCEPTANCE_REQUIRED` rather than
    recording acceptance of text the person never saw.

    Args:
        payload: The versions the caller accepted.
        current: The request's claims.

    Returns:
        The caller's acceptance status after recording.

    Raises:
        HTTPException: 403 for an API key or run token, 409 for any version but the current one.
    """
    if is_api_key_actor(current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"message": "Only a signed-in person can accept the terms.", "error_code": ACTOR_CODE},
        )
    try:
        versions = require_current_versions(payload.versions)
    except LegalAcceptanceRequiredError as refusal:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(refusal), "error_code": ACCEPTANCE_REQUIRED_CODE},
        ) from refusal
    user = _caller(current)
    return render_status(UserRepository().record_legal_acceptance(user.id, versions, utc_now()))
