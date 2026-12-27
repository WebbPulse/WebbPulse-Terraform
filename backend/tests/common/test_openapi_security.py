"""The OpenAPI document declares a bearer token on exactly the operations the gate guards.

The shared e2e suite reads each operation's `security` from this document and checks it
against the staging gate's identity route keys, so an operation behind
`require_identity_jwt` that declares nothing fails there as "a protected operation behind
an unflagged route". This holds the same line locally: every product operation declares
the bearer scheme, and the routes `terraform/apigateway.tf` serves without the gate declare
none, because their callers hold a run token, a signature or nothing at all.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tests.common.test_ungated_routes import ungated_route_keys

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

HTTP_METHODS = frozenset({"get", "put", "post", "delete", "patch", "head", "options"})


def _operations(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every operation in `document`, keyed `METHOD /path` as the gateway spells route keys.

    Args:
        document: An OpenAPI document.

    Returns:
        Each product operation under `/api/v1`, keyed by its route key.
    """
    return {
        f"{method.upper()} {path}": operation
        for path, item in document["paths"].items()
        if path.startswith("/api/v1/")
        for method, operation in item.items()
        if method in HTTP_METHODS
    }


def _declares_bearer(operation: dict[str, Any]) -> bool:
    """Whether an operation lists the identity bearer scheme among its requirements.

    Args:
        operation: One OpenAPI operation object.

    Returns:
        True when one of its security requirements names `HTTPBearer`.
    """
    return any("HTTPBearer" in requirement for requirement in operation.get("security", []))


def test_the_bearer_scheme_is_an_http_bearer(app: FastAPI) -> None:
    """The document publishes the scheme the guarded operations refer to."""
    schemes = app.openapi()["components"]["securitySchemes"]

    assert schemes["HTTPBearer"]["type"] == "http"
    assert schemes["HTTPBearer"]["scheme"] == "bearer"


def test_every_gated_operation_declares_the_bearer_and_no_ungated_one_does(app: FastAPI) -> None:
    """The declared set is exactly the product operations minus the gate's ungated routes."""
    operations = _operations(app.openapi())
    ungated = ungated_route_keys()

    declared = {key for key, operation in operations.items() if _declares_bearer(operation)}

    assert ungated & operations.keys(), "no ungated route is in the document, so the check is vacuous"
    assert declared == operations.keys() - ungated


def test_declaring_the_scheme_does_not_refuse_before_the_routes_own_check(client: TestClient) -> None:
    """A malformed Authorization header still gets the claims dependency's own 401."""
    response = client.get("/api/v1/workspaces", headers={"Authorization": "Basic Zm9vOmJhcg=="})

    assert response.status_code == 401
