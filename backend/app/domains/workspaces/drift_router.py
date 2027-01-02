"""Drift detection: a workspace's setting under `/api/v1` and its last result as HCP's assessment.

Reading needs `workspaces:read`. Changing the setting needs `workspaces:write` and a
login within the step-up window, since it starts runs that assume the workspace's role
on a schedule. A run's API token reaches only its own workspace.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Response, status
from webbpulse.identity.claims import AuthorizerClaims

from app.common.composition.settings import get_settings
from app.common.core.auth import WORKSPACES_READ, WORKSPACES_WRITE, run_api_workspace_binding, scopes, sudo
from app.common.core.auth import claims as auth_claims
from app.common.runs.drift_baseline import baseline
from app.common.tfe.jsonapi import JsonApiRoute, document, not_found, resource, timestamp
from app.common.tfe.resources import ORGANIZATION
from app.common.workspaces import drift
from app.common.workspaces.reads import WorkspaceNotFoundError, get_workspace

from .router import WorkspaceId
from .schemas.drift import DriftDetection, DriftDetectionUpdate

router = APIRouter(include_in_schema=False, dependencies=[Depends(run_api_workspace_binding)])

tfe_router = APIRouter(
    prefix="/api/v2",
    include_in_schema=False,
    route_class=JsonApiRoute,
    dependencies=[Depends(run_api_workspace_binding)],
)

CHANGE_EVENT: Final = "workspaces.drift_detection.change"
"""The log event a setting change is recorded under, naming who and what."""

ASSESSMENT_ID_PREFIX: Final = "asmtres-"
"""HCP's assessment result id prefix, ahead of the check's run ULID."""

_log = logging.getLogger(__name__)


def _no_workspace() -> HTTPException:
    """The 404 for an absent workspace."""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such workspace.")


def _render(workspace_id: str) -> dict[str, Any]:
    """The workspace's drift detection as the response shows it.

    Raises:
        WorkspaceNotFoundError: No such workspace.
    """
    settings = get_settings()
    workspace = get_workspace(workspace_id, settings=settings, consistent=True)
    reason = drift.blocked_reason(workspace, organization=ORGANIZATION, now=datetime.now(UTC))
    if reason is None:
        _, reason = baseline(workspace_id, settings=settings)
    return {**drift.workspace_drift(workspace), "blocked_reason": reason}


@router.get(
    "/workspaces/{workspace_id}/drift-detection",
    response_model=DriftDetection,
    dependencies=[Depends(scopes(WORKSPACES_READ))],
)
def read_drift_detection(workspace_id: str = WorkspaceId) -> dict[str, Any]:
    """The workspace's setting, its last check, and why the next one would not start now."""
    try:
        return _render(workspace_id)
    except WorkspaceNotFoundError as error:
        raise _no_workspace() from error


@router.put(
    "/workspaces/{workspace_id}/drift-detection",
    response_model=DriftDetection,
    dependencies=[Depends(sudo(WORKSPACES_WRITE))],
)
def set_drift_detection(
    payload: DriftDetectionUpdate,
    *,
    workspace_id: str = WorkspaceId,
    current: Annotated[AuthorizerClaims, Depends(auth_claims)],
) -> dict[str, Any]:
    """Turn scheduled checks on or off and set how often they run. Turning them off clears the result."""
    try:
        drift.configure(
            workspace_id, enabled=payload.enabled, interval_hours=payload.interval_hours, settings=get_settings()
        )
        rendered = _render(workspace_id)
    except WorkspaceNotFoundError as error:
        raise _no_workspace() from error
    _log.info(
        "Changed drift detection.",
        extra={
            "event": CHANGE_EVENT,
            "workspace_id": workspace_id,
            "enabled": payload.enabled,
            "interval_hours": payload.interval_hours,
            "actor": str(current.get("sub", "") or ""),
        },
    )
    return rendered


@tfe_router.get(
    "/workspaces/{workspace_id}/current-assessment-result",
    dependencies=[Depends(scopes(WORKSPACES_READ))],
)
def read_current_assessment_result(workspace_id: str = WorkspaceId) -> Response:
    """The workspace's last drift check in HCP's `assessment-results` shape, 404 before the first."""
    try:
        workspace = get_workspace(workspace_id, settings=get_settings())
    except WorkspaceNotFoundError as error:
        what = "workspace"
        raise not_found(what) from error
    result = drift.workspace_drift(workspace)["result"]
    if result is None:
        what = "assessment result"
        raise not_found(what)
    return document(
        resource(
            "assessment-results",
            f"{ASSESSMENT_ID_PREFIX}{result['run_id'].rsplit('-', 1)[-1]}",
            {
                "drifted": result["drifted"],
                "succeeded": result["succeeded"],
                "error-msg": result["error"],
                "resources-drifted": result["resources_drifted"],
                "created-at": timestamp(result["checked_at"]),
            },
        )
    )


__all__ = ["router", "tfe_router"]
