"""Run triggers: a workspace's apply queueing a run on another workspace.

The path's workspace is the upstream. Reading needs `workspaces:read`. Every change
needs `workspaces:write` and a login within the step-up window, since a trigger
lets one workspace's applies start runs, and with auto-apply applies, on another.
Creating or editing one also needs `runs:write`, because it decides when runs start.
A run's API token never holds `runs:write`; on these two routes alone, a run token
holding the factory grant stands in for it, so the factory configuration can declare
triggers without its runs gaining the power to queue or control runs directly. A run's
API token reaches only its own workspace on both ends, unless it holds the factory grant.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from webbpulse.identity.claims import AuthorizerClaims
from webbpulse.identity.scopes import FORBIDDEN_ERROR_CODE, claims_scopes
from webbpulse.messages import forbidden

from app.common.core.auth import (
    RUNS_WRITE,
    WORKSPACES_READ,
    WORKSPACES_WRITE,
    ensure_run_api_reach,
    holds_factory_grant,
    is_run_api_claims,
    run_api_workspace_binding,
    scopes,
    sudo,
)
from app.common.core.auth import claims as auth_claims
from app.common.workspaces.reads import WorkspaceNotFoundError
from app.common.workspaces.run_triggers import MAX_RUN_TRIGGERS_PER_WORKSPACE, StoredRunTrigger

from . import run_triggers as store
from .router import WorkspaceId
from .schemas.run_trigger import RunTrigger, RunTriggerCreate, RunTriggerList, RunTriggerUpdate

router = APIRouter(dependencies=[Depends(run_api_workspace_binding)])

RunTriggerId = Path(min_length=4, max_length=64, pattern=r"^rt-[0-9A-HJKMNP-TV-Z]{26}$")

CHANGE_EVENT = "workspaces.run_trigger.change"
"""The log event a trigger change is recorded under, naming who, which and what."""

CYCLE_CODE = "RUN_TRIGGER_CYCLE"
"""422: the trigger would let an apply lead back to its own workspace."""

DOWNSTREAM_INVALID_CODE = "RUN_TRIGGER_DOWNSTREAM_INVALID"
"""422: the downstream does not exist, or has no repository and tracked branch."""

DUPLICATE_CODE = "RUN_TRIGGER_DUPLICATE"
"""409: the workspace already triggers that downstream."""

LIMIT_CODE = "RUN_TRIGGER_LIMIT"
"""409: the workspace already holds the most triggers it may."""

CONFLICT_CODE = "RUN_TRIGGER_CONFLICT"
"""409: concurrent edits kept changing the workspace, so the trigger was not added."""

TriggerAuthority = Literal["runs:write", "factory"]
"""How a trigger change was authorized: the caller's own `runs:write`, or the factory grant."""

FACTORY_AUTHORITY: Final[TriggerAuthority] = "factory"
RUNS_WRITE_AUTHORITY: Final[TriggerAuthority] = "runs:write"

_log = logging.getLogger(__name__)


def trigger_authority(current: AuthorizerClaims) -> TriggerAuthority | None:
    """Which authority lets the caller decide when runs start, or None when it holds neither.

    Args:
        current: The request's verified claims.

    Returns:
        `"runs:write"` for a caller holding that scope, `"factory"` for a run's API token
        that holds the factory grant right now, and None for anyone else.
    """
    if RUNS_WRITE in claims_scopes(current):
        return RUNS_WRITE_AUTHORITY
    if is_run_api_claims(current) and holds_factory_grant(current):
        return FACTORY_AUTHORITY
    return None


async def require_trigger_authority(
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
) -> TriggerAuthority:
    """Refuse a caller that may not decide when runs start, with the same 403 a missing scope gets.

    Args:
        current: The request's verified claims.

    Returns:
        The authority the change is made under.

    Raises:
        HTTPException: 403 `INSUFFICIENT_SCOPE` when the caller holds neither `runs:write`
            nor, as a run's API token, the factory grant.
    """
    authority = trigger_authority(current)
    if authority is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"message": forbidden(), "error_code": FORBIDDEN_ERROR_CODE},
        )
    return authority


def _no_workspace() -> HTTPException:
    """The 404 for an absent workspace."""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such workspace.")


def _no_trigger() -> HTTPException:
    """The 404 for an absent trigger."""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such run trigger.")


def _refused(status_code: int, message: str, error_code: str) -> HTTPException:
    """A refusal carrying a message and the code a client branches on."""
    return HTTPException(status_code=status_code, detail={"message": message, "error_code": error_code})


def _render(trigger: StoredRunTrigger) -> dict[str, Any]:
    """The response body of one trigger."""
    return dict(trigger)


def _record_change(
    current: AuthorizerClaims,
    action: str,
    workspace_id: str,
    trigger_id: str,
    authority: TriggerAuthority | None = None,
) -> None:
    """Log one trigger change with who made it and, for a create or an update, under which authority.

    Args:
        current: The verified claims of the caller.
        action: `create`, `update` or `delete`.
        workspace_id: The upstream workspace.
        trigger_id: The trigger changed.
        authority: The authority a create or an update was made under.
    """
    _log.info(
        "Changed a run trigger.",
        extra={
            "event": CHANGE_EVENT,
            "action": action,
            "workspace_id": workspace_id,
            "trigger_id": trigger_id,
            "actor": str(current.get("sub", "") or ""),
            "authority": authority,
        },
    )


@router.get(
    "/workspaces/{workspace_id}/run-triggers",
    response_model=RunTriggerList,
    dependencies=[Depends(scopes(WORKSPACES_READ))],
)
def list_run_triggers(workspace_id: str = WorkspaceId) -> dict[str, Any]:
    """Every trigger the workspace fires as upstream, ordered by trigger id."""
    try:
        triggers = store.list_run_triggers(workspace_id)
    except WorkspaceNotFoundError as error:
        raise _no_workspace() from error
    return {"items": [_render(trigger) for trigger in triggers]}


@router.post(
    "/workspaces/{workspace_id}/run-triggers",
    response_model=RunTrigger,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(sudo(WORKSPACES_WRITE))],
)
def create_run_trigger(
    payload: RunTriggerCreate,
    request: Request,
    *,
    workspace_id: str = WorkspaceId,
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
    authority: Annotated[TriggerAuthority, Depends(require_trigger_authority)],
) -> dict[str, Any]:
    """Queue a run on `downstream_workspace_id` whenever this workspace applies a change to a watched output.

    The run plans the newest commit of the downstream's tracked branch. While one
    triggered run is still waiting, later triggers fold into it rather than queue
    another. A workspace triggers at most 20 others. 422 when the downstream is
    missing, has no repository and tracked branch, or would close a cycle; 409 when
    the pair already exists or the cap is reached. Needs `runs:write`, or a run's API
    token holding the factory grant.
    """
    ensure_run_api_reach(request, payload.downstream_workspace_id)
    try:
        created = store.create_run_trigger(workspace_id, payload.downstream_workspace_id, payload.watched_outputs)
    except WorkspaceNotFoundError as error:
        raise _no_workspace() from error
    except store.RunTriggerCycleError as error:
        raise _refused(status.HTTP_422_UNPROCESSABLE_ENTITY, str(error), CYCLE_CODE) from error
    except store.InvalidRunTriggerError as error:
        raise _refused(status.HTTP_422_UNPROCESSABLE_ENTITY, str(error), DOWNSTREAM_INVALID_CODE) from error
    except store.DuplicateRunTriggerError as error:
        message = f"This workspace already triggers {payload.downstream_workspace_id}."
        raise _refused(status.HTTP_409_CONFLICT, message, DUPLICATE_CODE) from error
    except store.TooManyRunTriggersError as error:
        message = f"A workspace can trigger at most {MAX_RUN_TRIGGERS_PER_WORKSPACE} workspaces."
        raise _refused(status.HTTP_409_CONFLICT, message, LIMIT_CODE) from error
    except store.RunTriggerConflictError as error:
        message = "The workspace changed while the trigger was being added. Try again."
        raise _refused(status.HTTP_409_CONFLICT, message, CONFLICT_CODE) from error
    _record_change(current, "create", workspace_id, created["trigger_id"], authority)
    return _render(created)


@router.get(
    "/workspaces/{workspace_id}/run-triggers/{trigger_id}",
    response_model=RunTrigger,
    dependencies=[Depends(scopes(WORKSPACES_READ))],
)
def get_run_trigger(workspace_id: str = WorkspaceId, trigger_id: str = RunTriggerId) -> dict[str, Any]:
    """One trigger of the workspace."""
    try:
        return _render(store.get_run_trigger(workspace_id, trigger_id))
    except WorkspaceNotFoundError as error:
        raise _no_workspace() from error
    except store.RunTriggerNotFoundError as error:
        raise _no_trigger() from error


@router.patch(
    "/workspaces/{workspace_id}/run-triggers/{trigger_id}",
    response_model=RunTrigger,
    dependencies=[Depends(sudo(WORKSPACES_WRITE))],
)
def update_run_trigger(
    payload: RunTriggerUpdate,
    *,
    workspace_id: str = WorkspaceId,
    trigger_id: str = RunTriggerId,
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
    authority: Annotated[TriggerAuthority, Depends(require_trigger_authority)],
) -> dict[str, Any]:
    """Replace the trigger's watched outputs; `null` fires it on any output change.

    Needs `runs:write`, or a run's API token holding the factory grant.
    """
    try:
        updated = store.update_run_trigger(workspace_id, trigger_id, payload.watched_outputs)
    except WorkspaceNotFoundError as error:
        raise _no_workspace() from error
    except store.RunTriggerNotFoundError as error:
        raise _no_trigger() from error
    _record_change(current, "update", workspace_id, trigger_id, authority)
    return _render(updated)


@router.delete(
    "/workspaces/{workspace_id}/run-triggers/{trigger_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(sudo(WORKSPACES_WRITE))],
)
def delete_run_trigger(
    *,
    workspace_id: str = WorkspaceId,
    trigger_id: str = RunTriggerId,
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
) -> None:
    """Delete the trigger. A run it already queued is left to finish."""
    try:
        store.delete_run_trigger(workspace_id, trigger_id)
    except WorkspaceNotFoundError as error:
        raise _no_workspace() from error
    except store.RunTriggerNotFoundError as error:
        raise _no_trigger() from error
    _record_change(current, "delete", workspace_id, trigger_id)


__all__ = ["router"]
