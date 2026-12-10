"""Request and response models for the legal acceptance routes."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

from ....common.legal import LegalDocument


class LegalDocumentStatus(BaseModel):
    """One document: the version in force and what the caller last accepted of it."""

    document: LegalDocument
    current_version: str
    """The version the caller must have accepted."""
    accepted_version: Optional[str] = None
    """The version the caller last accepted, or `null` when they never accepted it."""
    accepted_at: Optional[datetime] = None
    """When they accepted `accepted_version`, or `null`."""


class LegalAcceptanceStatus(BaseModel):
    """Where the caller stands on every legal document."""

    documents: list[LegalDocumentStatus]
    outstanding: list[LegalDocument]
    """The documents whose current version the caller has not accepted. A client asks
    the caller to accept while this is not empty."""


class LegalAcceptanceCreate(BaseModel):
    """The versions the caller accepted, exactly as the page they read named them."""

    versions: dict[str, str] = Field(max_length=8)
    """Each document mapped to the version shown. Refused unless it names every
    document at its current version."""
