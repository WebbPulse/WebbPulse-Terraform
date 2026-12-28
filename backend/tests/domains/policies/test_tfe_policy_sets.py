"""The `tfe.v2` policy set routes go-tfe's `PolicySets` and `PolicySetVersions` call.

Sets are created, read, edited and deleted; versions are opened and uploaded to
through a presigned PUT and settle on read; sets attach and detach at the project
and workspace scopes; and every route is for organization admins alone.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from webbpulse.audit import AuditQuery

from app.common import audit
from app.common.core.auth import ADMIN, ALL_SCOPES, WORKSPACES_READ, WORKSPACES_WRITE
from app.common.db import repositories
from app.common.policies.sets import POLICY_BUNDLE_MAX_BYTES, bundle_key, name_claim_key, set_key
from tests.conftest import ARTIFACTS_BUCKET, REGION

API = "/api/v2"
JSON_API = "application/vnd.api+json"
SETS = f"{API}/organizations/WebbPulse/policy-sets"
POLICIES = [
    {"name": "no-public-buckets", "query": "data.terraform.deny", "enforcement-level": "hard-mandatory"},
    {"name": "tagging", "query": "data.terraform.tags.deny"},
]


def _send(client, method: str, path: str, body: dict[str, Any] | None = None):
    """Send a JSON:API request the way go-tfe does."""
    content = json.dumps(body) if body is not None else None
    return client.request(method, path, content=content, headers={"Content-Type": JSON_API})


def _create(client, name: str = "baseline", relationships: dict[str, Any] | None = None, **attributes: Any):
    """POST a policy set with go-tfe's body."""
    data: dict[str, Any] = {"type": "policy-sets", "attributes": {"name": name, "kind": "opa", **attributes}}
    if relationships:
        data["relationships"] = relationships
    return _send(client, "POST", SETS, {"data": data})


def _created(client, name: str = "baseline", **attributes: Any) -> dict[str, Any]:
    """A created set's resource, asserting the create succeeded."""
    response = _create(client, name, **attributes)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _identifiers(resource_type: str, *ids: str) -> dict[str, Any]:
    """A relationship body listing `ids`."""
    return {"data": [{"type": resource_type, "id": entry} for entry in ids]}


def _land(key: str, body: bytes = b"bundle") -> None:
    """Put an object at `key`, the way the client's presigned PUT would."""
    boto3.client("s3", region_name=REGION).put_object(Bucket=ARTIFACTS_BUCKET, Key=key, Body=body)


def _project(client, name: str) -> str:
    """A created project's id."""
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return str(response.json()["project_id"])


def test_create_answers_the_go_tfe_policy_set_shape(auth_client):
    """The create answer carries every attribute and relationship go-tfe decodes."""
    response = _create(auth_client, description="Estate baseline.", overridable=True, policies=POLICIES)
    assert response.status_code == 201, response.text
    assert response.headers["content-type"].startswith(JSON_API)
    data = response.json()["data"]
    assert data["type"] == "policy-sets"
    assert data["id"].startswith("polset-")
    attributes = data["attributes"]
    assert attributes["name"] == "baseline"
    assert attributes["description"] == "Estate baseline."
    assert attributes["kind"] == "opa"
    assert attributes["global"] is False
    assert attributes["overridable"] is True
    assert attributes["policy-count"] == 2
    assert attributes["workspace-count"] == 0
    assert attributes["project-count"] == 0
    assert attributes["vcs-repo"] is None
    assert attributes["created-at"].endswith("Z")
    assert attributes["policies"][1] == {
        "name": "tagging",
        "query": "data.terraform.tags.deny",
        "enforcement-level": "advisory",
    }
    relationships = data["relationships"]
    assert relationships["organization"] == {"data": {"type": "organizations", "id": "WebbPulse"}}
    assert relationships["workspaces"] == {"data": []}
    assert relationships["projects"] == {"data": []}
    assert relationships["newest-version"] == {"data": None}
    assert relationships["current-version"] == {"data": None}


def test_a_set_is_listed_read_edited_and_deleted(auth_client):
    """The full lifecycle through the API, ending with nothing left in the table."""
    created = _created(auth_client, policies=POLICIES)
    policy_set_id = created["id"]
    _created(auth_client, "other")

    listed = auth_client.get(SETS, params={"search[name]": "base"})
    assert listed.status_code == 200, listed.text
    assert [entry["id"] for entry in listed.json()["data"]] == [policy_set_id]
    assert listed.json()["meta"]["pagination"]["total-count"] == 1
    assert len(auth_client.get(SETS).json()["data"]) == 2

    read = auth_client.get(f"{API}/policy-sets/{policy_set_id}")
    assert read.status_code == 200, read.text
    assert read.json()["data"]["attributes"]["name"] == "baseline"

    edited = _send(
        auth_client,
        "PATCH",
        f"{API}/policy-sets/{policy_set_id}",
        {"data": {"type": "policy-sets", "attributes": {"name": "estate", "global": True, "description": "All."}}},
    )
    assert edited.status_code == 200, edited.text
    attributes = edited.json()["data"]["attributes"]
    assert attributes["name"] == "estate"
    assert attributes["global"] is True
    assert attributes["policy-count"] == 2

    assert _create(auth_client, "baseline").status_code == 201

    deleted = auth_client.delete(f"{API}/policy-sets/{policy_set_id}")
    assert deleted.status_code == 204
    assert auth_client.get(f"{API}/policy-sets/{policy_set_id}").status_code == 404
    repository = repositories.policy_sets()
    assert repository.get(set_key(policy_set_id)) is None
    assert repository.get(name_claim_key("estate")) is None


def test_a_name_is_unique_ignoring_case(auth_client):
    """A second set, or a rename, onto a held name is a 409."""
    _created(auth_client, "baseline")
    other = _created(auth_client, "other")

    duplicate = _create(auth_client, "BASELINE")
    assert duplicate.status_code == 409
    assert duplicate.json()["errors"][0]["status"] == "409"

    renamed = _send(
        auth_client,
        "PATCH",
        f"{API}/policy-sets/{other['id']}",
        {"data": {"type": "policy-sets", "attributes": {"name": "Baseline"}}},
    )
    assert renamed.status_code == 409


@pytest.mark.parametrize(
    "attributes",
    [
        {"kind": "sentinel"},
        {"name": "has spaces"},
        {"policies": [{"name": "p", "query": "data.x", "enforcement-level": "blocking"}]},
        {"policies": [{"name": "p"}]},
        {"policies": [{"name": "p", "query": "data.x"}, {"name": "P", "query": "data.y"}]},
        {"global": "yes"},
        {"vcs-repo": {"identifier": "not a repo"}},
        {"vcs-repo": {"identifier": "../policies"}},
        {"vcs-repo": {"identifier": "WebbPulse/.."}},
        {"vcs-repo": {"identifier": "./policies"}},
        {"vcs-repo": {"identifier": "WebbPulse/policies\n"}},
        {"policies-path": "../secrets"},
        {"policies-path": "opa/../../secrets"},
        {"policies-path": "/etc"},
        {"policies-path": "opa\\..\\secrets"},
        {"policy-tool-version": "newest"},
    ],
)
def test_a_malformed_body_is_a_422(auth_client, attributes):
    """Sentinel sets, bad names, unknown levels and malformed fields are refused before anything is stored."""
    body = {"name": "baseline", "kind": "opa", **attributes}
    response = _send(auth_client, "POST", SETS, {"data": {"type": "policy-sets", "attributes": body}})
    assert response.status_code == 422, response.text
    assert auth_client.get(SETS).json()["data"] == []


def test_another_organization_is_a_404(auth_client):
    """Only `WebbPulse` holds policy sets."""
    assert auth_client.get(f"{API}/organizations/Elsewhere/policy-sets").status_code == 404


def test_an_uploaded_version_settles_ready_and_becomes_current(auth_client):
    """go-tfe PUTs to `links.upload` with no auth; the next read sees the bundle and makes it current."""
    policy_set_id = _created(auth_client)["id"]

    opened = auth_client.post(f"{API}/policy-sets/{policy_set_id}/versions")
    assert opened.status_code == 201, opened.text
    data = opened.json()["data"]
    assert data["type"] == "policy-set-versions"
    assert data["id"].startswith("polsetver-")
    assert data["attributes"]["status"] == "pending"
    assert data["attributes"]["source"] == "tfe-api"
    assert data["relationships"]["policy-set"] == {"data": {"type": "policy-sets", "id": policy_set_id}}
    upload = urlparse(data["links"]["upload"])
    signed = parse_qs(upload.query)
    assert signed["X-Amz-SignedHeaders"] == ["host"]
    assert upload.path.endswith(bundle_key(policy_set_id, data["id"]))

    version = f"{API}/policy-set-versions/{data['id']}"
    assert auth_client.get(version).json()["data"]["attributes"]["status"] == "pending"

    _land(bundle_key(policy_set_id, data["id"]))
    ready = auth_client.get(version)
    assert ready.status_code == 200, ready.text
    attributes = ready.json()["data"]["attributes"]
    assert attributes["status"] == "ready"
    assert "ready-at" in attributes["status-timestamps"]
    assert "upload" not in ready.json()["data"]["links"]

    read = auth_client.get(f"{API}/policy-sets/{policy_set_id}", params={"include": "current_version,newest_version"})
    relationships = read.json()["data"]["relationships"]
    assert relationships["current-version"]["data"]["id"] == data["id"]
    assert relationships["newest-version"]["data"]["id"] == data["id"]
    assert [entry["id"] for entry in read.json()["included"]] == [data["id"]]


def test_an_oversized_bundle_errors_and_is_deleted(auth_client):
    """A bundle over the ceiling never becomes current, and its object goes."""
    policy_set_id = _created(auth_client)["id"]
    version_id = auth_client.post(f"{API}/policy-sets/{policy_set_id}/versions").json()["data"]["id"]
    key = bundle_key(policy_set_id, version_id)
    repositories.policy_sets().update_attributes(
        {"pk": policy_set_id, "sk": f"version#{version_id}"}, set_values={"max_bytes": 3}
    )
    _land(key, b"too large")

    errored = auth_client.get(f"{API}/policy-set-versions/{version_id}").json()["data"]["attributes"]
    assert errored["status"] == "errored"
    assert errored["error"]
    assert POLICY_BUNDLE_MAX_BYTES > 3
    assert "Contents" not in boto3.client("s3", region_name=REGION).list_objects_v2(Bucket=ARTIFACTS_BUCKET, Prefix=key)
    read = auth_client.get(f"{API}/policy-sets/{policy_set_id}").json()["data"]
    assert read["relationships"]["current-version"] == {"data": None}


def test_a_vcs_set_takes_no_uploaded_versions(auth_client):
    """A set reading from a repository has no versions to upload."""
    repo = {"identifier": "WebbPulse/policies", "branch": "main"}
    policy_set_id = _created(auth_client, "from-git", **{"vcs-repo": repo})["id"]
    response = auth_client.post(f"{API}/policy-sets/{policy_set_id}/versions")
    assert response.status_code == 422
    assert response.json()["errors"][0]["code"] == "POLICY_SET_VCS_BACKED"


def test_an_unknown_version_is_a_404(auth_client):
    """A version id nothing holds reads as absent."""
    response = auth_client.get(f"{API}/policy-set-versions/polsetver-01ARZ3NDEKTSV4RRFFQ69G5FAV")
    assert response.status_code == 404


def test_a_set_attaches_and_detaches_at_workspaces_and_projects(auth_client, workspace):
    """Attach and detach through the relationship routes, reflected in the counts and linkage."""
    policy_set_id = _created(auth_client)["id"]
    workspace_id = workspace["workspace_id"]
    project_id = _project(auth_client, "Platform")
    path = f"{API}/policy-sets/{policy_set_id}"

    attached = _send(auth_client, "POST", f"{path}/relationships/workspaces", _identifiers("workspaces", workspace_id))
    assert attached.status_code == 204, attached.text
    attached = _send(
        auth_client, "POST", f"{path}/relationships/projects", _identifiers("projects", project_id, "prj-default")
    )
    assert attached.status_code == 204, attached.text

    data = auth_client.get(path).json()["data"]
    assert data["attributes"]["workspace-count"] == 1
    assert data["attributes"]["project-count"] == 2
    assert data["relationships"]["workspaces"] == {"data": [{"type": "workspaces", "id": workspace_id}]}
    assert {entry["id"] for entry in data["relationships"]["projects"]["data"]} == {project_id, "prj-default"}

    detached = _send(
        auth_client, "DELETE", f"{path}/relationships/workspaces", _identifiers("workspaces", workspace_id)
    )
    assert detached.status_code == 204
    detached = _send(auth_client, "DELETE", f"{path}/relationships/projects", _identifiers("projects", "prj-default"))
    assert detached.status_code == 204

    data = auth_client.get(path).json()["data"]
    assert data["attributes"]["workspace-count"] == 0
    assert data["relationships"]["projects"] == {"data": [{"type": "projects", "id": project_id}]}


def test_create_attaches_the_workspaces_and_projects_it_names(auth_client, workspace):
    """go-tfe's create may carry `workspaces` and `projects` relationships."""
    workspace_id = workspace["workspace_id"]
    data = _created(
        auth_client,
        relationships={
            "workspaces": _identifiers("workspaces", workspace_id),
            "projects": _identifiers("projects", "prj-default"),
        },
    )
    assert data["attributes"]["workspace-count"] == 1
    assert data["attributes"]["project-count"] == 1


def test_attaching_a_missing_target_is_a_422(auth_client):
    """A workspace or project that does not exist cannot be attached, and nothing changes."""
    policy_set_id = _created(auth_client)["id"]
    path = f"{API}/policy-sets/{policy_set_id}/relationships"
    missing_workspace = _identifiers("workspaces", "ws-01ARZ3NDEKTSV4RRFFQ69G5FAV")
    missing_project = _identifiers("projects", "prj-01ARZ3NDEKTSV4RRFFQ69G5FAV")

    response = _send(auth_client, "POST", f"{path}/workspaces", missing_workspace)
    assert response.status_code == 422
    assert response.json()["errors"][0]["code"] == "POLICY_SET_TARGET_NOT_FOUND"
    assert _send(auth_client, "POST", f"{path}/projects", missing_project).status_code == 422
    assert _send(auth_client, "POST", f"{path}/workspaces", _identifiers("projects", "prj-default")).status_code == 422
    assert _send(auth_client, "POST", f"{path}/workspaces", {"data": []}).status_code == 422

    data = auth_client.get(f"{API}/policy-sets/{policy_set_id}").json()["data"]
    assert data["attributes"]["workspace-count"] == 0
    assert data["attributes"]["project-count"] == 0


def test_routes_on_an_unknown_set_are_404s(auth_client, workspace):
    """Every set route answers a 404 for an id nothing holds."""
    path = f"{API}/policy-sets/polset-01ARZ3NDEKTSV4RRFFQ69G5FAV"
    patch = {"data": {"type": "policy-sets", "attributes": {"description": "x"}}}
    assert auth_client.get(path).status_code == 404
    assert _send(auth_client, "PATCH", path, patch).status_code == 404
    assert auth_client.delete(path).status_code == 404
    assert auth_client.post(f"{path}/versions").status_code == 404
    body = _identifiers("workspaces", workspace["workspace_id"])
    assert _send(auth_client, "POST", f"{path}/relationships/workspaces", body).status_code == 404


def test_every_route_needs_admin(scoped_client, auth_client):
    """A key without `admin` reads and changes nothing, however much else it holds."""
    policy_set_id = _created(auth_client)["id"]
    others = tuple(scope for scope in ALL_SCOPES if scope != ADMIN)
    client = scoped_client(*others)
    path = f"{API}/policy-sets/{policy_set_id}"
    body = _identifiers("projects", "prj-default")
    assert client.get(SETS).status_code == 403
    assert _create(client, "mine").status_code == 403
    assert client.get(path).status_code == 403
    assert _send(client, "PATCH", path, {"data": {"type": "policy-sets", "attributes": {}}}).status_code == 403
    assert client.delete(path).status_code == 403
    assert _send(client, "POST", f"{path}/relationships/projects", body).status_code == 403
    assert client.post(f"{path}/versions").status_code == 403
    assert scoped_client(WORKSPACES_READ, WORKSPACES_WRITE).get(SETS).status_code == 403
    assert scoped_client(ADMIN).get(SETS).status_code == 200


def test_changes_are_audited(auth_client):
    """A create and an attach each leave an event on the set's audit trail."""
    policy_set_id = _created(auth_client)["id"]
    _send(
        auth_client,
        "POST",
        f"{API}/policy-sets/{policy_set_id}/relationships/projects",
        _identifiers("projects", "prj-default"),
    )
    for action in (audit.POLICY_SET_CREATED, audit.POLICY_SET_ATTACHED):
        events = audit.store().list_events(audit.AUDIT_TENANT, AuditQuery(action=action)).events
        assert [event.target.id for event in events] == [policy_set_id]
