"""The resolver the runner's policy stage reads: which sets reach one workspace, and how.

A set reaches a workspace through the organization (`global`), the workspace's
project or the workspace itself. Nothing attached means an empty answer, which is
how the runs domain skips the stage; a set with nothing to evaluate yet carries no
source, so the stage fails closed rather than passing.
"""

from __future__ import annotations

import json
from typing import Any

import boto3
import pytest

from app.common.core.auth import ADMIN, ALL_SCOPES
from app.common.db import repositories
from app.common.policies.sets import bundle_key, effective_policy_sets, resolve_enforcement, set_key, version_key
from tests.conftest import ARTIFACTS_BUCKET, REGION

API = "/api/v2"
JSON_API = "application/vnd.api+json"
SETS = f"{API}/organizations/WebbPulse/policy-sets"


def _send(client, method: str, path: str, body: dict[str, Any] | None = None):
    """Send a JSON:API request the way go-tfe does."""
    content = json.dumps(body) if body is not None else None
    return client.request(method, path, content=content, headers={"Content-Type": JSON_API})


def _set(client, name: str, **attributes: Any) -> str:
    """A created set's id."""
    body = {"data": {"type": "policy-sets", "attributes": {"name": name, "kind": "opa", **attributes}}}
    response = _send(client, "POST", SETS, body)
    assert response.status_code == 201, response.text
    return str(response.json()["data"]["id"])


def _attach(client, policy_set_id: str, scope: str, *ids: str) -> None:
    """Attach `ids` at `scope`, asserting it took."""
    body = {"data": [{"type": scope, "id": entry} for entry in ids]}
    response = _send(client, "POST", f"{API}/policy-sets/{policy_set_id}/relationships/{scope}", body)
    assert response.status_code == 204, response.text


def _workspace_row(workspace_id: str) -> dict[str, Any]:
    """The stored workspace row the runs domain hands the resolver."""
    row = repositories.workspaces().get({"workspace_id": workspace_id})
    assert row is not None
    return row


def _project(client, name: str) -> str:
    """A created project's id."""
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return str(response.json()["project_id"])


def _upload(client, policy_set_id: str) -> str:
    """Open a version, land its bundle and settle it, returning the version id."""
    version_id = str(client.post(f"{API}/policy-sets/{policy_set_id}/versions").json()["data"]["id"])
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=bundle_key(policy_set_id, version_id), Body=b"bundle"
    )
    assert client.get(f"{API}/policy-set-versions/{version_id}").json()["data"]["attributes"]["status"] == "ready"
    return version_id


def _object_versions(key: str) -> list[str]:
    """Every S3 version id at `key`, newest first."""
    listed = boto3.client("s3", region_name=REGION).list_object_versions(Bucket=ARTIFACTS_BUCKET, Prefix=key)
    return [version.get("VersionId", "") for version in listed.get("Versions", [])]


def test_nothing_attached_resolves_to_nothing(auth_client, workspace):
    """With sets that reach elsewhere, the workspace has no stage to run."""
    _set(auth_client, "unattached")
    assert effective_policy_sets(_workspace_row(workspace["workspace_id"])) == []


def test_sets_reach_through_the_organization_project_and_workspace(auth_client, workspace):
    """Each scope reaches the workspace, and a set attached twice says both, broadest first."""
    workspace_id = workspace["workspace_id"]
    project_id = _project(auth_client, "Platform")
    assert auth_client.patch(f"/api/v1/workspaces/{workspace_id}", json={"project_id": project_id}).status_code == 200

    _set(auth_client, "a-org", **{"global": True})
    by_project = _set(auth_client, "b-project")
    _attach(auth_client, by_project, "projects", project_id)
    by_workspace = _set(auth_client, "c-workspace")
    _attach(auth_client, by_workspace, "workspaces", workspace_id)
    both = _set(auth_client, "d-both", **{"global": True})
    _attach(auth_client, both, "projects", project_id)
    _attach(auth_client, both, "workspaces", workspace_id)
    other_project = _set(auth_client, "e-other-project")
    _attach(auth_client, other_project, "projects", "prj-default")

    effective = effective_policy_sets(_workspace_row(workspace_id))
    assert [(entry["name"], entry["attached_via"]) for entry in effective] == [
        ("a-org", ["organization"]),
        ("b-project", ["project"]),
        ("c-workspace", ["workspace"]),
        ("d-both", ["organization", "project", "workspace"]),
    ]


def test_the_default_project_reaches_a_workspace_with_no_project(auth_client, workspace):
    """A workspace never moved sits in `prj-default`, which sets can attach to."""
    policy_set_id = _set(auth_client, "defaults")
    _attach(auth_client, policy_set_id, "projects", "prj-default")
    effective = effective_policy_sets(_workspace_row(workspace["workspace_id"]))
    assert [entry["policy_set_id"] for entry in effective] == [policy_set_id]


def test_a_detached_set_stops_reaching_the_workspace(auth_client, workspace):
    """Detaching is reflected on the next resolve."""
    workspace_id = workspace["workspace_id"]
    policy_set_id = _set(auth_client, "temporary")
    _attach(auth_client, policy_set_id, "workspaces", workspace_id)
    assert effective_policy_sets(_workspace_row(workspace_id))
    body = {"data": [{"type": "workspaces", "id": workspace_id}]}
    detached = _send(auth_client, "DELETE", f"{API}/policy-sets/{policy_set_id}/relationships/workspaces", body)
    assert detached.status_code == 204
    assert effective_policy_sets(_workspace_row(workspace_id)) == []


def test_mandatory_resolves_by_whether_the_set_is_overridable():
    """HCP's `mandatory` is soft on an overridable set and hard otherwise; other levels stand."""
    assert resolve_enforcement("mandatory", overridable=True) == "soft-mandatory"
    assert resolve_enforcement("mandatory", overridable=False) == "hard-mandatory"
    assert resolve_enforcement("advisory", overridable=False) == "advisory"
    assert resolve_enforcement("hard-mandatory", overridable=True) == "hard-mandatory"


def test_policies_carry_their_resolved_enforcement(auth_client, workspace):
    """Each policy arrives with the level the stage enforces."""
    workspace_id = workspace["workspace_id"]
    policies = [
        {"name": "deny", "query": "data.terraform.deny", "enforcement-level": "mandatory"},
        {"name": "warn", "query": "data.terraform.warn"},
    ]
    policy_set_id = _set(auth_client, "levels", overridable=True, policies=policies)
    _attach(auth_client, policy_set_id, "workspaces", workspace_id)
    (entry,) = effective_policy_sets(_workspace_row(workspace_id))
    assert entry["overridable"] is True
    assert entry["kind"] == "opa"
    assert entry["policies"] == [
        {"name": "deny", "query": "data.terraform.deny", "enforcement_level": "soft-mandatory"},
        {"name": "warn", "query": "data.terraform.warn", "enforcement_level": "advisory"},
    ]


def test_a_set_without_a_ready_bundle_has_no_source(auth_client, workspace):
    """A pending upload is nothing to evaluate, so the stage sees no source and fails closed."""
    workspace_id = workspace["workspace_id"]
    policy_set_id = _set(auth_client, "pending")
    _attach(auth_client, policy_set_id, "workspaces", workspace_id)
    auth_client.post(f"{API}/policy-sets/{policy_set_id}/versions")
    (entry,) = effective_policy_sets(_workspace_row(workspace_id))
    assert entry["source"] is None


def test_an_uploaded_bundle_is_the_source_by_s3_reference(auth_client, workspace):
    """The stage reads the bundle from the bucket and key the resolver names."""
    workspace_id = workspace["workspace_id"]
    policy_set_id = _set(auth_client, "uploaded")
    _attach(auth_client, policy_set_id, "workspaces", workspace_id)
    version_id = _upload(auth_client, policy_set_id)
    (entry,) = effective_policy_sets(_workspace_row(workspace_id))
    assert entry["source"] == {
        "type": "upload",
        "policy_set_version_id": version_id,
        "bucket": ARTIFACTS_BUCKET,
        "key": bundle_key(policy_set_id, version_id),
        "object_version_id": _object_versions(bundle_key(policy_set_id, version_id))[0],
    }


def test_a_version_settled_without_an_s3_version_has_no_source(auth_client, workspace):
    """A bundle that was never pinned could be anything by now, so it is not evaluated."""
    workspace_id = workspace["workspace_id"]
    policy_set_id = _set(auth_client, "unpinned")
    _attach(auth_client, policy_set_id, "workspaces", workspace_id)
    version_id = _upload(auth_client, policy_set_id)
    repositories.policy_sets().update_attributes(
        version_key(policy_set_id, version_id), set_values={"object_version_id": ""}
    )
    (entry,) = effective_policy_sets(_workspace_row(workspace_id))
    assert entry["source"] is None


@pytest.mark.parametrize(
    "stored",
    [
        {"policies_path": "../secrets"},
        {"policies_path": "/etc"},
        {"vcs_repo": {"identifier": "WebbPulse/..", "branch": "", "ingress_submodules": False}},
    ],
)
def test_a_stored_value_that_climbs_out_has_no_source(auth_client, workspace, stored):
    """A row written before the API refused traversal is still never fetched."""
    workspace_id = workspace["workspace_id"]
    policy_set_id = _set(auth_client, "climber")
    _attach(auth_client, policy_set_id, "workspaces", workspace_id)
    _upload(auth_client, policy_set_id)
    repositories.policy_sets().update_attributes(set_key(policy_set_id), set_values=stored)
    (entry,) = effective_policy_sets(_workspace_row(workspace_id))
    assert entry["source"] is None


def test_a_vcs_set_is_sourced_from_its_repository(auth_client, workspace):
    """A repository-backed set names the repository, branch and path to fetch."""
    workspace_id = workspace["workspace_id"]
    repo = {"identifier": "WebbPulse/policies", "branch": "main"}
    policy_set_id = _set(auth_client, "from-git", **{"vcs-repo": repo, "policies-path": "opa"})
    _attach(auth_client, policy_set_id, "workspaces", workspace_id)
    (entry,) = effective_policy_sets(_workspace_row(workspace_id))
    assert entry["source"] == {
        "type": "vcs",
        "identifier": "WebbPulse/policies",
        "branch": "main",
        "policies_path": "opa",
        "ingress_submodules": False,
    }


def test_the_v1_route_shows_the_effective_sets_without_bucket_details(auth_client, workspace):
    """The console's view of the resolver names the version, not where its bundle lives."""
    workspace_id = workspace["workspace_id"]
    policy_set_id = _set(auth_client, "visible", **{"global": True})
    version_id = _upload(auth_client, policy_set_id)
    response = auth_client.get(f"/api/v1/workspaces/{workspace_id}/policy-sets")
    assert response.status_code == 200, response.text
    (item,) = response.json()["items"]
    assert item["policy_set_id"] == policy_set_id
    assert item["attached_via"] == ["organization"]
    assert item["source"] == "upload"
    assert item["policy_set_version_id"] == version_id
    assert "bucket" not in json.dumps(item)


def test_the_v1_route_needs_admin_and_a_real_workspace(scoped_client, auth_client, workspace):
    """A non-admin key is refused, and an unknown workspace is a 404."""
    path = f"/api/v1/workspaces/{workspace['workspace_id']}/policy-sets"
    assert scoped_client(*(scope for scope in ALL_SCOPES if scope != ADMIN)).get(path).status_code == 403
    assert auth_client.get("/api/v1/workspaces/ws-01ARZ3NDEKTSV4RRFFQ69G5FAV/policy-sets").status_code == 404
