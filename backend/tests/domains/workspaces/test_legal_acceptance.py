"""The legal acceptance routes: reading where a person stands, accepting, and re-accepting after a bump."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.common import legal
from app.common.core.auth import WORKSPACES_READ
from app.common.db.users import UserRepository
from app.domains.workspaces.legal_router import ACTOR_CODE
from tests.conftest import person_headers, seed_user

USER_ID = "user-legal"


@pytest.fixture
def person(app) -> TestClient:
    """A client signed in as a person with a users row and nothing accepted."""
    seed_user(USER_ID, is_admin=False)
    return TestClient(app, headers=person_headers(user_id=USER_ID))


def _current() -> dict[str, str]:
    """The current versions, as the page that shows them sends them."""
    return {str(document): version for document, version in legal.CURRENT_LEGAL_VERSIONS.items()}


def test_a_person_who_accepted_nothing_has_every_document_outstanding(person: TestClient) -> None:
    """A row written before acceptances existed reads as nothing accepted."""
    response = person.get("/api/v1/legal/acceptance")

    assert response.status_code == 200
    body = response.json()
    assert body["outstanding"] == ["terms", "privacy"]
    assert [entry["accepted_version"] for entry in body["documents"]] == [None, None]
    assert [entry["current_version"] for entry in body["documents"]] == [
        legal.CURRENT_LEGAL_VERSIONS["terms"],
        legal.CURRENT_LEGAL_VERSIONS["privacy"],
    ]


def test_accepting_the_current_versions_records_them(person: TestClient) -> None:
    """The acceptance lands on the person's row with a time, and nothing is outstanding."""
    response = person.post("/api/v1/legal/acceptance", json={"versions": _current()})

    assert response.status_code == 200
    assert response.json()["outstanding"] == []
    stored = UserRepository().get(USER_ID)
    assert stored is not None
    assert {document: record.version for document, record in stored.legal_acceptances.items()} == _current()
    assert all(record.accepted_at.tzinfo is not None for record in stored.legal_acceptances.values())
    assert person.get("/api/v1/legal/acceptance").json()["outstanding"] == []


@pytest.mark.parametrize(
    "versions",
    [
        {"terms": legal.CURRENT_LEGAL_VERSIONS["terms"]},
        {**legal.CURRENT_LEGAL_VERSIONS, "terms": "2000-01-01"},
        {**legal.CURRENT_LEGAL_VERSIONS, "refunds": "2026-12-09"},
    ],
    ids=["missing", "stale", "unknown"],
)
def test_accepting_anything_but_the_current_versions_is_refused(person: TestClient, versions: dict[str, str]) -> None:
    """A stale tab, a missing document or an unknown one records nothing."""
    response = person.post("/api/v1/legal/acceptance", json={"versions": versions})

    assert response.status_code == 409
    assert response.json()["error_code"] == legal.ACCEPTANCE_REQUIRED_CODE
    stored = UserRepository().get(USER_ID)
    assert stored is not None
    assert stored.legal_acceptances == {}


def test_a_version_bump_asks_for_acceptance_again(person: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once a document's version moves on, the earlier acceptance no longer counts."""
    assert person.post("/api/v1/legal/acceptance", json={"versions": _current()}).status_code == 200

    accepted_terms = legal.CURRENT_LEGAL_VERSIONS["terms"]
    bumped = {**legal.CURRENT_LEGAL_VERSIONS, "terms": "2027-01-01"}
    monkeypatch.setattr(legal, "CURRENT_LEGAL_VERSIONS", bumped)
    monkeypatch.setattr("app.domains.workspaces.legal_router.CURRENT_LEGAL_VERSIONS", bumped)

    body = person.get("/api/v1/legal/acceptance").json()
    assert body["outstanding"] == ["terms"]
    terms = body["documents"][0]
    assert terms["current_version"] == "2027-01-01"
    assert terms["accepted_version"] == accepted_terms

    accepted = person.post("/api/v1/legal/acceptance", json={"versions": dict(bumped)})
    assert accepted.status_code == 200
    assert accepted.json()["outstanding"] == []


def test_an_api_key_may_not_accept_for_its_owner(scoped_client) -> None:
    """A key has read nothing, so it is refused the write."""
    client = scoped_client(WORKSPACES_READ)

    response = client.post("/api/v1/legal/acceptance", json={"versions": _current()})

    assert response.status_code == 403
    assert response.json()["error_code"] == ACTOR_CODE


def test_reading_acceptance_needs_a_session(client: TestClient) -> None:
    """An anonymous caller is refused before anything is read."""
    assert client.get("/api/v1/legal/acceptance").status_code == 401
