"""The workspaces function's share of `tfe.v2`: ping, workspaces, variables, locks and config versions.

These are the calls `terraform init` makes through a `cloud {}` block before any run
exists: go-tfe's ping, the organization's entitlements, the workspace by name and,
for local operations such as `import`, the workspace's variables. Every route answers
in HCP's JSON:API shapes, and every failure as a JSON:API error document.

Served at `/api/v2` behind no authorizer, like the registry protocols, because the
CLI sends the `terraform login` key as a bearer token; the `wpk_` key is verified in
process by the same claims dependency every other route uses.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from webbpulse.identity.claims import AuthorizerClaims
from webbpulse.identity.scopes import claims_scopes

from app.common import provenance
from app.common.core.auth import (
    CONFIGS_READ,
    CONFIGS_WRITE,
    STATE_WRITE,
    VARIABLES_READ,
    WORKSPACES_READ,
    bound_workspace_id,
    claims,
    run_api_workspace_binding,
    scopes,
)
from app.common.tfe.jsonapi import (
    JsonApiRoute,
    conflict,
    document,
    not_found,
    paginate,
    request_attributes,
    unprocessable,
)
from app.common.tfe.resources import (
    API_VERSION,
    configuration_version_resource,
    entitlement_set,
    require_organization,
    variable_resource,
    workspace_resource,
)
from app.common.workspaces.reads import ConfigVersionNotFoundError, WorkspaceNotFoundError
from app.common.workspaces.reads import get_workspace as read_workspace

from . import locks
from .service import (
    CONFIG_VERSION_VCS_WORKSPACE_CODE,
    ConfigVersionVcsWorkspaceError,
    create_tfe_config_version,
    find_by_name,
    find_config_version,
    list_variables,
    list_workspaces,
    render_variable,
)

router = APIRouter(
    prefix="/api/v2",
    include_in_schema=False,
    route_class=JsonApiRoute,
    dependencies=[Depends(run_api_workspace_binding)],
)

WorkspaceId = Path(min_length=4, max_length=64, pattern=r"^ws-[0-9A-HJKMNP-TV-Z]{26}$")

WorkspaceName = Path(min_length=1, max_length=90)

ConfigVersionId = Path(min_length=4, max_length=64, pattern=r"^cv-[0-9A-HJKMNP-TV-Z]{26}$")


def _render(item: Mapping[str, Any], held: Iterable[str]) -> dict[str, Any]:
    """One workspace resource, `locked` read from the lockfile the runs share."""
    workspace_id = str(item["workspace_id"])
    return workspace_resource(item, held, locked=locks.is_locked(workspace_id))


@router.get("/ping", status_code=204)
def ping() -> Response:
    """go-tfe's handshake, answering the API version the cloud backend checks.

    `TFP-AppName` is left unset: go-tfe accepts only HCP's own two names there and
    otherwise falls back to its default, which is what an unset header gets too.
    """
    return Response(status_code=204, headers={"TFP-API-Version": API_VERSION})


@router.get("/organizations/{organization}/entitlement-set")
def read_entitlements(
    organization: str,
    _: Annotated[AuthorizerClaims, Depends(scopes(WORKSPACES_READ))],
) -> Response:
    """The organization's entitlements, read by every `cloud {}` configure."""
    require_organization(organization)
    return document(entitlement_set())


@router.get("/organizations/{organization}/workspaces/{name}")
def read_workspace_by_name(
    organization: str,
    request: Request,
    *,
    name: str = WorkspaceName,
    current: Annotated[AuthorizerClaims, Depends(scopes(WORKSPACES_READ))],
) -> Response:
    """One workspace by name, which is how the `cloud {}` block names it.

    A run's API token finds only its own workspace; any other name is not found.
    """
    require_organization(organization)
    item = find_by_name(name)
    bound = bound_workspace_id(request)
    if item is not None and bound is not None and str(item.get("workspace_id", "")) != bound:
        item = None
    if item is None:
        msg = "workspace"
        raise not_found(msg)
    return document(_render(item, claims_scopes(current)))


@router.get("/organizations/{organization}/workspaces")
def list_organization_workspaces(
    organization: str,
    request: Request,
    current: Annotated[AuthorizerClaims, Depends(scopes(WORKSPACES_READ))],
) -> Response:
    """The organization's workspaces, filtered by `search[name]` and paginated.

    Workspaces carry no tags, so a `search[tags]` or `filter[tagged]` query matches
    none, which is what a `cloud {}` block selecting by tags sees. A run's API token
    sees only its own workspace.
    """
    require_organization(organization)
    params = request.query_params
    items = list_workspaces()
    bound = bound_workspace_id(request)
    if bound is not None:
        items = [item for item in items if str(item.get("workspace_id", "")) == bound]
    if params.get("search[tags]") or any(key.startswith("filter[tagged]") for key in params):
        items = []
    needle = (params.get("search[name]") or "").lower()
    if needle:
        items = [item for item in items if needle in str(item.get("name", "")).lower()]
    items = sorted(items, key=lambda item: str(item.get("name", "")))
    page, meta = paginate(items, request)
    held = claims_scopes(current)
    return document([_render(item, held) for item in page], meta=meta)


@router.post("/organizations/{organization}/workspaces")
async def create_organization_workspace(
    request: Request,
    organization: str,
    _: Annotated[AuthorizerClaims, Depends(claims)],
) -> Response:
    """Refuse to create a workspace from the CLI, naming the workspace and what to do.

    The cloud backend creates a workspace it cannot find. A workspace here needs a run
    role and a reviewed engine version, so it is created in the UI or through
    `/api/v1/workspaces`, and the CLI shows this message instead. Any valid key gets
    the message, since a `terraform login` key carries no `workspaces:write` and a
    scope error would not say what to do.
    """
    require_organization(organization)
    attributes, _relationships = await request_attributes(request)
    name = str(attributes.get("name") or "").strip()
    named = f'Workspace "{name}" does not exist. ' if name else ""
    msg = (
        f"{named}Workspaces are not created from the CLI. "
        "Create it in the WebbPulse Terraform UI, then run terraform init again."
    )
    raise unprocessable(msg)


@router.get("/workspaces/{workspace_id}")
def read_workspace_by_id(
    *,
    workspace_id: str = WorkspaceId,
    current: Annotated[AuthorizerClaims, Depends(scopes(WORKSPACES_READ))],
) -> Response:
    """One workspace by id."""
    try:
        item = read_workspace(workspace_id)
    except WorkspaceNotFoundError as error:
        msg = "workspace"
        raise not_found(msg) from error
    return document(_render(item, claims_scopes(current)))


class VariableFilter(BaseModel):
    """The two filters HCP's `GET /vars` requires, naming one workspace by its names.

    Attributes:
        organization: `filter[organization][name]`, the organization the workspace is in.
        workspace: `filter[workspace][name]`, the workspace's name.
    """

    model_config = ConfigDict(extra="ignore")

    organization: str = Field(alias="filter[organization][name]", min_length=1, max_length=90)
    workspace: str = Field(alias="filter[workspace][name]", min_length=1, max_length=90)


def _variables_document(workspace_id: str, request: Request) -> Response:
    """One page of a workspace's variables as HCP `vars` resources, sensitive values null.

    Args:
        workspace_id: The workspace whose variables are listed.
        request: The request, read for its `page[number]` and `page[size]`.

    Returns:
        The JSON:API document with `meta.pagination`.

    Raises:
        HTTPException: The JSON:API 404 when the workspace does not exist.
    """
    try:
        rows = list_variables(workspace_id)
    except WorkspaceNotFoundError as error:
        msg = "workspace"
        raise not_found(msg) from error
    rendered: list[dict[str, Any]] = [variable_resource(render_variable(row)) for row in rows]
    page, meta = paginate(rendered, request)
    return document(page, meta=meta)


@router.get("/workspaces/{workspace_id}/all-vars")
def list_all_variables(
    request: Request,
    *,
    workspace_id: str = WorkspaceId,
    _: Annotated[AuthorizerClaims, Depends(scopes(WORKSPACES_READ, VARIABLES_READ))],
) -> Response:
    """The workspace's variables, sensitive values null, as local operations read them."""
    return _variables_document(workspace_id, request)


@router.get("/workspaces/{workspace_id}/vars")
def list_workspace_variables(
    request: Request,
    *,
    workspace_id: str = WorkspaceId,
    _: Annotated[AuthorizerClaims, Depends(scopes(WORKSPACES_READ, VARIABLES_READ))],
) -> Response:
    """The workspace's own variables, as go-tfe's `Variables.List` reads them.

    The plane has no variable sets, so a workspace's own variables are all it has and
    this answers what `all-vars` does. A sensitive variable's value is always null. A
    run's API token is refused any workspace but its own by the router's binding.

    Args:
        request: The request, read for its pagination parameters.
        workspace_id: The workspace whose variables are listed.
        _: The caller's claims, holding `workspaces:read` and `variables:read`.

    Returns:
        The JSON:API document of `vars` resources.
    """
    return _variables_document(workspace_id, request)


@router.get("/vars")
def list_variables_by_name(
    request: Request,
    names: Annotated[VariableFilter, Query()],
    _: Annotated[AuthorizerClaims, Depends(scopes(WORKSPACES_READ, VARIABLES_READ))],
) -> Response:
    """A workspace's variables named by organization and workspace name, HCP's older listing.

    Both filters are required, as HCP requires them. A run's API token finds only its
    own workspace; any other name is not found, as the workspace read by name answers.

    Args:
        request: The request, read for its pagination parameters and the token binding.
        names: The organization and workspace filters.
        _: The caller's claims, holding `workspaces:read` and `variables:read`.

    Returns:
        The JSON:API document of `vars` resources.

    Raises:
        HTTPException: The JSON:API 404 for an unknown organization or workspace, or a
            workspace a run's API token is not bound to.
    """
    require_organization(names.organization)
    item = find_by_name(names.workspace)
    bound = bound_workspace_id(request)
    if item is None or (bound is not None and str(item.get("workspace_id", "")) != bound):
        msg = "workspace"
        raise not_found(msg)
    return _variables_document(str(item["workspace_id"]), request)


@router.get("/organizations/{organization}/varsets")
def list_organization_varsets(
    organization: str,
    request: Request,
    _: Annotated[AuthorizerClaims, Depends(scopes(WORKSPACES_READ, VARIABLES_READ))],
) -> Response:
    """The organization's variable sets, which the plane does not have, so always none.

    Answering an empty page rather than a 404 lets go-tfe's `VariableSets.List` and
    audits that walk every set read the organization as having none.

    Args:
        organization: The organization named in the path.
        request: The request, read for its pagination parameters.
        _: The caller's claims, holding `workspaces:read` and `variables:read`.

    Returns:
        The empty JSON:API document with `meta.pagination`.

    Raises:
        HTTPException: The JSON:API 404 for any organization but `WebbPulse`.
    """
    require_organization(organization)
    empty: list[dict[str, Any]] = []
    page, meta = paginate(empty, request)
    return document(page, meta=meta)


@router.post("/workspaces/{workspace_id}/configuration-versions", status_code=201)
async def create_configuration_version(
    request: Request,
    *,
    workspace_id: str = WorkspaceId,
    current: Annotated[AuthorizerClaims, Depends(scopes(CONFIGS_WRITE))],
) -> Response:
    """Store a pending config version and answer its `upload-url`, as `terraform plan` asks.

    The URL is a presigned S3 PUT that signs no content type or length, because go-tfe
    uploads with no Authorization and `application/octet-stream`; the size ceiling is
    enforced when the version is read back. A workspace bound to a repository takes
    only a speculative upload, which is what `terraform plan` sends.
    """
    attributes, _relationships = await request_attributes(request)
    try:
        item, upload_url = create_tfe_config_version(
            workspace_id,
            speculative=bool(attributes.get("speculative", False)),
            auto_queue_runs=bool(attributes.get("auto-queue-runs", True)),
            provisional=attributes.get("provisional") is True,
            created_by=provenance.from_request(request, current),
        )
    except WorkspaceNotFoundError as error:
        msg = "workspace"
        raise not_found(msg) from error
    except ConfigVersionVcsWorkspaceError as error:
        raise unprocessable(str(error), error_code=CONFIG_VERSION_VCS_WORKSPACE_CODE) from error
    return document(configuration_version_resource(item, upload_url=upload_url), status_code=201)


@router.get("/configuration-versions/{config_version_id}")
def read_configuration_version(
    *,
    config_version_id: str = ConfigVersionId,
    _: Annotated[AuthorizerClaims, Depends(scopes(CONFIGS_READ))],
) -> Response:
    """One config version, reconciled against its object, which the upload poll reads."""
    try:
        item = find_config_version(config_version_id)
    except ConfigVersionNotFoundError as error:
        msg = "configuration version"
        raise not_found(msg) from error
    return document(configuration_version_resource(item))


async def _lock_reason(request: Request) -> str:
    """The `reason` go-tfe sends with a lock, read leniently since it is only shown."""
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        return ""
    if not isinstance(body, Mapping):
        return ""
    data = body.get("data")
    attributes = data.get("attributes") if isinstance(data, Mapping) else None
    reason = (attributes or {}).get("reason") if isinstance(attributes, Mapping) else body.get("reason")
    return str(reason or "")[:500]


def _workspace_or_404(workspace_id: str) -> dict[str, Any]:
    """The workspace row, or the JSON:API 404."""
    try:
        return read_workspace(workspace_id)
    except WorkspaceNotFoundError as error:
        msg = "workspace"
        raise not_found(msg) from error


@router.post("/workspaces/{workspace_id}/actions/lock")
async def lock_workspace(
    request: Request,
    *,
    workspace_id: str = WorkspaceId,
    current: Annotated[AuthorizerClaims, Depends(scopes(STATE_WRITE))],
) -> Response:
    """Lock the workspace for a local state operation, through the runs' own lockfile.

    Any 409 here is go-tfe's `ErrWorkspaceLocked`, which the CLI reports with the lock ID
    `force-unlock` takes.
    """
    item = _workspace_or_404(workspace_id)
    reason = await _lock_reason(request)
    try:
        locks.lock(workspace_id, str(current.get("sub") or ""), reason)
    except locks.LockedByRunError as error:
        msg = f"Unable to lock workspace. The workspace is locked by Run {error}."
        raise conflict(msg) from error
    except locks.WorkspaceLockedError as error:
        msg = "Unable to lock workspace. The workspace is already locked."
        raise conflict(msg) from error
    return document(workspace_resource(item, claims_scopes(current), locked=True))


@router.post("/workspaces/{workspace_id}/actions/unlock")
def unlock_workspace(
    *,
    workspace_id: str = WorkspaceId,
    current: Annotated[AuthorizerClaims, Depends(scopes(STATE_WRITE))],
) -> Response:
    """Unlock a workspace this caller locked. go-tfe maps the 409's wording to its errors."""
    item = _workspace_or_404(workspace_id)
    try:
        locks.unlock(workspace_id, str(current.get("sub") or ""))
    except locks.WorkspaceNotLockedError as error:
        msg = "Unable to unlock workspace. The workspace is not locked."
        raise conflict(msg) from error
    except locks.LockedByRunError as error:
        msg = "Unable to unlock workspace. The workspace is locked by Run."
        raise conflict(msg) from error
    except locks.LockedByOtherError as error:
        msg = f"Unable to unlock workspace. The workspace is locked by User {error.holder}."
        raise conflict(msg) from error
    except locks.LockChangedError as error:
        msg = "Unable to unlock workspace. The workspace is locked by Run."
        raise conflict(msg) from error
    return document(workspace_resource(item, claims_scopes(current), locked=False))


@router.post("/workspaces/{workspace_id}/actions/force-unlock")
def force_unlock_workspace(
    *,
    workspace_id: str = WorkspaceId,
    current: Annotated[AuthorizerClaims, Depends(scopes(STATE_WRITE))],
) -> Response:
    """Remove any lock, a crashed run's included, unless a run is still going.

    `terraform force-unlock` with the `WebbPulse/<name>` lock ID reaches here, which is
    the way past a stale lockfile without break-glass.
    """
    item = _workspace_or_404(workspace_id)
    try:
        locks.force_unlock(workspace_id)
    except locks.WorkspaceNotLockedError as error:
        msg = "Unable to force-unlock workspace. The workspace is not locked."
        raise conflict(msg) from error
    except locks.LockedByRunError as error:
        msg = f"Unable to force-unlock workspace. Run {error} is still going."
        raise conflict(msg) from error
    except locks.LockChangedError as error:
        msg = "Unable to force-unlock workspace. The lock changed, so it was left in place."
        raise conflict(msg) from error
    return document(workspace_resource(item, claims_scopes(current), locked=False))
