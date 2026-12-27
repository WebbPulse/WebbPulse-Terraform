"""The policies domain's `/api/v1` routes: the policy sets a workspace's runs are checked against.

The sets themselves are managed through `tfe.v2`, as go-tfe and the provider manage
them. This route answers the resolver's view for one workspace, so the console and
an operator see which sets reach it and at what enforcement, before any run does.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel

from app.common.core.auth import ADMIN, run_api_workspace_binding, scopes
from app.common.policies.sets import AttachmentScope, EffectivePolicySet, EnforcementLevel, effective_policy_sets
from app.common.workspaces.reads import WorkspaceNotFoundError, get_workspace

router = APIRouter(dependencies=[Depends(run_api_workspace_binding)])

WorkspaceId = Path(min_length=4, max_length=64, pattern=r"^ws-[0-9A-HJKMNP-TV-Z]{26}$")


class EffectivePolicy(BaseModel):
    """One policy as a run on the workspace evaluates it."""

    name: str
    query: str
    enforcement_level: EnforcementLevel


class EffectivePolicySetView(BaseModel):
    """One set reaching the workspace, and the scopes it reaches it through."""

    policy_set_id: str
    name: str
    kind: str
    overridable: bool
    attached_via: list[AttachmentScope]
    policies: list[EffectivePolicy]
    policies_path: str
    policy_tool_version: str
    source: Literal["upload", "vcs"] | None
    policy_set_version_id: str | None


class EffectivePolicySetList(BaseModel):
    """Every set a run on the workspace is checked against, ordered by name."""

    items: list[EffectivePolicySetView]


def _view(entry: EffectivePolicySet) -> EffectivePolicySetView:
    """The resolver's entry without the bucket and key it fetches the bundle from."""
    source = entry["source"]
    return EffectivePolicySetView(
        policy_set_id=entry["policy_set_id"],
        name=entry["name"],
        kind=entry["kind"],
        overridable=entry["overridable"],
        attached_via=entry["attached_via"],
        policies=[EffectivePolicy(**policy) for policy in entry["policies"]],
        policies_path=entry["policies_path"],
        policy_tool_version=entry["policy_tool_version"],
        source=source["type"] if source is not None else None,
        policy_set_version_id=source["policy_set_version_id"]
        if source is not None and source["type"] == "upload"
        else None,
    )


@router.get(
    "/workspaces/{workspace_id}/policy-sets",
    response_model=EffectivePolicySetList,
    dependencies=[Depends(scopes(ADMIN))],
)
def list_effective_policy_sets(workspace_id: str = WorkspaceId) -> EffectivePolicySetList:
    """The policy sets a run on this workspace evaluates, through the organization, its project or itself."""
    try:
        workspace = get_workspace(workspace_id)
    except WorkspaceNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such workspace.") from error
    return EffectivePolicySetList(items=[_view(entry) for entry in effective_policy_sets(workspace)])
