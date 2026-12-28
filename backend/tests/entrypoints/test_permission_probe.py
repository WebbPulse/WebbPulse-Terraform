"""The permission probe the deploy invokes a new version with before it takes traffic."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import boto3
import botocore.client
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app.common.composition import api
from app.common.composition.permissions import PERMISSIONS_PATH
from app.common.db.repositories import physical_names

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI

    from app.common.composition.settings import Settings


def refuse_scans(monkeypatch: pytest.MonkeyPatch, table: str, code: str) -> None:
    """Make every Scan of one table fail with one AWS error code."""
    original: Callable[..., Any] = botocore.client.BaseClient._make_api_call  # type: ignore[attr-defined]

    def call(self: botocore.client.BaseClient, operation: str, params: dict[str, Any]) -> Any:
        """Refuse the one table's scans and pass everything else through."""
        if operation == "Scan" and params.get("TableName") == table:
            raise ClientError({"Error": {"Code": code, "Message": "refused"}}, operation)
        return original(self, operation, params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", call)


def test_every_table_readable_is_ready(settings: Settings) -> None:
    """A role that can read every configured table answers 200."""
    with TestClient(api.build_app(settings)) as client:
        response = client.get(PERMISSIONS_PATH)
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "failed": {}}


@pytest.mark.parametrize("logical_name", ["policy-sets", "runs"])
def test_a_denied_table_is_not_ready(settings: Settings, monkeypatch: pytest.MonkeyPatch, logical_name: str) -> None:
    """A grant that has not propagated answers 503 and names the logical table only."""
    physical_name = physical_names(settings)[logical_name]
    refuse_scans(monkeypatch, physical_name, "AccessDeniedException")
    with TestClient(api.build_app(settings)) as client:
        response = client.get(PERMISSIONS_PATH)
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "failed": {logical_name: "AccessDeniedException"}}
    assert physical_name not in response.text


def test_a_missing_table_is_not_ready(settings: Settings) -> None:
    """A table the apply has not created yet answers 503."""
    name = physical_names(settings)["policy-sets"]
    boto3.client("dynamodb", region_name=settings.AWS_REGION_NAME).delete_table(TableName=name)
    with TestClient(api.build_app(settings)) as client:
        response = client.get(PERMISSIONS_PATH)
    assert response.status_code == 503
    assert response.json()["failed"] == {"policy-sets": "ResourceNotFoundException"}


def test_an_inconclusive_error_is_reported_without_holding_the_deploy(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure that proves nothing about the grant is named but answers 200."""
    refuse_scans(monkeypatch, physical_names(settings)["runs"], "InternalServerError")
    with TestClient(api.build_app(settings)) as client:
        response = client.get(PERMISSIONS_PATH)
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "failed": {"runs": "InternalServerError"}}


def test_the_probe_is_served_by_the_api_function_only(app: FastAPI) -> None:
    """Root A does not carry the deploy's probe."""
    with TestClient(app) as client:
        assert client.get(PERMISSIONS_PATH).status_code == 404
