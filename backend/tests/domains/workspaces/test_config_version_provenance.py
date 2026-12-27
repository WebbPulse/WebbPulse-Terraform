"""Every config version an upload creates names who created it and with which credential (TF-279)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from webbpulse.identity.api_keys import hash_key

from app.common.core.auth import ALL_SCOPES, api_key_store
from app.common.db import repositories
from tests.conftest import WORKSPACE_PAYLOAD, mint_key

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI

JSON_API = "application/vnd.api+json"


class _Keyed:
    """A client signed in with a key whose id the test knows."""

    def __init__(self, client: TestClient, key_id: str) -> None:
        """Hold the client and its key's id.

        Args:
            client: The client sending the key.
            key_id: The key's revoke handle.
        """
        self.client = client
        self.key_id = key_id


@pytest.fixture
def keyed(app: FastAPI) -> Iterator[_Keyed]:
    """A client holding every human scope through a freshly minted key."""
    token = mint_key(*ALL_SCOPES, user_id="user-uploader")
    record = api_key_store().get(hash_key(token))
    assert record is not None
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield _Keyed(client, record.revoke_handle)


@pytest.fixture
def workspace_id(keyed: _Keyed) -> str:
    """One created workspace's id."""
    response = keyed.client.post("/api/v1/workspaces", json=WORKSPACE_PAYLOAD)
    assert response.status_code == 201, response.text
    return str(response.json()["workspace_id"])


def _row(config_version_id: str) -> dict[str, Any]:
    """The stored config version row."""
    row = repositories.config_versions().get({"config_version_id": config_version_id})
    assert row is not None
    return row


def test_a_native_upload_records_its_source_and_creator(keyed: _Keyed, workspace_id: str) -> None:
    """The v1 route stores `source: api` and the key that asked, never the key itself."""
    response = keyed.client.post(f"/api/v1/workspaces/{workspace_id}/config-versions", json={"size_bytes": 64})
    assert response.status_code == 201, response.text

    row = _row(response.json()["config_version"]["config_version_id"])

    assert row["source"] == "api"
    assert row["created_by"] == {
        "principal": "user-uploader",
        "token_type": "api_key",
        "token_id": keyed.key_id,
        "surface": "api",
    }
    assert "wpk_" not in json.dumps(row, default=str)


def test_a_cli_upload_records_its_creator_on_the_cli_surface(keyed: _Keyed, workspace_id: str) -> None:
    """The `tfe.v2` route stores the same provenance, marked as coming from the CLI."""
    body = {"data": {"type": "configuration-versions", "attributes": {"speculative": True}}}
    response = keyed.client.post(
        f"/api/v2/workspaces/{workspace_id}/configuration-versions",
        content=json.dumps(body),
        headers={"Content-Type": JSON_API},
    )
    assert response.status_code == 201, response.text

    row = _row(response.json()["data"]["id"])

    assert row["source"] == "api"
    assert row["created_by"] == {
        "principal": "user-uploader",
        "token_type": "api_key",
        "token_id": keyed.key_id,
        "surface": "cli",
    }
