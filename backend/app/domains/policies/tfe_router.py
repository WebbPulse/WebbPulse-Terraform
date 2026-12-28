"""The policies domain's share of `tfe.v2`: policy sets, their versions and their attachments.

The routes go-tfe's `PolicySets` and `PolicySetVersions` call, answering in HCP's
JSON:API shapes. A set attaches to the organization through its `global` attribute,
and to projects and workspaces through its relationship routes.

Policy sets decide whether a run may apply, so every route needs `admin`: reads
take the scope alone and writes take it with a recent login. A run's API token
never holds `admin`, so no run can loosen the policies it is checked against.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Annotated, Any, Final, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from webbpulse.identity.claims import AuthorizerClaims

from app.common import audit
from app.common.core.auth import ADMIN, run_api_workspace_binding, scopes, sudo
from app.common.db import repositories
from app.common.policies.sets import (
    POLICY_SET_ID_PATTERN,
    POLICY_SET_VERSION_ID_PATTERN,
    AttachmentScope,
    PolicySetNotFoundError,
    PolicySetVersionNotFoundError,
    find_version_row,
    get_set_row,
    list_set_rows,
    settle_version,
    version_key,
)
from app.common.tfe.jsonapi import (
    JsonApiRoute,
    document,
    not_found,
    paginate,
    request_attributes,
    unprocessable,
)
from app.common.tfe.resources import require_organization

from . import service
from .resources import policy_set_resource, policy_set_version_resource

router = APIRouter(
    prefix="/api/v2",
    include_in_schema=False,
    route_class=JsonApiRoute,
    dependencies=[Depends(run_api_workspace_binding)],
)

PolicySetId = Path(min_length=4, max_length=64, pattern=POLICY_SET_ID_PATTERN)
PolicySetVersionId = Path(min_length=4, max_length=64, pattern=POLICY_SET_VERSION_ID_PATTERN)

POLICY_SET_NAME_TAKEN_CODE: Final = "POLICY_SET_NAME_TAKEN"

RELATIONSHIP_TYPES: Final[Mapping[AttachmentScope, str]] = {"workspace": "workspaces", "project": "projects"}

INCLUDABLE_VERSIONS: Final[Mapping[str, str]] = {
    "newest_version": "newest_version_id",
    "current_version": "current_version_id",
}
"""The `include` values go-tfe sends that name a set's versions, and the row field each reads."""

AdminReader = Annotated[AuthorizerClaims, Depends(scopes(ADMIN))]
AdminWriter = Annotated[AuthorizerClaims, Depends(sudo(ADMIN))]


def _set_not_found() -> HTTPException:
    """The 404 an absent policy set raises."""
    msg = "policy set"
    return not_found(msg)


def _invalid(error: service.PolicySetInvalidError) -> HTTPException:
    """The 422 a malformed body raises, with its stable code."""
    return unprocessable(str(error), error_code=error.code)


def _name_taken(name: str) -> HTTPException:
    """The 409 a duplicate set name raises."""
    return HTTPException(
        status_code=409,
        detail={"message": f"A policy set named '{name}' already exists.", "error_code": POLICY_SET_NAME_TAKEN_CODE},
    )


def _target_not_found(entry: str) -> HTTPException:
    """The 422 an attach to a missing workspace or project raises."""
    return unprocessable(f"`{entry}` does not exist.", error_code=service.TARGET_NOT_FOUND_CODE)


def _linked_ids(value: object, resource_type: str) -> list[str]:
    """The ids of a to-many relationship's `data` list that are of `resource_type`.

    Raises:
        HTTPException: A 422 when the value is not a list of resource identifiers.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        msg = f"`{resource_type}` must be a list of resource identifiers."
        raise unprocessable(msg)
    ids: list[str] = []
    for entry in cast("list[object]", value):
        if not isinstance(entry, Mapping):
            msg = f"`{resource_type}` must be a list of resource identifiers."
            raise unprocessable(msg)
        fields = cast("Mapping[str, object]", entry)
        if fields.get("type") != resource_type or not isinstance(fields.get("id"), str):
            msg = f"Every entry must be a `{resource_type}` identifier."
            raise unprocessable(msg)
        ids.append(str(fields["id"]))
    return ids


def _relationship_ids(relationships: Mapping[str, Any], name: str) -> list[str]:
    """The ids a create body's to-many relationship names."""
    entry = relationships.get(name)
    data = entry.get("data") if isinstance(entry, Mapping) else None
    return _linked_ids(data, name)


async def _body_ids(request: Request, resource_type: str) -> list[str]:
    """The ids a relationship route's body lists, as go-tfe sends `{"data": [...]}`.

    Raises:
        HTTPException: A 422 when the body is not such a document.
    """
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError as error:
        msg = "The request body is not valid JSON."
        raise unprocessable(msg) from error
    data = body.get("data") if isinstance(body, Mapping) else None
    return _linked_ids(data if data is not None else [], resource_type)


def _included_versions(row: Mapping[str, object], include: str) -> list[dict[str, Any]]:
    """The version resources an `include` parameter asks for, settled, without duplicates."""
    wanted = [part.strip() for part in include.split(",") if part.strip() in INCLUDABLE_VERSIONS]
    version_ids = {str(row.get(INCLUDABLE_VERSIONS[part], "") or "") for part in wanted} - {""}
    included: list[dict[str, Any]] = []
    for version_id in sorted(version_ids):
        item = repositories.policy_sets().get(version_key(str(row["pk"]), version_id))
        if item is not None:
            included.append(policy_set_version_resource(settle_version(item)))
    return included


def _set_document(row: Mapping[str, object], request: Request, *, status_code: int = 200) -> Response:
    """One set's document, with any versions `include` asks for."""
    included = _included_versions(row, request.query_params.get("include", ""))
    return document(policy_set_resource(row), included=included, status_code=status_code)


@router.get("/organizations/{organization}/policy-sets")
def list_policy_sets(request: Request, organization: str, _current: AdminReader) -> Response:
    """Every policy set, filtered by `search[name]` and `filter[kind]` as go-tfe sends them."""
    require_organization(organization)
    search = request.query_params.get("search[name]", "").casefold()
    kind = request.query_params.get("filter[kind]", "") or request.query_params.get("kind", "")
    rows = [
        row
        for row in list_set_rows()
        if search in str(row.get("name", "")).casefold() and (not kind or str(row.get("kind", "")) == kind)
    ]
    page, meta = paginate(rows, request)
    return document([policy_set_resource(row) for row in page], meta=meta)


@router.post("/organizations/{organization}/policy-sets", status_code=201)
async def create_policy_set(request: Request, organization: str, current: AdminWriter) -> Response:
    """Create a policy set, attached at once to any workspaces and projects the body names."""
    require_organization(organization)
    attributes, relationships = await request_attributes(request)
    try:
        fields = service.parse_fields(attributes)
        row = service.create_policy_set(
            fields,
            workspace_ids=_relationship_ids(relationships, "workspaces"),
            project_ids=_relationship_ids(relationships, "projects"),
        )
    except service.PolicySetInvalidError as error:
        raise _invalid(error) from error
    except service.AttachmentTargetNotFoundError as error:
        raise _target_not_found(str(error)) from error
    except service.PolicySetNameTakenError as error:
        raise _name_taken(str(error)) from error
    policy_set_id = str(row["pk"])
    audit.record(
        audit.POLICY_SET_CREATED,
        request=request,
        claims=current,
        target=audit.policy_set_target(policy_set_id, str(row.get("name", ""))),
        payload=fields.values(),
    )
    return _set_document(row, request, status_code=201)


@router.get("/policy-sets/{policy_set_id}")
def read_policy_set(request: Request, _current: AdminReader, policy_set_id: str = PolicySetId) -> Response:
    """One policy set, with `include=newest_version,current_version` honoured."""
    try:
        row = get_set_row(policy_set_id)
    except PolicySetNotFoundError as error:
        raise _set_not_found() from error
    return _set_document(row, request)


@router.patch("/policy-sets/{policy_set_id}")
async def update_policy_set(request: Request, current: AdminWriter, policy_set_id: str = PolicySetId) -> Response:
    """Change a policy set's name, description, scope, enforcement or source."""
    attributes, _relationships = await request_attributes(request)
    try:
        fields = service.parse_fields(attributes)
        row = service.update_policy_set(policy_set_id, fields)
    except service.PolicySetInvalidError as error:
        raise _invalid(error) from error
    except PolicySetNotFoundError as error:
        raise _set_not_found() from error
    except service.PolicySetNameTakenError as error:
        raise _name_taken(str(error)) from error
    payload = fields.values()
    if fields.clear_vcs_repo:
        payload["vcs_repo"] = None
    audit.record(
        audit.POLICY_SET_UPDATED,
        request=request,
        claims=current,
        target=audit.policy_set_target(policy_set_id, str(row.get("name", ""))),
        payload=payload,
    )
    return _set_document(row, request)


@router.delete("/policy-sets/{policy_set_id}", status_code=204)
def delete_policy_set(request: Request, current: AdminWriter, policy_set_id: str = PolicySetId) -> Response:
    """Delete a policy set, its versions and its uploaded bundles."""
    try:
        row = service.delete_policy_set(policy_set_id)
    except PolicySetNotFoundError as error:
        raise _set_not_found() from error
    audit.record(
        audit.POLICY_SET_DELETED,
        request=request,
        claims=current,
        target=audit.policy_set_target(policy_set_id, str(row.get("name", ""))),
    )
    return Response(status_code=204)


async def _change(
    request: Request, current: AuthorizerClaims, policy_set_id: str, scope: AttachmentScope, *, attach: bool
) -> Response:
    """Attach or detach the workspaces or projects the body lists, and audit it."""
    ids = await _body_ids(request, RELATIONSHIP_TYPES[scope])
    try:
        changed = service.change_attachments(policy_set_id, scope, ids, attach=attach)
    except service.PolicySetInvalidError as error:
        raise _invalid(error) from error
    except PolicySetNotFoundError as error:
        raise _set_not_found() from error
    except service.AttachmentTargetNotFoundError as error:
        raise _target_not_found(str(error)) from error
    audit.record(
        audit.POLICY_SET_ATTACHED if attach else audit.POLICY_SET_DETACHED,
        request=request,
        claims=current,
        target=audit.policy_set_target(policy_set_id),
        payload={"scope": scope, "ids": changed},
    )
    return Response(status_code=204)


@router.post("/policy-sets/{policy_set_id}/relationships/workspaces", status_code=204)
async def attach_workspaces(request: Request, current: AdminWriter, policy_set_id: str = PolicySetId) -> Response:
    """Attach the set to the workspaces the body lists."""
    return await _change(request, current, policy_set_id, "workspace", attach=True)


@router.delete("/policy-sets/{policy_set_id}/relationships/workspaces", status_code=204)
async def detach_workspaces(request: Request, current: AdminWriter, policy_set_id: str = PolicySetId) -> Response:
    """Detach the set from the workspaces the body lists."""
    return await _change(request, current, policy_set_id, "workspace", attach=False)


@router.post("/policy-sets/{policy_set_id}/relationships/projects", status_code=204)
async def attach_projects(request: Request, current: AdminWriter, policy_set_id: str = PolicySetId) -> Response:
    """Attach the set to the projects the body lists."""
    return await _change(request, current, policy_set_id, "project", attach=True)


@router.delete("/policy-sets/{policy_set_id}/relationships/projects", status_code=204)
async def detach_projects(request: Request, current: AdminWriter, policy_set_id: str = PolicySetId) -> Response:
    """Detach the set from the projects the body lists."""
    return await _change(request, current, policy_set_id, "project", attach=False)


@router.post("/policy-sets/{policy_set_id}/versions", status_code=201)
def create_policy_set_version(request: Request, current: AdminWriter, policy_set_id: str = PolicySetId) -> Response:
    """Open a version and answer its `links.upload`, the URL go-tfe PUTs the bundle to."""
    try:
        item, upload_url = service.create_policy_set_version(policy_set_id)
    except PolicySetNotFoundError as error:
        raise _set_not_found() from error
    except service.PolicySetInvalidError as error:
        raise _invalid(error) from error
    audit.record(
        audit.POLICY_SET_VERSION_CREATED,
        request=request,
        claims=current,
        target=audit.policy_set_target(policy_set_id),
        payload={"policy_set_version_id": item["policy_set_version_id"]},
    )
    return document(policy_set_version_resource(item, upload_url=upload_url), status_code=201)


@router.get("/policy-set-versions/{policy_set_version_id}")
def read_policy_set_version(_current: AdminReader, policy_set_version_id: str = PolicySetVersionId) -> Response:
    """One version, settled against the bucket so a landed bundle reads `ready`."""
    try:
        item = find_version_row(policy_set_version_id)
    except PolicySetVersionNotFoundError as error:
        msg = "policy set version"
        raise not_found(msg) from error
    return document(policy_set_version_resource(settle_version(item)))


__all__ = ["POLICY_SET_NAME_TAKEN_CODE", "router"]
