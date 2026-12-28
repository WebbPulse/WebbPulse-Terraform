"""The workspaces domain's routes: workspaces, variables and config versions.

Every route is guarded by `require_scopes`, so a person behind the JWT authorizer
and an agent holding a `wpk_` key reach them through the same check.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from webbpulse.identity.claims import AuthorizerClaims
from webbpulse.identity.scopes import FORBIDDEN_ERROR_CODE, missing_scopes
from webbpulse.integrations.github import GitHubError, GitHubRateLimited
from webbpulse.messages import forbidden

from app.common import audit, provenance
from app.common.composition.settings import get_settings
from app.common.core.auth import (
    ADMIN,
    CONFIGS_READ,
    CONFIGS_WRITE,
    STATE_DOWNLOAD,
    VARIABLES_READ,
    VARIABLES_WRITE,
    WORKSPACES_READ,
    WORKSPACES_WRITE,
    bound_workspace_id,
    ensure_recent_auth,
    holds_factory_grant,
    run_api_binding,
    run_api_workspace_binding,
    scopes,
    sudo,
)
from app.common.core.auth import claims as auth_claims
from app.common.core.variable_cipher import MasterKeyUnavailableError
from app.common.runs import session_policy
from app.common.workspaces import hcl, run_role_check
from app.common.workspaces import reads as workspace_reads
from app.common.workspaces.projects import PROJECT_ID_PATTERN

from . import quick_setup, service, state_versions
from .schemas.workspace import (
    ConfigVersionCreate,
    ConfigVersionDetail,
    ConfigVersionList,
    ConfigVersionUpload,
    RunRoleCheck,
    RunRoleQuickSetup,
    RunRoleQuickSetupCreate,
    StateVersionDetail,
    StateVersionDownload,
    StateVersionList,
    Variable,
    VariableList,
    VariableWrite,
    Workspace,
    WorkspaceCreate,
    WorkspaceList,
    WorkspaceUpdate,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

RUN_ROLE_MISSING_CODE = "RUN_ROLE_MISSING"
"""The stable code a caller matches on when a workspace has no run role yet."""

WORKSPACE_MANAGES_RESOURCES_CODE = "WORKSPACE_MANAGES_RESOURCES"
"""The stable code a safe delete refuses with while the current state tracks resources."""

WORKSPACE_HAS_ACTIVE_RUN_CODE = "WORKSPACE_HAS_ACTIVE_RUN"
"""The stable code any delete refuses with while a run on the workspace is unfinished."""

VCS_REPO_NOT_INSTALLED_CODE = "VCS_REPO_NOT_INSTALLED"
"""The stable code a connect refuses with when the GitHub App cannot see the repository."""

PROJECT_NOT_FOUND_CODE = "PROJECT_NOT_FOUND"
"""The stable code a create or move refuses with when the named project does not exist."""

REMOTE_STATE_CONSUMER_NOT_FOUND_CODE = "REMOTE_STATE_CONSUMER_NOT_FOUND"
"""The stable code an edit refuses with when it shares outputs with a workspace that does not exist."""

GITHUB_UNAVAILABLE_CODE = "GITHUB_UNAVAILABLE"
"""The stable code a connect fails with when GitHub could not answer."""

PLAN_ACCESS_FIELDS = ("plan_role_arn", "plan_assume_role_arns", "plan_secret_arns")
"""The fields that set what a plan, a pull request plan included, may reach, admin and step-up only."""

RUN_ROLE_FIELDS = ("run_role_arn", "pending_run_role_arn", "plan_role_arn", "plan_assume_role_arns")
"""The PATCH fields that change which AWS roles a workspace's runs assume, and so need a step-up."""

PLAN_SESSION_POLICY_TOO_LARGE_CODE = "PLAN_SESSION_POLICY_TOO_LARGE"
"""The stable code a create or edit refuses with when reader roles and secrets overflow the plan session policy."""

ORGANIZATION_ID_UNSET_CODE = "ORGANIZATION_ID_UNSET"
"""The stable code a create or edit refuses with when it names an organization wide reader role on a
deployment with no organization id to bound it."""

RUN_API_TOKEN_FIELD = "run_api_token_scopes"  # noqa: S105
"""The PATCH field that grants a workspace's runs control plane API scopes, admin and step-up but for read-only."""

FACTORY_RUN_API_TOKEN_SCOPES: Final = frozenset({WORKSPACES_READ})
"""The one grant the factory may set, or clear, on a workspace without admin and step-up."""

RUN_API_SCOPES_FACTORY_READ_ONLY_CODE = "RUN_API_SCOPES_FACTORY_READ_ONLY"
"""The stable code the factory is refused with when a grant change reaches past `workspaces:read`."""

RUN_API_SCOPES_CHANGED_CODE = "RUN_API_SCOPES_CHANGED"
"""The stable code a grant change conflicts with when the stored grant moved after it was authorized."""

GrantAuthority = Literal["admin", "factory"]
"""Which path authorized a change to a workspace's run API token grant."""

AUTO_APPLY_FIELD = "auto_apply"
"""The field that lets a plan apply without a confirmation, admin only."""

ALLOW_DESTROY_PLAN_FIELD = "allow_destroy_plan"
"""The field that lets destroy runs be created, on unless turned off, admin only."""

AUTO_APPLY_HOLD_DESTROYS_FIELD = "auto_apply_hold_destroys"
"""The field that keeps auto-apply from confirming a plan that destroys anything, admin only."""

router = APIRouter(dependencies=[Depends(run_api_workspace_binding)])

WorkspaceId = Path(min_length=4, max_length=64, pattern=r"^ws-[0-9A-HJKMNP-TV-Z]{26}$")
ConfigVersionId = Path(min_length=4, max_length=64, pattern=r"^cv-[0-9A-HJKMNP-TV-Z]{26}$")
StateVersionId = Path(min_length=1, max_length=1024, pattern=r"^[A-Za-z0-9._-]+$")
"""An S3 version id, which is opaque and not a ULID like the ids this API mints.

The pattern is a character allowlist rather than a shape: it keeps a path
separator or a percent escape out of a value that is interpolated into an S3
request, while accepting every id S3 actually issues, including the literal
`null` a version predating versioning carries.
"""
VariableKey = Path(min_length=1, max_length=256, pattern=r"^[A-Za-z_][A-Za-z0-9_.-]*$")


_log = logging.getLogger(__name__)

STATE_DOWNLOAD_EVENT = "workspaces.state_version.download"
"""The log event a state download is also logged under.

The durable record is the `state_version.downloaded` audit event. This line stays as
a second signal on the function's own log group, because a state download is the
event most worth reconstructing later and the audit write is best effort.
"""


def record_state_download(
    request: Request,
    claims: AuthorizerClaims,
    *,
    workspace_id: str,
    state_version_id: str,
) -> None:
    """Record an authorized download attempt before validation and signing.

    Written ahead of the signing rather than after it so that a failure between
    the two leaves a record that overstates access rather than one that misses it.
    The URL itself is never recorded: it is a bearer credential, and a record
    holding it would be a second copy of the thing being protected.
    """
    audit.record(
        audit.STATE_DOWNLOADED,
        request=request,
        claims=claims,
        target=audit.workspace_target(workspace_id),
        payload={"state_version_id": state_version_id},
    )
    _log.info(
        "Requested a state version download URL.",
        extra={
            "event": STATE_DOWNLOAD_EVENT,
            "workspace_id": workspace_id,
            "state_version_id": state_version_id,
            "subject": str(claims.get("sub", "") or "") or None,
            "source_ip": request.client.host if request.client else None,
        },
    )


def _not_found(message: str) -> HTTPException:
    """The 404 every absent row raises, in the shared error envelope's shape."""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=message)


def _project_not_found() -> HTTPException:
    """The 422 a create or move into a project that does not exist raises."""
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={"message": "No such project.", "error_code": PROJECT_NOT_FOUND_CODE},
    )


def _run_role_missing() -> HTTPException:
    """The 400 both run role check routes raise when no ARN is configured."""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "message": "This workspace has no run role ARN yet.",
            "error_code": RUN_ROLE_MISSING_CODE,
        },
    )


def _is_sensitive(workspace_id: str, key: str) -> bool:
    """Whether the stored variable is sensitive; an absent one is not."""
    try:
        return bool(service.get_variable(workspace_id, key).get("sensitive"))
    except service.VariableNotFoundError:
        return False


@contextmanager
def _connect_errors() -> Iterator[None]:
    """Translate a failed repository resolution into this API's errors.

    GitHub's own message is never forwarded, since the resolution runs on App credentials.
    """
    try:
        yield
    except service.RepositoryNotInstalledError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": f"The GitHub App is not installed on {error}. Install it on the repository first.",
                "error_code": VCS_REPO_NOT_INSTALLED_CODE,
            },
        ) from error
    except GitHubRateLimited as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "GitHub is rate limiting this App. Try again shortly.",
                "error_code": GITHUB_UNAVAILABLE_CODE,
            },
        ) from error
    except GitHubError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"message": "GitHub could not resolve the repository.", "error_code": GITHUB_UNAVAILABLE_CODE},
        ) from error


@router.get(
    "/workspaces",
    response_model=WorkspaceList,
    dependencies=[Depends(scopes(WORKSPACES_READ))],
)
def list_workspaces(
    request: Request,
    project_id: Annotated[
        str | None,
        Query(
            max_length=64,
            pattern=PROJECT_ID_PATTERN,
            description="Only the workspaces in this project. `prj-default` is the default project.",
        ),
    ] = None,
    search: Annotated[
        str | None, Query(max_length=90, description="Only the workspaces whose name contains this, ignoring case.")
    ] = None,
    sort: Annotated[
        service.WorkspaceSort | None,
        Query(
            description=(
                "`name` or `-name`, `-latest_run` (newest run first, never run last), `-updated_at` "
                "(latest change first), `-created_at`, or `status` (runs that need attention first). "
                "Without it the list is oldest first."
            )
        ),
    ] = None,
) -> dict[str, Any]:
    """Workspaces in this environment, each with its run role setup and newest run.

    The filters and the sort compose, so a project's workspaces can be searched and
    ordered in one request. A `project_id` naming a project that holds nothing, or none
    at all, is an empty list. A run's API token sees only its own workspace.
    """
    items = service.list_workspace_items(project_id=project_id, search=search or None, sort=sort)
    bound = bound_workspace_id(request)
    if bound is not None:
        items = [item for item in items if str(item.get("workspace_id", "")) == bound]
    return {"items": items}


@router.post(
    "/workspaces",
    response_model=Workspace,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(scopes(WORKSPACES_WRITE))],
)
def create_workspace(
    request: Request,
    payload: WorkspaceCreate,
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
) -> dict[str, Any]:
    """Create a workspace. The name has to be free.

    The run role is optional here on purpose: its trust policy names the workspace
    id as the external id, so the role cannot exist until the workspace does. The
    response's `run_role_setup` carries everything needed to build it, and
    `PATCH /workspaces/{id}` attaches it afterwards.

    A `vcs_repo` is resolved through the environment's GitHub App: the id, the
    installation and the canonical name are recorded, and `tracked_branch` defaults to
    the repository's default branch. A repository the App is not installed on is a 422
    carrying `VCS_REPO_NOT_INSTALLED`, as is a `project_id` naming no project, carrying
    `PROJECT_NOT_FOUND`.

    Creating a workspace with `auto_apply` on lets a push to the tracked branch, or a run
    whose creator holds `runs:apply`, apply with nobody confirming it. A run from a creator
    without that scope still waits. It takes `admin`, or a run token holding the factory
    grant, and the step-up, as turning it on later does. Naming a plan role, reader roles
    or plan secrets takes the same, as setting them later does, and naming a run role
    takes the step-up.
    """
    if payload.auto_apply or any(getattr(payload, field, None) for field in PLAN_ACCESS_FIELDS):
        _require_admin_or_factory(current)
    if payload.auto_apply or any(getattr(payload, field, None) for field in (*RUN_ROLE_FIELDS, *PLAN_ACCESS_FIELDS)):
        ensure_recent_auth(current)
    _ensure_plan_policy_fits(payload.plan_assume_role_arns, payload.plan_secret_arns)
    try:
        with _connect_errors():
            created = service.create_workspace(payload.model_dump())
    except service.WorkspaceNameTakenError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A workspace named '{error}' already exists.",
        ) from error
    except service.ProjectNotFoundError as error:
        raise _project_not_found() from error
    audit.record(
        audit.WORKSPACE_CREATED,
        request=request,
        claims=current,
        target=audit.workspace_target(str(created["workspace_id"]), str(created.get("name", ""))),
        payload=payload.model_dump(mode="json"),
    )
    return service.render_workspace(created)


@router.get(
    "/workspaces/{workspace_id}",
    response_model=Workspace,
    dependencies=[Depends(scopes(WORKSPACES_READ))],
)
def get_workspace(workspace_id: str = WorkspaceId) -> dict[str, Any]:
    """One workspace by id, with its run role setup."""
    try:
        return service.render_workspace(service.get_workspace(workspace_id))
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error


@router.patch(
    "/workspaces/{workspace_id}",
    response_model=Workspace,
    dependencies=[Depends(scopes(WORKSPACES_WRITE))],
)
def update_workspace(
    request: Request,
    payload: WorkspaceUpdate,
    *,
    workspace_id: str = WorkspaceId,
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
) -> dict[str, Any]:
    """Edit one workspace. The name and the id are not editable.

    The body is JSON Merge Patch: an omitted key leaves the stored value exactly
    as it was, and an explicit null on any field but `engine` and `engine_version`
    clears it. `model_dump(exclude_unset=True)` is what keeps the two apart, so a
    field is only touched when the request carried its key.

    Changing or clearing `run_role_arn` drops the recorded check outcome, so the
    role reads as unchecked until `run-role/check` says otherwise.

    Connecting another `vcs_repo` resolves it through the GitHub App the way the
    create does, and a null disconnects the repository.

    Changing a run role, the plan role or the reader roles is the workspace's AWS
    connection, so a person has to have signed in within the step-up window; resending
    the stored value is not a change.

    Changing `plan_role_arn`, `plan_assume_role_arns` or `plan_secret_arns` decides what
    every plan, a pull request plan included, may reach, so it takes `admin`, or a run
    token holding the factory grant, as well as the step-up. The reader roles and the
    plan secrets together must fit the plan's session policy, or the edit is a 422
    `PLAN_SESSION_POLICY_TOO_LARGE`. An organization wide reader role,
    `arn:aws:iam::*:role/<name>`, on a deployment with no `ORGANIZATION_ID` is a 422
    `ORGANIZATION_ID_UNSET`.

    Changing `run_api_token_scopes` hands every later run of this workspace a key on
    this API, so it takes `admin` as well as the step-up. The one exception is a run
    token holding the factory grant and `workspaces:write`, which may move a grant
    between values within `["workspaces:read"]`, the empty grant included; any other
    change from it is a 403 `RUN_API_SCOPES_FACTORY_READ_ONLY`. The grant is written only
    if it still holds the value the change was authorized against, or the edit is a 409
    `RUN_API_SCOPES_CHANGED`; a resent grant is held to the same condition.

    Changing `auto_apply` decides whether a push to the tracked branch, or a run whose
    creator holds `runs:apply`, applies with nobody confirming it, so it takes
    `admin`, or a run token holding the factory grant, and is recorded as the
    `workspace.auto_apply_changed` audit event. Turning it on also
    takes the step-up, since it hands every later run's confirmation to the system.
    Changing `auto_apply_hold_destroys` takes the same authority and is recorded under
    the same event. Turning it off takes the step-up, since that lets auto-apply destroy.

    Changing `allow_destroy_plan` takes the same authority and is recorded as the
    `workspace.destroy_plans_changed` audit event. Turning it on takes the step-up, since
    that lets a run destroy the whole workspace. Turning it off refuses later destroy runs
    and leaves the ones already created alone.

    `global_remote_state` and `remote_state_consumer_ids` decide which other workspaces'
    runs may read this workspace's non-sensitive outputs. Every named consumer has to
    exist, or the edit is a 422 `REMOTE_STATE_CONSUMER_NOT_FOUND`.
    """
    changes = payload.model_dump(exclude_unset=True)
    expected_grant: list[str] | None = None
    grant_authority: GrantAuthority | None = None
    try:
        existing = service.get_workspace(workspace_id, consistent=RUN_API_TOKEN_FIELD in changes)
        if RUN_API_TOKEN_FIELD in changes:
            expected_grant = _granted(existing)
        if _changes(changes, existing, RUN_API_TOKEN_FIELD):
            grant_authority = _authorize_run_api_grant(request, current, workspace_id, existing, changes)
        _authorize_access_changes(current, changes, existing)
        with _connect_errors():
            updated = service.update_workspace(workspace_id, changes, expected_run_api_token_scopes=expected_grant)
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except service.RunApiTokenScopesChangedError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "The workspace's run API token grant changed while this edit was being made. Read it again.",
                "error_code": RUN_API_SCOPES_CHANGED_CODE,
            },
        ) from error
    except service.ProjectNotFoundError as error:
        raise _project_not_found() from error
    except service.RemoteStateConsumerNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": f"No such workspace to share outputs with: {error}.",
                "error_code": REMOTE_STATE_CONSUMER_NOT_FOUND_CODE,
            },
        ) from error
    audit.record_workspace_changes(
        request=request,
        claims=current,
        workspace_id=workspace_id,
        name=str(updated.get("name", "")),
        before={ALLOW_DESTROY_PLAN_FIELD: True, **existing},
        after=updated,
        fields=changes,
        payloads=(
            {audit.RUN_API_SCOPES_CHANGED: _grant_audit_payload(request, current, grant_authority)}
            if grant_authority is not None
            else None
        ),
    )
    return service.render_workspace(updated)


def _authorize_access_changes(current: AuthorizerClaims, changes: dict[str, Any], existing: dict[str, Any]) -> None:
    """Authorize each change to a workspace's plan access, run roles and auto-apply on its own path.

    Args:
        current: The caller's verified claims.
        changes: The edit.
        existing: The workspace as stored.

    Raises:
        HTTPException: 403 for a caller the changed field's path refuses, 401 for a stale
            login, 422 for plan access overflowing the plan's session policy.
    """
    if any(_changes(changes, existing, field) for field in PLAN_ACCESS_FIELDS):
        _require_admin_or_factory(current)
        ensure_recent_auth(current)
        _ensure_plan_policy_fits(
            _after(changes, existing, "plan_assume_role_arns"), _after(changes, existing, "plan_secret_arns")
        )
    if any(_changes(changes, existing, field) for field in RUN_ROLE_FIELDS):
        ensure_recent_auth(current)
    if AUTO_APPLY_FIELD in changes and bool(changes[AUTO_APPLY_FIELD]) != bool(existing.get(AUTO_APPLY_FIELD)):
        _require_admin_or_factory(current)
        if changes[AUTO_APPLY_FIELD]:
            ensure_recent_auth(current)
    if AUTO_APPLY_HOLD_DESTROYS_FIELD in changes and bool(changes[AUTO_APPLY_HOLD_DESTROYS_FIELD]) != bool(
        existing.get(AUTO_APPLY_HOLD_DESTROYS_FIELD)
    ):
        _require_admin_or_factory(current)
        if not changes[AUTO_APPLY_HOLD_DESTROYS_FIELD]:
            ensure_recent_auth(current)
    if ALLOW_DESTROY_PLAN_FIELD in changes and bool(
        changes[ALLOW_DESTROY_PLAN_FIELD]
    ) != workspace_reads.allows_destroy_plan(existing):
        _require_admin_or_factory(current)
        if changes[ALLOW_DESTROY_PLAN_FIELD]:
            ensure_recent_auth(current)


def _granted(workspace: dict[str, Any]) -> list[str]:
    """The run API token grant a workspace row holds, as stored."""
    return [str(scope) for scope in workspace.get(RUN_API_TOKEN_FIELD) or []]


def _authorize_run_api_grant(
    request: Request,
    current: AuthorizerClaims,
    workspace_id: str,
    existing: dict[str, Any],
    changes: dict[str, Any],
) -> GrantAuthority:
    """Authorize a change to a workspace's run API token grant, naming the path that allowed it.

    A run token holding the factory grant may move a grant only between values within
    `workspaces:read`, the empty grant included, and only while its live claims also hold
    `workspaces:write`, which a plan's token never carries. Any other change from the
    factory is a 403 `RUN_API_SCOPES_FACTORY_READ_ONLY`, recorded as a refused attempt,
    and any other caller needs `admin` and the step-up.

    Args:
        request: The request, to name the calling run's workspace in the audit trail.
        current: The caller's verified claims.
        workspace_id: The workspace being edited.
        existing: The workspace as stored, read consistently.
        changes: The edit, its grant already validated and normalized by the schema.

    Returns:
        `factory` when the read-only path allowed it, otherwise `admin`.

    Raises:
        HTTPException: 403 for a caller neither path allows, 401 for a stale login.
    """
    if not holds_factory_grant(current):
        _require_admin(current)
        ensure_recent_auth(current)
        return "admin"
    before = frozenset(_granted(existing))
    after = frozenset(str(scope) for scope in changes[RUN_API_TOKEN_FIELD] or [])
    read_only = before <= FACTORY_RUN_API_TOKEN_SCOPES and after <= FACTORY_RUN_API_TOKEN_SCOPES
    if read_only and not missing_scopes(current, (WORKSPACES_WRITE,)):
        return "factory"
    audit.record(
        audit.RUN_API_SCOPES_REFUSED,
        request=request,
        claims=current,
        target=audit.workspace_target(workspace_id, str(existing.get("name", ""))),
        payload=_grant_audit_payload(request, current, "factory"),
        before={RUN_API_TOKEN_FIELD: sorted(before)},
        after={RUN_API_TOKEN_FIELD: sorted(after)},
    )
    _log.warning(
        "Refused a factory change to a run API token grant beyond workspaces:read.",
        extra={"event": "workspaces.run_api_scopes.factory_refused", "workspace_id": workspace_id},
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "message": (
                'The factory may set run_api_token_scopes only to ["workspaces:read"] or [], and only on a '
                "workspace whose grant is already within that. Any other grant takes admin and step-up."
            ),
            "error_code": RUN_API_SCOPES_FACTORY_READ_ONLY_CODE,
        },
    )


def _grant_audit_payload(request: Request, current: AuthorizerClaims, authority: GrantAuthority) -> dict[str, str]:
    """What a grant change's audit event adds to its actor: the path that allowed it and the calling run.

    Args:
        request: The request, whose run API token names the calling run's workspace.
        current: The caller's verified claims, whose subject is the run for a run token.
        authority: The path that authorized the change.

    Returns:
        `authorized_as`, plus `run_id` and `source_workspace_id` for the factory path.
    """
    payload = {"authorized_as": str(authority)}
    if authority == "factory":
        binding = run_api_binding(request)
        payload["run_id"] = str(current.get("sub", "") or "")
        payload["source_workspace_id"] = binding.workspace_id if binding is not None else ""
    return payload


def _require_admin(current: AuthorizerClaims) -> None:
    """Refuse a caller without `admin` with the shared 403 envelope."""
    if missing_scopes(current, (ADMIN,)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"message": forbidden(), "error_code": FORBIDDEN_ERROR_CODE},
        )


def _require_admin_or_factory(current: AuthorizerClaims) -> None:
    """Refuse a caller holding neither `admin` nor the factory grant on its run's API token.

    The factory already sets any workspace's run role, which reaches further than a
    plan role or auto-apply, so it may set what plans reach and turn auto-apply on too.
    """
    if not holds_factory_grant(current):
        _require_admin(current)


def _after(changes: dict[str, Any], existing: dict[str, Any], field: str) -> list[str]:
    """A list field's value once the edit lands, a null clearing it."""
    value = changes[field] if field in changes else existing.get(field)
    return [str(item) for item in value or []]


def _ensure_plan_policy_fits(plan_assume_role_arns: list[str], plan_secret_arns: list[str]) -> None:
    """Refuse reader roles and plan secrets that would overflow a plan's session policy.

    An organization wide reader role is refused first when no organization id is configured,
    since its statement could not be bounded to the organization.

    Args:
        plan_assume_role_arns: The reader roles the workspace will hold.
        plan_secret_arns: The plan secrets the workspace will hold.

    Raises:
        HTTPException: A 422 `ORGANIZATION_ID_UNSET` or `PLAN_SESSION_POLICY_TOO_LARGE`.
    """
    try:
        fits = session_policy.plan_policy_fits(
            plan_assume_role_arns, plan_secret_arns, organization_id=get_settings().ORGANIZATION_ID
        )
    except session_policy.OrganizationIdRequiredError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": (
                    "An organization wide reader role (arn:aws:iam::*:role/<name>) needs the control plane's "
                    "ORGANIZATION_ID, which this deployment does not set. Name the role per account instead."
                ),
                "error_code": ORGANIZATION_ID_UNSET_CODE,
            },
        ) from error
    if not fits:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": (
                    "The reader roles and plan secrets together are too long for a plan's session policy. "
                    "Name fewer, or use a wildcard pattern for several secrets."
                ),
                "error_code": PLAN_SESSION_POLICY_TOO_LARGE_CODE,
            },
        )


def _changes(changes: dict[str, Any], existing: dict[str, Any], field: str) -> bool:
    """Whether the edit carries `field` with a value other than the stored one, a null on an unset field being none."""
    return field in changes and (changes[field] or None) != (existing.get(field) or None)


@router.get(
    "/workspaces/{workspace_id}/run-role/check",
    response_model=RunRoleCheck,
    dependencies=[Depends(scopes(WORKSPACES_READ))],
)
def read_run_role_check(workspace_id: str = WorkspaceId) -> dict[str, Any]:
    """Report whether the runner has assumed the workspace's run role, writing nothing.

    The answer comes from the runner's own record: the newest run created with the
    current role ARN that got past, or failed on, the runner's AssumeRole. The API
    never calls STS, so it holds no path into the account the role lives in. A role
    no run has tried yet reads `unverified`, and a plan only run is the check.

    A caller that only wants to look, such as a Terraform provider reading on every
    plan and refresh, uses this one so no plan mutates a workspace row. Because
    nothing is written, the read scope is enough.

    Always 200 when a role is configured. A workspace with no role at all is a 400
    carrying `RUN_ROLE_MISSING`.
    """
    try:
        return run_role_check.probe_run_role(workspace_id)
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except service.RunRoleMissingError as error:
        raise _run_role_missing() from error


@router.post(
    "/workspaces/{workspace_id}/run-role/check",
    response_model=RunRoleCheck,
    dependencies=[Depends(scopes(WORKSPACES_WRITE))],
)
def check_run_role(workspace_id: str = WorkspaceId) -> dict[str, Any]:
    """Read the runner's record for the run role, as the GET does, and stamp it on the workspace.

    The stamp is what the workspace list shows between visits: the account and the
    time of the run that proved the role on `connected`, both cleared otherwise, so
    a stale success cannot outlive a role whose trust broke. Use the GET when only
    the answer is wanted.

    Always 200 when a role is configured. A workspace with no role at all is a 400
    carrying `RUN_ROLE_MISSING`.
    """
    try:
        return run_role_check.check_run_role(workspace_id)
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except service.RunRoleMissingError as error:
        raise _run_role_missing() from error


@router.post(
    "/workspaces/{workspace_id}/run-role/quick-setup",
    response_model=RunRoleQuickSetup,
    dependencies=[Depends(sudo(WORKSPACES_WRITE))],
)
def start_run_role_quick_setup(payload: RunRoleQuickSetupCreate, workspace_id: str = WorkspaceId) -> dict[str, Any]:
    """Return an AWS CloudFormation quick create link for the workspace's run role.

    Where `reports_back` is true the link carries a one-time connect token, valid
    until `connect_expires_at`, and the stack reports its account and role back when
    it is created: the role is saved or staged and a verification run starts, with
    nothing to type or copy. Each call replaces the previous token. An `account_id`
    is then optional; given, the derived ARN is saved or staged at once as well.

    The template trusts only the runner task roles with this workspace id as the
    external id. The link embeds a template URL that expires after `expires_in`
    seconds, so ask for a fresh link rather than storing one.

    A deployment with no runner task roles or no artifacts bucket answers 503, as
    does one with no connect topic when no account id is given.
    """
    try:
        return quick_setup.start_quick_setup(
            workspace_id, payload.account_id, payload.permissions, plan_role=payload.plan_role
        )
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except quick_setup.QuickSetupUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AWS quick setup is not available in this environment.",
        ) from error


@router.delete(
    "/workspaces/{workspace_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(sudo(WORKSPACES_WRITE))],
)
def delete_workspace(
    request: Request,
    *,
    workspace_id: str = WorkspaceId,
    force: Annotated[
        bool, Query(description="Skip the managed resources check and delete even though state still tracks resources.")
    ] = False,
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
) -> None:
    """Delete one workspace with its finished runs, current state and variables.

    A safe delete is a 409 carrying `WORKSPACE_MANAGES_RESOURCES` while the current
    state tracks any resource instance: queue a destroy plan and apply it first, or
    pass `force=true` to delete anyway and leave those resources unmanaged. Either
    mode is a 409 carrying `WORKSPACE_HAS_ACTIVE_RUN` while a run on the workspace
    has not finished. Nothing is removed on a refusal.
    """
    try:
        name = str(service.get_workspace(workspace_id).get("name", ""))
        service.delete_workspace(workspace_id, force=force)
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except service.RunStillActiveError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": (
                    f"Run {error.run_id} is still {error.status or 'active'}. "
                    "Wait for it to finish or cancel it, then delete the workspace."
                ),
                "error_code": WORKSPACE_HAS_ACTIVE_RUN_CODE,
            },
        ) from error
    except service.WorkspaceManagesResourcesError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": (
                    "This workspace still manages resources. Queue a destroy plan and apply it first, "
                    "or force delete to leave them unmanaged."
                ),
                "error_code": WORKSPACE_MANAGES_RESOURCES_CODE,
            },
        ) from error
    audit.record(
        audit.WORKSPACE_DELETED,
        request=request,
        claims=current,
        target=audit.workspace_target(workspace_id, name),
        payload={"force": force},
    )


@router.get(
    "/workspaces/{workspace_id}/variables",
    response_model=VariableList,
    dependencies=[Depends(scopes(VARIABLES_READ))],
)
def list_variables(workspace_id: str = WorkspaceId) -> dict[str, Any]:
    """Every variable on one workspace. A sensitive value is never returned."""
    try:
        items = service.list_variables(workspace_id)
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    return {"items": [service.render_variable(item) for item in items]}


@router.get(
    "/workspaces/{workspace_id}/variables/{key}",
    response_model=Variable,
    dependencies=[Depends(scopes(VARIABLES_READ))],
)
def get_variable(workspace_id: str = WorkspaceId, key: str = VariableKey) -> dict[str, Any]:
    """One variable by key. A sensitive value is never returned."""
    try:
        return service.render_variable(service.get_variable(workspace_id, key))
    except service.VariableNotFoundError as error:
        msg = "No such variable."
        raise _not_found(msg) from error


@router.put(
    "/workspaces/{workspace_id}/variables/{key}",
    response_model=Variable,
    dependencies=[Depends(scopes(VARIABLES_WRITE))],
)
def put_variable(
    request: Request,
    payload: VariableWrite,
    *,
    workspace_id: str = WorkspaceId,
    key: str = VariableKey,
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
) -> dict[str, Any]:
    """Set one variable. A sensitive value is sealed before it is stored.

    A broken HCL expression and an `env` variable marked HCL are both refused
    here, so neither is stored to fail on every later run.

    Writing a sensitive value, or overwriting a variable that is sensitive now, needs a
    login within the step-up window.
    """
    if payload.sensitive or _is_sensitive(workspace_id, key):
        ensure_recent_auth(current)
    try:
        stored = service.put_variable(workspace_id, key, payload.model_dump())
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except service.HclNotAllowedError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "An env variable cannot be HCL: an environment variable is a string to "
                "the process, so there is nothing to parse the expression. Set hcl to "
                "false, or set category to terraform."
            ),
        ) from error
    except hcl.InvalidHclError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"The value is not a usable HCL expression. {error}",
        ) from error
    except MasterKeyUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Sensitive variables cannot be stored: no encryption key is configured.",
        ) from error
    audit.record(
        audit.VARIABLE_WRITTEN,
        request=request,
        claims=current,
        target=audit.workspace_target(workspace_id),
        payload={"key": key, "category": payload.category},
    )
    return service.render_variable(stored)


@router.delete(
    "/workspaces/{workspace_id}/variables/{key}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(scopes(VARIABLES_WRITE))],
)
def delete_variable(
    request: Request,
    *,
    workspace_id: str = WorkspaceId,
    key: str = VariableKey,
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
) -> None:
    """Delete one variable. A sensitive one needs a login within the step-up window."""
    try:
        existing = service.get_variable(workspace_id, key)
    except service.VariableNotFoundError as error:
        msg = "No such variable."
        raise _not_found(msg) from error
    if existing.get("sensitive"):
        ensure_recent_auth(current)
    try:
        service.delete_variable(workspace_id, key)
    except service.VariableNotFoundError as error:
        msg = "No such variable."
        raise _not_found(msg) from error
    audit.record(
        audit.VARIABLE_DELETED,
        request=request,
        claims=current,
        target=audit.workspace_target(workspace_id),
        payload={"key": key, "category": existing.get("category", "")},
    )


@router.post(
    "/workspaces/{workspace_id}/config-versions",
    response_model=ConfigVersionUpload,
    status_code=status.HTTP_201_CREATED,
)
def create_config_version(
    payload: ConfigVersionCreate,
    request: Request,
    current: Annotated[AuthorizerClaims, Depends(scopes(CONFIGS_WRITE))],
    workspace_id: str = WorkspaceId,
) -> dict[str, Any]:
    """Create a config version and return the presigned PUT for its tarball.

    A workspace bound to a repository applies only what its tracked branch holds, so
    it takes only a `speculative` upload here, which only a plan may use.
    """
    try:
        item, upload = service.create_config_version(
            workspace_id,
            payload.size_bytes,
            speculative=payload.speculative,
            created_by=provenance.from_request(request, current),
        )
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except service.ConfigVersionVcsWorkspaceError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": str(error), "error_code": service.CONFIG_VERSION_VCS_WORKSPACE_CODE},
        ) from error
    return {
        "config_version": item,
        "upload_url": upload.url,
        "headers": upload.headers,
        "expires_in": upload.expires_in,
    }


@router.get(
    "/workspaces/{workspace_id}/config-versions",
    response_model=ConfigVersionList,
    dependencies=[Depends(scopes(CONFIGS_READ))],
)
def list_config_versions(workspace_id: str = WorkspaceId) -> dict[str, Any]:
    """One workspace's config versions, oldest first."""
    try:
        return {"items": service.list_config_versions(workspace_id)}
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error


@router.get(
    "/workspaces/{workspace_id}/config-versions/{config_version_id}",
    response_model=ConfigVersionDetail,
    dependencies=[Depends(scopes(CONFIGS_READ))],
)
def get_config_version(
    workspace_id: str = WorkspaceId,
    config_version_id: str = ConfigVersionId,
) -> dict[str, Any]:
    """One config version by id, with the README its workspace's overview shows."""
    try:
        return service.get_config_version_detail(workspace_id, config_version_id)
    except service.ConfigVersionNotFoundError as error:
        msg = "No such config version."
        raise _not_found(msg) from error


@router.get(
    "/workspaces/{workspace_id}/state-versions",
    response_model=StateVersionList,
    dependencies=[Depends(scopes(WORKSPACES_READ))],
)
def list_state_versions(
    workspace_id: str = WorkspaceId,
    page_size: Annotated[int, Query(ge=1, le=state_versions.MAX_PAGE_SIZE)] = state_versions.DEFAULT_PAGE_SIZE,
    page_token: Annotated[str | None, Query(max_length=2048)] = None,
) -> dict[str, Any]:
    """One page of a workspace's state history, newest first.

    Guarded by the same scope as reading the workspace itself, so state history
    is reachable by exactly the callers that can already see the workspace and by
    no one else. A workspace that has never run answers an empty page.
    """
    try:
        return state_versions.list_state_versions(
            workspace_id,
            page_size=page_size,
            page_token=page_token,
        )
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except state_versions.StateBucketMissingError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="State history is unavailable: no state bucket is configured.",
        ) from error
    except state_versions.InvalidPageTokenError as error:
        raise HTTPException(status_code=400, detail="Invalid state history page token.") from error


@router.get(
    "/workspaces/{workspace_id}/state-versions/{state_version_id}",
    response_model=StateVersionDetail,
    dependencies=[Depends(scopes(WORKSPACES_READ))],
)
def get_state_version(
    workspace_id: str = WorkspaceId,
    state_version_id: str = StateVersionId,
) -> dict[str, Any]:
    """One state version's metadata. Never its resources or its outputs."""
    try:
        return state_versions.get_state_version(workspace_id, state_version_id)
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except state_versions.StateVersionNotFoundError as error:
        msg = "No such state version."
        raise _not_found(msg) from error
    except state_versions.StateBucketMissingError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="State history is unavailable: no state bucket is configured.",
        ) from error


@router.post(
    "/workspaces/{workspace_id}/state-versions/{state_version_id}/download",
    response_model=StateVersionDownload,
    dependencies=[Depends(scopes(WORKSPACES_READ, STATE_DOWNLOAD))],
)
def download_state_version(
    request: Request,
    response: Response,
    *,
    workspace_id: str = WorkspaceId,
    state_version_id: str = StateVersionId,
    claims: Annotated[AuthorizerClaims, Depends(auth_claims)],
) -> dict[str, Any]:
    """Mint a short lived URL with workspaces:read and explicit state:download access.

    A `POST` rather than a `GET` because it is not a read: it mints a bearer
    credential for the most sensitive object the product stores, and that is an
    event worth being a distinct, non cacheable, non prefetchable call.

    The scope guard runs before this function is entered and the service checks
    the version belongs to this workspace before it signs anything, so no URL
    exists until both have passed. The handover is recorded first, because an
    audit line written after the URL is minted would be missing exactly when it
    matters most.
    """
    response.headers["Cache-Control"] = "no-store"
    try:
        record_state_download(
            request,
            claims,
            workspace_id=workspace_id,
            state_version_id=state_version_id,
        )
        return state_versions.state_version_download(workspace_id, state_version_id)
    except service.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except state_versions.StateVersionNotFoundError as error:
        msg = "No such state version."
        raise _not_found(msg) from error
    except state_versions.StateBucketMissingError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="State history is unavailable: no state bucket is configured.",
        ) from error
