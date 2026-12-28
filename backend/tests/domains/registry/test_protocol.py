"""The module registry protocol Terraform speaks, and the listing the SPA reads."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urljoin, urlparse

import pytest

from app.common.core.auth import REGISTRY_READ, WORKSPACES_READ
from app.common.db import repositories
from app.domains.registry import downloads, service

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from app.common.composition.settings import Settings

VERSIONS = "/v1/modules/WebbPulse/example/aws/versions"
DOWNLOAD = "/v1/modules/WebbPulse/example/aws/1.2.3/download"


@pytest.fixture
def published(module, publish, settings):  # noqa: ARG001
    """Publish 1.2.3 and 1.10.0 of the example module and leave 2.0.0 pending."""
    for version in ("1.2.3", "1.10.0"):
        assert publish(version) == {"WebbPulse/example/aws": "published"}
    repositories.registry(settings).put(
        {
            "pk": service.module_pk("WebbPulse", "example", "aws"),
            "sk": service.version_sk("2.0.0"),
            "namespace": "WebbPulse",
            "name": "example",
            "provider": "aws",
            "version": "2.0.0",
            "status": service.PENDING,
            "sha": "e" * 40,
        }
    )


@pytest.fixture
def reader(scoped_client):
    """A client holding only `registry:read`, the scope a TF_TOKEN key carries."""
    with scoped_client(REGISTRY_READ) as client:
        yield client


@pytest.mark.usefixtures("published")
def test_versions_lists_published_versions_newest_first(reader):
    """Pending versions are not offered to Terraform."""
    response = reader.get(VERSIONS)

    assert response.status_code == 200
    versions = [entry["version"] for entry in response.json()["modules"][0]["versions"]]
    assert versions == ["1.10.0", "1.2.3"]


@pytest.mark.usefixtures("published")
def test_versions_match_the_address_case_insensitively(reader):
    """Terraform may spell the namespace in any case."""
    response = reader.get("/v1/modules/webbpulse/EXAMPLE/aws/versions")

    assert response.status_code == 200


def test_unknown_module_is_not_found(reader):
    """A module with no published versions is a 404."""
    response = reader.get("/v1/modules/WebbPulse/missing/aws/versions")

    assert response.status_code == 404


def ticket_url(reader: TestClient, download: str = DOWNLOAD) -> str:
    """The archive location a download answers with, resolved against its route as Terraform does."""
    response = reader.get(download)
    assert response.status_code == 204, response.text
    return urljoin(download, response.headers["X-Terraform-Get"])


@pytest.mark.usefixtures("published")
def test_download_location_holds_no_aws_credential(reader: TestClient, settings: Settings) -> None:
    """Terraform prints the location when a fetch fails, so it names no bucket and carries no signature."""
    response = reader.get(DOWNLOAD)

    assert response.status_code == 204
    location = response.headers["X-Terraform-Get"]
    assert location.startswith("./download?")
    assert "x-amz-" not in location.lower()
    assert settings.ARTIFACTS_BUCKET not in location
    assert set(parse_qs(urlparse(location).query)) == {"archive", "token"}
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.usefixtures("published")
def test_the_location_serves_the_published_archive_without_a_bearer(
    reader: TestClient, client: TestClient, settings: Settings
) -> None:
    """Terraform sends no credential to the location, so the ticket alone buys the stored bytes, with no redirect."""
    stored = service.archive("WebbPulse", "example", "aws", "1.2.3", settings=settings)

    response = client.get(ticket_url(reader), follow_redirects=False)

    assert response.status_code == 200
    assert response.content == stored
    assert response.headers["Content-Type"] == "application/gzip"
    assert response.headers["Cache-Control"] == "no-store"
    assert "Content-Encoding" not in response.headers


@pytest.mark.usefixtures("published")
def test_a_location_works_once(reader: TestClient, client: TestClient) -> None:
    """A location copied out of a log after Terraform used it buys nothing."""
    url = ticket_url(reader)
    assert client.get(url).status_code == 200

    assert client.get(url).status_code == 401


@pytest.mark.usefixtures("published")
def test_a_location_expires(reader: TestClient, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unused ticket is refused at its expiry even while its row is still stored."""
    url = ticket_url(reader)
    later = time.time() + downloads.TICKET_TTL
    monkeypatch.setattr(downloads.time, "time", lambda: later)

    assert client.get(url).status_code == 401


@pytest.mark.usefixtures("published")
@pytest.mark.parametrize("path", ["example/aws/1.10.0", "other/aws/1.2.3"])
def test_a_ticket_only_buys_the_version_it_was_issued_for(reader: TestClient, client: TestClient, path: str) -> None:
    """Moving a ticket to another version or module is refused."""
    query = urlparse(ticket_url(reader)).query

    assert client.get(f"/v1/modules/WebbPulse/{path}/download?{query}").status_code == 401


@pytest.mark.usefixtures("published")
@pytest.mark.parametrize("token", ["", "made-up"])
def test_an_unknown_ticket_is_refused_even_with_a_valid_key(reader: TestClient, token: str) -> None:
    """A request presenting a ticket stands or falls by it."""
    assert reader.get(DOWNLOAD, params={"token": token}).status_code == 401


@pytest.mark.usefixtures("published")
def test_the_ticket_is_stored_only_as_a_hash(reader: TestClient, settings: Settings) -> None:
    """Reading the table does not give up a usable location, and the row expires by itself."""
    token = parse_qs(urlparse(ticket_url(reader)).query)["token"][0]

    rows = repositories.registry(settings).table.scan()["Items"]

    tickets = [row for row in rows if str(row["pk"]).startswith(downloads.TICKET_PK_PREFIX)]
    assert len(tickets) == 1
    assert int(str(tickets[0]["expires_at"])) <= time.time() + downloads.TICKET_TTL
    assert token not in str(rows)


@pytest.mark.usefixtures("published")
def test_an_archive_too_large_to_serve_gets_a_brief_presigned_url(
    reader: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The function cannot answer with it, so the URL lives a minute and our own log names only the module."""
    monkeypatch.setattr(downloads, "MAX_SERVED_BYTES", 1)

    with caplog.at_level(logging.WARNING):
        response = reader.get(DOWNLOAD)

    assert response.status_code == 204
    location = urlparse(response.headers["X-Terraform-Get"])
    assert location.path.endswith("registry/modules/webbpulse/example/aws/1.2.3.tar.gz")
    query = parse_qs(location.query)
    assert query["X-Amz-Expires"] == ["60"]
    logged = [vars(record) for record in caplog.records]
    assert "registry.module_download_presigned" in [record.get("event") for record in logged]
    assert query["X-Amz-Signature"][0] not in str(logged)


@pytest.mark.usefixtures("published")
def test_download_of_a_pending_version_is_not_found(reader):
    """Only published versions download."""
    response = reader.get("/v1/modules/WebbPulse/example/aws/2.0.0/download")

    assert response.status_code == 404


@pytest.mark.usefixtures("published")
def test_protocol_requires_credentials(client):
    """Only the discovery document is anonymous."""
    assert client.get(VERSIONS).status_code == 401
    assert client.get("/v1/modules/WebbPulse/example/aws/1.2.3/download").status_code == 401


@pytest.mark.usefixtures("published")
def test_protocol_requires_the_registry_scope(scoped_client):
    """A key without `registry:read` cannot read modules."""
    with scoped_client(WORKSPACES_READ) as client:
        assert client.get(VERSIONS).status_code == 403


@pytest.mark.usefixtures("published")
def test_listing_groups_versions_by_module(settings, reader):
    """The listing shows every module with its source address, its repository and each version's status."""
    repositories.registry(settings).put(
        {
            "pk": service.module_pk("WebbPulse", "legacy", "null"),
            "sk": service.version_sk("0.1.0"),
            "namespace": "WebbPulse",
            "name": "legacy",
            "provider": "null",
            "version": "0.1.0",
            "status": service.PUBLISHED,
        }
    )

    response = reader.get("/api/v1/registry/modules")

    assert response.status_code == 200
    modules = {module["name"]: module for module in response.json()["modules"]}
    assert set(modules) == {"example", "legacy"}
    example = modules["example"]
    assert example["source"].endswith("WebbPulse/example/aws")
    assert example["vcs_repo"] == "WebbPulse/terraform-aws-example"
    assert [(v["version"], v["status"]) for v in example["versions"]] == [
        ("2.0.0", "pending"),
        ("1.10.0", "published"),
        ("1.2.3", "published"),
    ]
    assert modules["legacy"]["vcs_repo"] is None


def test_listing_requires_the_registry_scope(scoped_client):
    """The listing sits behind the same scope as the protocol."""
    with scoped_client(WORKSPACES_READ) as client:
        assert client.get("/api/v1/registry/modules").status_code == 403
