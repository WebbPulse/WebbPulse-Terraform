"""Policy sets and their versions rendered in the JSON:API shapes go-tfe unmarshals."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from app.common.policies.sets import (
    OPA_KIND,
    UPLOAD_SOURCE,
    stored_ids,
    stored_policies,
    stored_vcs_repo,
)
from app.common.tfe.jsonapi import linkage, resource, timestamp
from app.common.tfe.resources import ORGANIZATION

if TYPE_CHECKING:
    from collections.abc import Mapping

POLICY_SETS_TYPE: Final = "policy-sets"
POLICY_SET_VERSIONS_TYPE: Final = "policy-set-versions"


def _to_many(resource_type: str, ids: list[str]) -> dict[str, Any]:
    """A to-many relationship listing every related id."""
    return {"data": [{"type": resource_type, "id": entry} for entry in ids]}


def policy_set_resource(row: Mapping[str, object]) -> dict[str, Any]:
    """One set as go-tfe's `PolicySet`.

    `policies` is the plane's extension: each OPA policy's name, query and declared
    enforcement level, which HCP reads from the bundle's `policies.hcl` instead.
    """
    policy_set_id = str(row["pk"])
    workspace_ids = stored_ids(row.get("workspace_ids"))
    project_ids = stored_ids(row.get("project_ids"))
    policies = stored_policies(row.get("policies"))
    repo = stored_vcs_repo(row.get("vcs_repo"))
    vcs_repo: dict[str, Any] | None = None
    if repo is not None:
        vcs_repo = {
            "identifier": repo["identifier"],
            "branch": repo["branch"],
            "ingress-submodules": repo["ingress_submodules"],
            "display-identifier": repo["identifier"],
        }
    attributes: dict[str, Any] = {
        "name": str(row.get("name", "")),
        "description": str(row.get("description", "") or ""),
        "kind": str(row.get("kind", OPA_KIND)),
        "global": bool(row.get("global", False)),
        "overridable": bool(row.get("overridable", False)),
        "agent-enabled": bool(row.get("agent_enabled", False)),
        "policy-tool-version": str(row.get("policy_tool_version", "") or ""),
        "policies-path": str(row.get("policies_path", "") or ""),
        "vcs-repo": vcs_repo,
        "policy-count": len(policies),
        "workspace-count": len(workspace_ids),
        "project-count": len(project_ids),
        "policies": [
            {"name": policy["name"], "query": policy["query"], "enforcement-level": policy["enforcement_level"]}
            for policy in policies
        ],
        "created-at": timestamp(row.get("created_at")),
        "updated-at": timestamp(row.get("updated_at")),
    }
    newest = str(row.get("newest_version_id", "") or "") or None
    current = str(row.get("current_version_id", "") or "") or None
    relationships = {
        "organization": linkage("organizations", ORGANIZATION),
        "workspaces": _to_many("workspaces", workspace_ids),
        "projects": _to_many("projects", project_ids),
        "workspace-exclusions": {"data": []},
        "policies": {"data": []},
        "newest-version": linkage(POLICY_SET_VERSIONS_TYPE, newest),
        "current-version": linkage(POLICY_SET_VERSIONS_TYPE, current),
    }
    return resource(
        POLICY_SETS_TYPE,
        policy_set_id,
        attributes,
        relationships=relationships,
        links={"self": f"/api/v2/policy-sets/{policy_set_id}"},
    )


def policy_set_version_resource(row: Mapping[str, object], *, upload_url: str | None = None) -> dict[str, Any]:
    """One version as go-tfe's `PolicySetVersion`; `links.upload` only while it is pending."""
    version_id = str(row["policy_set_version_id"])
    status = str(row.get("status", "pending"))
    attributes: dict[str, Any] = {
        "source": str(row.get("source", UPLOAD_SOURCE)),
        "status": status,
        "status-timestamps": {
            name.replace("_", "-"): stamp
            for name in ("pending_at", "ready_at", "errored_at")
            if (stamp := timestamp(row.get(name))) is not None
        },
        "error": str(row.get("error", "") or "") or None,
        "error-message": str(row.get("error", "") or "") or None,
        "created-at": timestamp(row.get("created_at")),
        "updated-at": timestamp(row.get("updated_at")),
    }
    links: dict[str, Any] = {"self": f"/api/v2/policy-set-versions/{version_id}"}
    if upload_url is not None and status == "pending":
        links["upload"] = upload_url
    return resource(
        POLICY_SET_VERSIONS_TYPE,
        version_id,
        attributes,
        relationships={"policy-set": linkage(POLICY_SETS_TYPE, str(row["pk"]))},
        links=links,
    )
