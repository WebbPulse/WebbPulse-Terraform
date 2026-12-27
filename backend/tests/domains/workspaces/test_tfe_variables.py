"""The `tfe.v2` variable and variable set listings that go-tfe and audits read.

Each listing answers in HCP's JSON:API `vars` shape, never carries a sensitive value,
refuses a caller without `variables:read`, and answers only the `WebbPulse`
organization; a run's API token sees only its own workspace's variables.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from app.common.core.auth import RUN_TOKEN_WORKSPACE_BOUND_CODE, VARIABLES_READ, WORKSPACES_READ
from tests.conftest import WORKSPACE_PAYLOAD

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI
    from httpx2 import Response

API = "/api/v2"
ORG = f"{API}/organizations/WebbPulse"
JSON_API = "application/vnd.api+json"
SECRET = "hidden-pem-value"  # noqa: S105
READ_GRANT = ["workspaces:read", "variables:read", "registry:read"]
UNKNOWN_WORKSPACE = "ws-01JBQ0000000000000000000AA"


def _by_name(workspace: str, organization: str = "WebbPulse") -> dict[str, str]:
    """The two filters `GET /vars` names a workspace with.

    Args:
        workspace: The workspace's name.
        organization: The organization's name.

    Returns:
        The query parameters.
    """
    return {"filter[organization][name]": organization, "filter[workspace][name]": workspace}


def _seed(auth_client: TestClient, workspace_id: str) -> None:
    """Store a plain, an environment, an HCL and a sensitive variable through the v1 API.

    Args:
        auth_client: A client holding every human scope.
        workspace_id: The workspace to store them on.
    """
    base = f"/api/v1/workspaces/{workspace_id}/variables"
    bodies: dict[str, dict[str, Any]] = {
        "region": {"value": "us-west-2", "category": "terraform", "sensitive": False},
        "TF_LOG": {"value": "INFO", "category": "env", "sensitive": False},
        "tags": {"value": '{ team = "tf" }', "category": "terraform", "hcl": True, "sensitive": False},
        "github_app_pem_file": {"value": SECRET, "category": "terraform", "sensitive": True},
    }
    for key, body in bodies.items():
        response = auth_client.put(f"{base}/{key}", json=body)
        assert response.status_code in {200, 201}, response.text


def _assert_listing(response: Response, workspace_id: str) -> None:
    """The four seeded variables in HCP's `vars` shape, the sensitive value withheld.

    Args:
        response: The listing's answer.
        workspace_id: The workspace the variables belong to.
    """
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(JSON_API)
    assert SECRET not in response.text
    body = response.json()
    assert body["meta"]["pagination"]["total-count"] == 4
    variables = {item["attributes"]["key"]: item for item in body["data"]}
    region = variables["region"]
    assert region["type"] == "vars"
    assert region["id"]
    assert region["attributes"]["value"] == "us-west-2"
    assert region["attributes"]["category"] == "terraform"
    assert region["attributes"]["hcl"] is False
    assert region["attributes"]["sensitive"] is False
    assert region["relationships"]["configurable"]["data"] == {"type": "workspaces", "id": workspace_id}
    env = variables["TF_LOG"]["attributes"]
    assert env["category"] == "env"
    assert env["hcl"] is False
    hcl = variables["tags"]["attributes"]
    assert hcl["category"] == "terraform"
    assert hcl["hcl"] is True
    secret = variables["github_app_pem_file"]["attributes"]
    assert secret["sensitive"] is True
    assert secret["value"] is None


def test_workspace_vars_lists_every_variable_with_its_flags(
    auth_client: TestClient, scoped_client: Callable[..., TestClient], workspace: dict[str, Any]
) -> None:
    """go-tfe's `Variables.List` gets each key, category and flag, and no sensitive value."""
    workspace_id = workspace["workspace_id"]
    _seed(auth_client, workspace_id)

    response = scoped_client(WORKSPACES_READ, VARIABLES_READ).get(f"{API}/workspaces/{workspace_id}/vars")

    _assert_listing(response, workspace_id)


def test_vars_by_organization_and_workspace_name(
    auth_client: TestClient, scoped_client: Callable[..., TestClient], workspace: dict[str, Any]
) -> None:
    """HCP's older listing names the workspace by organization and name, with the same body."""
    workspace_id = workspace["workspace_id"]
    _seed(auth_client, workspace_id)

    response = scoped_client(WORKSPACES_READ, VARIABLES_READ).get(
        f"{API}/vars", params=_by_name(WORKSPACE_PAYLOAD["name"])
    )

    _assert_listing(response, workspace_id)


def test_varsets_are_an_empty_page(scoped_client: Callable[..., TestClient]) -> None:
    """The plane has no variable sets, so the listing is an empty page rather than a 404."""
    response = scoped_client(WORKSPACES_READ, VARIABLES_READ).get(f"{ORG}/varsets")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(JSON_API)
    body = response.json()
    assert body["data"] == []
    assert body["meta"]["pagination"]["total-count"] == 0


def test_the_listings_paginate(auth_client: TestClient, workspace: dict[str, Any]) -> None:
    """`page[size]` splits the variables into pages go-tfe walks."""
    workspace_id = workspace["workspace_id"]
    _seed(auth_client, workspace_id)

    response = auth_client.get(f"{API}/workspaces/{workspace_id}/vars", params={"page[size]": 2})

    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["data"]) == 2
    assert body["meta"]["pagination"]["total-count"] == 4
    assert SECRET not in response.text


@pytest.mark.parametrize(
    ("path", "params"),
    [
        (f"{API}/workspaces/{UNKNOWN_WORKSPACE}/vars", None),
        (f"{API}/vars", _by_name(WORKSPACE_PAYLOAD["name"])),
        (f"{ORG}/varsets", None),
    ],
)
def test_no_credential_is_a_json_api_401(client: TestClient, path: str, params: dict[str, str] | None) -> None:
    """An anonymous caller is refused before anything is read."""
    response = client.get(path, params=params)

    assert response.status_code == 401, response.text
    assert response.json()["errors"][0]["status"] == "401"


@pytest.mark.usefixtures("workspace")
@pytest.mark.parametrize(
    ("path", "params"),
    [
        (f"{API}/vars", _by_name(WORKSPACE_PAYLOAD["name"])),
        (f"{ORG}/varsets", None),
    ],
)
def test_a_key_without_variables_read_is_a_json_api_403(
    scoped_client: Callable[..., TestClient], path: str, params: dict[str, str] | None
) -> None:
    """`workspaces:read` alone, which a `terraform login` key may hold, lists no variables."""
    response = scoped_client(WORKSPACES_READ).get(path, params=params)

    assert response.status_code == 403, response.text
    assert response.json()["errors"][0]["status"] == "403"


def test_workspace_vars_needs_variables_read(
    auth_client: TestClient, scoped_client: Callable[..., TestClient], workspace: dict[str, Any]
) -> None:
    """A key without `variables:read` is refused a workspace's variables, and sees no value."""
    workspace_id = workspace["workspace_id"]
    _seed(auth_client, workspace_id)

    refused = scoped_client(WORKSPACES_READ).get(f"{API}/workspaces/{workspace_id}/vars")
    no_workspaces = scoped_client(VARIABLES_READ).get(f"{API}/workspaces/{workspace_id}/vars")

    assert refused.status_code == 403, refused.text
    assert no_workspaces.status_code == 403, no_workspaces.text
    assert "us-west-2" not in refused.text


@pytest.mark.usefixtures("workspace")
def test_another_organization_is_a_json_api_404(auth_client: TestClient) -> None:
    """Only `WebbPulse` is served, so another organization's names find nothing."""
    by_name = auth_client.get(f"{API}/vars", params=_by_name(WORKSPACE_PAYLOAD["name"], "hashicorp"))
    varsets = auth_client.get(f"{API}/organizations/hashicorp/varsets")

    assert by_name.status_code == 404, by_name.text
    assert by_name.json()["errors"][0]["status"] == "404"
    assert varsets.status_code == 404, varsets.text
    assert varsets.json()["errors"][0]["status"] == "404"


def test_an_unknown_workspace_is_a_json_api_404(auth_client: TestClient) -> None:
    """An id or a name no workspace holds is not found."""
    by_id = auth_client.get(f"{API}/workspaces/{UNKNOWN_WORKSPACE}/vars")
    by_name = auth_client.get(f"{API}/vars", params=_by_name("nope"))

    assert by_id.status_code == 404, by_id.text
    assert by_id.json()["errors"][0]["status"] == "404"
    assert by_name.status_code == 404, by_name.text


def test_a_malformed_workspace_id_is_refused(auth_client: TestClient) -> None:
    """An id that is not a workspace id never reaches the table."""
    response = auth_client.get(f"{API}/workspaces/not-a-workspace/vars")

    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    "params",
    [
        {"filter[organization][name]": "WebbPulse"},
        {"filter[workspace][name]": WORKSPACE_PAYLOAD["name"]},
        {},
    ],
)
def test_vars_by_name_needs_both_filters(auth_client: TestClient, params: dict[str, str]) -> None:
    """HCP requires both names, so a listing missing either is a JSON:API 422."""
    response = auth_client.get(f"{API}/vars", params=params)

    assert response.status_code == 422, response.text
    assert response.json()["errors"][0]["status"] == "422"


@pytest.fixture
def api_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment whose API origin is set, so a run's bundle carries an API token.

    Args:
        monkeypatch: pytest's environment patcher.
    """
    monkeypatch.setenv("API_BASE_URL", "https://api.terraform.example.test/")


@pytest.fixture
def other_workspace(auth_client: TestClient) -> dict[str, Any]:
    """A second workspace, with a sensitive and a plain variable, that the run is not in.

    Args:
        auth_client: A client holding every human scope.

    Returns:
        The created workspace.
    """
    response = auth_client.post("/api/v1/workspaces", json={**WORKSPACE_PAYLOAD, "name": "someone-else"})
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    _seed(auth_client, created["workspace_id"])
    return created


@pytest.mark.usefixtures("api_origin")
def test_a_run_token_lists_only_its_own_workspace_variables(
    app: FastAPI,
    auth_client: TestClient,
    created_run: dict[str, Any],
    runner_client: TestClient,
    other_workspace: dict[str, Any],
) -> None:
    """A run's API token is refused another workspace's variables by id and by name."""
    grant = auth_client.patch(
        f"/api/v1/workspaces/{created_run['workspace_id']}", json={"run_api_token_scopes": READ_GRANT}
    )
    assert grant.status_code == 200, grant.text
    bundle = runner_client.get(f"/api/v1/runs/{created_run['run_id']}/bundle")
    assert bundle.status_code == 200, bundle.text
    token = bundle.json()["api"]["token"]

    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        by_id = client.get(f"{API}/workspaces/{other_workspace['workspace_id']}/vars")
        by_name = client.get(f"{API}/vars", params=_by_name(other_workspace["name"]))
        own = client.get(f"{API}/vars", params=_by_name(WORKSPACE_PAYLOAD["name"]))

    assert by_id.status_code == 403, by_id.text
    assert by_id.json()["errors"][0]["code"] == RUN_TOKEN_WORKSPACE_BOUND_CODE
    assert by_name.status_code == 404, by_name.text
    assert SECRET not in by_id.text + by_name.text
    assert "us-west-2" not in by_id.text + by_name.text
    assert own.status_code == 200, own.text
