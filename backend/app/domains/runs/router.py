"""The runs domain's routes, including the six the runner owns.

Routes on three different credentials. Most are guarded by `require_scopes`
and reached by a person through the JWT authorizer or an agent through a `wpk_`
key. Five, the bundle, the artifact upload, the heartbeat, the credential refresh
and the phase result, are guarded by
a run token bound to the run in the path, because the bundle carries decrypted
variables and no human scope should open it. The runner token route is guarded
by nothing but the runner task's own signed AWS identity, which is how the
runner gets that run token without it passing through the execution input.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, status
from webbpulse.identity.claims import AuthorizerClaims
from webbpulse.identity.scopes import claims_scopes

from app.common import audit, provenance
from app.common.core.auth import (
    RUNS_APPLY,
    RUNS_READ,
    RUNS_WRITE,
    RunnerRoute,
    claims,
    require_run_token,
    scopes,
    unauthenticated,
)
from app.common.workspaces import reads as workspace_reads
from app.common.workspaces.projects import PROJECT_ID_PATTERN

from . import phase_tasks, runner_tokens, service, vending, waiting
from .actor import actor_from_claims
from .schemas.run import (
    ArtifactUpload,
    ArtifactUploadCreate,
    LogPage,
    PhaseResult,
    PhaseResultAccepted,
    Run,
    RunBundle,
    RunCreate,
    RunCreated,
    RunDecisionRequest,
    RunList,
    RunnerCredentials,
    RunnerCredentialsRequest,
    RunnerHeartbeat,
    RunnerToken,
    RunnerTokenRequest,
    RunPlan,
)

router = APIRouter()
runner_router = APIRouter(route_class=RunnerRoute)
"""The six runner routes, whose validation failures answer 401 to a caller without a run token."""

RUN_ID_PATTERN = r"^run-[0-9A-HJKMNP-TV-Z]{26}$"
RunId = Path(min_length=4, max_length=64, pattern=RUN_ID_PATTERN)
WorkspaceIdQuery = Query(
    default=None,
    min_length=4,
    max_length=64,
    pattern=r"^ws-[0-9A-HJKMNP-TV-Z]{26}$",
)


def _not_found(message: str) -> HTTPException:
    """The 404 every absent row raises."""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=message)


def _conflict(message: str, *, error_code: str | None = None) -> HTTPException:
    """The 409 every refused transition raises, optionally carrying a stable code."""
    detail: Any = message if error_code is None else {"message": message, "error_code": error_code}
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


AUTO_APPLY_NOT_PERMITTED_CODE = "AUTO_APPLY_NOT_PERMITTED"
"""The code a create carries when it asks to auto-apply and its caller lacks `runs:apply`."""

RUN_ROLE_MISSING_CODE = "RUN_ROLE_MISSING"
"""The code a caller matches on to send a person to the workspace's run role setup."""

PENDING_RUN_ROLE_MISSING_CODE = "PENDING_RUN_ROLE_MISSING"
"""The code a run role check carries when the workspace has no staged role to verify."""

RUN_ROLE_ASSUME_FAILED_CODE = "RUN_ROLE_ASSUME_FAILED"
"""The code a bundle carries when the workspace's run role refused the vending role.
The runner reports it as `AssumeRoleFailed`, which is what the run role check reads."""

WORKLOAD_IDENTITY_MISCONFIGURED_CODE = "WORKLOAD_IDENTITY_MISCONFIGURED"
"""The code a bundle or refresh carries when `TFC_GCP_PROVIDER_AUTH` or `TFC_AZURE_PROVIDER_AUTH`
is set without the provider name or client id it needs. The runner reports it as
`WorkloadIdentityMisconfiguredError`."""

RUN_CREDENTIALS_UNAVAILABLE_CODE = "RUN_CREDENTIALS_UNAVAILABLE"
"""The code a bundle carries when this deployment could not vend credentials at all."""

PHASE_TASK_UNRESOLVED_CODE = "PHASE_TASK_UNRESOLVED"
"""The code a phase result carries when no runner task of the phase matches the run."""

PHASE_MISMATCH_CODE = "PHASE_MISMATCH"
"""The code a heartbeat carries when the run has left the runner's phase."""

PHASE_TASK_ENDED_CODE = "PHASE_TASK_ENDED"
"""The code a heartbeat carries when the phase's state no longer waits on its task token."""

SAVED_PLAN_STALE_CODE = "SAVED_PLAN_STALE"
"""The code a confirm carries when the saved plan's state changed and the plan was discarded."""

WORKSPACE_BUSY_CODE = "WORKSPACE_BUSY"
"""The code a confirm carries when another run is executing on the saved plan's workspace."""


@router.post(
    "/runs",
    response_model=RunCreated,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(scopes(RUNS_WRITE))],
)
def create_run(
    request: Request,
    payload: RunCreate,
    current: Annotated[AuthorizerClaims, Depends(claims)],
) -> dict[str, Any]:
    """Queue or start a run.

    A run queued behind the workspace's active one comes back `pending` with
    `queued_behind` set and no token, which is the caller's signal that nothing is
    executing yet.

    A workspace with no run role is a 409 carrying `RUN_ROLE_MISSING`, since the
    runner would have nothing to assume.

    `run_role_check` starts a plan only run that assumes the workspace's staged
    `pending_run_role_arn` rather than its current role. It is a 409 carrying
    `PENDING_RUN_ROLE_MISSING` when no role is staged.

    A run that is not plan only on a config version that may only be planned, one
    that is speculative or came from a pull request or an untracked branch, is a 422
    carrying `CONFIG_VERSION_PLAN_ONLY`.

    A destroy run on a workspace with `allow_destroy_plan` off is a 422 carrying
    `DESTROY_PLAN_NOT_ALLOWED`, plan only or not.

    `auto_apply` overrides the workspace's setting for this run. True needs `runs:apply`,
    since it is a confirmation made up front, and is otherwise a 403 carrying
    `AUTO_APPLY_NOT_PERMITTED`. A caller without that scope who leaves it out on a workspace
    that auto-applies gets a run that waits for a confirmation.

    The actor and the credential's id are taken from the verified request here,
    because this request is the only moment the triggering principal is known.
    """
    try:
        created = service.create_run(
            payload.model_dump(),
            actor=actor_from_claims(current),
            created_by=provenance.from_request(request, current),
            may_apply=RUNS_APPLY in claims_scopes(current),
        )
    except workspace_reads.WorkspaceNotFoundError as error:
        msg = "No such workspace."
        raise _not_found(msg) from error
    except service.DestroyPlanNotAllowedError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": str(error), "error_code": service.DESTROY_PLAN_NOT_ALLOWED_CODE},
        ) from error
    except service.AutoApplyNotPermittedError as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"message": str(error), "error_code": AUTO_APPLY_NOT_PERMITTED_CODE},
        ) from error
    except workspace_reads.RunRoleMissingError as error:
        msg = "This workspace has no run role ARN yet, so a run has nothing to assume."
        raise _conflict(
            msg,
            error_code=RUN_ROLE_MISSING_CODE,
        ) from error
    except service.PendingRunRoleMissingError as error:
        msg = "This workspace has no staged run role, so there is nothing for a run role check to verify."
        raise _conflict(
            msg,
            error_code=PENDING_RUN_ROLE_MISSING_CODE,
        ) from error
    except workspace_reads.ConfigVersionNotFoundError as error:
        msg = "No such config version."
        raise _not_found(msg) from error
    except service.ConfigVersionNotReadyError as error:
        msg = "That config version has no uploaded configuration."
        raise _conflict(msg) from error
    except service.ConfigVersionPlanOnlyError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": str(error), "error_code": service.CONFIG_VERSION_PLAN_ONLY_CODE},
        ) from error
    return service.render_run(created)


@router.get(
    "/runs",
    response_model=RunList,
    dependencies=[Depends(scopes(RUNS_READ))],
)
def list_runs(
    workspace_id: str | None = WorkspaceIdQuery,
    project_id: Annotated[str | None, Query(max_length=64, pattern=PROJECT_ID_PATTERN)] = None,
    limit: Annotated[int | None, Query(ge=1, le=service.MAX_RUN_PAGE_SIZE)] = None,
    cursor: Annotated[str | None, Query(pattern=RUN_ID_PATTERN)] = None,
) -> dict[str, Any]:
    """Runs, newest first, in one workspace or across every workspace.

    Naming `workspace_id` returns that workspace's runs in full and 404s for a
    workspace that does not exist, unchanged. Omitting it returns a page of every
    workspace's runs off the recency index; pass `next_cursor` back as `cursor`
    to continue. `limit` and `cursor` page only the cross-workspace list, so they
    are refused alongside a workspace rather than ignored.

    Naming `project_id` instead returns the newest `limit` runs across that project's
    workspaces, with no cursor: it is a recent activity view, not a full history.

    Both modes need exactly `runs:read`, the only check the per-workspace list
    has ever made: there is no per-workspace ACL, so the cross-workspace list
    returns nothing the caller could not list one workspace at a time.
    """
    if project_id is not None:
        if workspace_id is not None or cursor is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="project_id takes neither workspace_id nor cursor.",
            )
        items = service.list_project_runs(project_id, limit=limit or service.DEFAULT_RUN_PAGE_SIZE)
        return {"items": [service.render_run(item) for item in items], "next_cursor": None}
    if workspace_id is not None:
        if limit is not None or cursor is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="limit and cursor page only the cross-workspace list.",
            )
        try:
            items = service.list_runs(workspace_id)
        except workspace_reads.WorkspaceNotFoundError as error:
            msg = "No such workspace."
            raise _not_found(msg) from error
        return {"items": [service.render_run(item) for item in items], "next_cursor": None}

    items, next_cursor = service.list_all_runs(limit=limit or service.DEFAULT_RUN_PAGE_SIZE, cursor=cursor)
    return {"items": [service.render_run(item) for item in items], "next_cursor": next_cursor}


@router.get(
    "/runs/{run_id}",
    response_model=Run,
    dependencies=[Depends(scopes(RUNS_READ))],
)
def get_run(run_id: str = RunId) -> dict[str, Any]:
    """One run by id, with what it is waiting on while it is pending."""
    try:
        run = service.get_run(run_id)
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    rendered = service.render_run(run)
    reason = waiting.waiting_on(run, service.get_run)
    if reason is not None:
        rendered["waiting_on"] = reason.model_dump()
    return rendered


@router.post(
    "/runs/{run_id}/confirm",
    response_model=Run,
    dependencies=[Depends(scopes(RUNS_APPLY))],
)
def confirm_run(
    request: Request,
    *,
    run_id: str = RunId,
    payload: Annotated[RunDecisionRequest | None, Body()] = None,
    current: Annotated[AuthorizerClaims, Depends(claims)],
) -> dict[str, Any]:
    """Apply a planned run. Needs `runs:apply`, not `runs:write`, and no step-up.

    The body is optional; its comment is kept on the run with the confirming actor.
    """
    comment = payload.comment if payload is not None else ""
    try:
        confirmed = service.confirm_run(
            run_id,
            actor=actor_from_claims(current),
            comment=comment,
            moved_by=provenance.from_request(request, current),
        )
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    except service.SavedPlanStaleError as error:
        raise _conflict(service.SAVED_PLAN_STALE_MESSAGE, error_code=SAVED_PLAN_STALE_CODE) from error
    except service.WorkspaceBusyError as error:
        raise _conflict(service.WORKSPACE_BUSY_MESSAGE, error_code=WORKSPACE_BUSY_CODE) from error
    except service.RunNotConfirmableError as error:
        msg_0 = "That run is not awaiting a confirmation."
        raise _conflict(msg_0) from error
    except service.ConfigVersionPlanOnlyError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": str(error), "error_code": service.CONFIG_VERSION_PLAN_ONLY_CODE},
        ) from error
    audit.record_run_decision(audit.RUN_CONFIRMED, request=request, claims=current, run=confirmed)
    return service.render_run(confirmed)


@router.post(
    "/runs/{run_id}/cancel",
    response_model=Run,
    dependencies=[Depends(scopes(RUNS_WRITE))],
)
def cancel_run(
    request: Request,
    *,
    run_id: str = RunId,
    current: Annotated[AuthorizerClaims, Depends(claims)],
) -> dict[str, Any]:
    """Cancel a run, stopping its execution if one is running, and record who cancelled it."""
    try:
        return service.render_run(
            service.cancel_run(run_id, moved_by=provenance.from_request(request, current)),
        )
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    except service.RunNotCancellableError as error:
        msg = "That run already finished."
        raise _conflict(msg) from error


@router.post(
    "/runs/{run_id}/discard",
    response_model=Run,
    dependencies=[Depends(scopes(RUNS_WRITE))],
)
def discard_run(
    request: Request,
    *,
    run_id: str = RunId,
    payload: Annotated[RunDecisionRequest | None, Body()] = None,
    current: Annotated[AuthorizerClaims, Depends(claims)],
) -> dict[str, Any]:
    """Drop a plan that was never applied, ending its execution cleanly.

    The body is optional; its comment is kept on the run with the discarding actor.
    """
    comment = payload.comment if payload is not None else ""
    try:
        discarded = service.discard_run(
            run_id,
            actor=actor_from_claims(current),
            comment=comment,
            moved_by=provenance.from_request(request, current),
        )
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    except service.RunNotDiscardableError as error:
        msg = "That run has no plan awaiting a decision."
        raise _conflict(msg) from error
    audit.record_run_decision(audit.RUN_DISCARDED, request=request, claims=current, run=discarded)
    return service.render_run(discarded)


@router.get(
    "/runs/{run_id}/logs",
    response_model=LogPage,
    dependencies=[Depends(scopes(RUNS_READ))],
)
def run_logs(
    run_id: str = RunId,
    phase: Annotated[str, Query(pattern=r"^(plan|apply)$")] = "plan",
    after: Annotated[str | None, Query(max_length=2048)] = None,
    tail: Annotated[int | None, Query(ge=1, le=service.MAX_LOG_TAIL)] = None,
) -> dict[str, Any]:
    """One page of a phase's logs. Pass `next_after` back as `after` to continue.

    A page is empty only at the end of what the stream holds so far, where
    `next_after` is the `after` that was passed. `tail` returns the phase's last
    `tail` events in order instead, with a `next_after` that follows them; it
    cannot be combined with `after`.
    """
    if tail is not None and after is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": "Pass either after or tail, not both.", "error_code": "LOGS_AFTER_AND_TAIL"},
        )
    try:
        return service.run_logs(run_id, "apply" if phase == "apply" else "plan", after, tail=tail)
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error


@router.get(
    "/runs/{run_id}/plan",
    response_model=RunPlan,
    dependencies=[Depends(scopes(RUNS_READ))],
)
def run_plan(run_id: str = RunId) -> dict[str, Any]:
    """A run's plan as structured data: the counts, the resource changes and the outputs.

    The raw `terraform show -json` document is never returned. Every value the
    plan marked sensitive is redacted before the response is built.
    """
    try:
        return service.run_plan(run_id)
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    except service.PlanNotFoundError as error:
        msg = "That run has no plan yet."
        raise _not_found(msg) from error


@runner_router.get(
    "/runs/{run_id}/bundle",
    response_model=RunBundle,
    dependencies=[Depends(require_run_token())],
)
def run_bundle(run_id: str = RunId) -> dict[str, Any]:
    """Everything the runner needs for this run's current phase. Runner only.

    The phase comes from the run's status, not from the caller, so a plan-phase
    runner cannot request the apply phase's unrestricted session policy.
    """
    try:
        return service.run_bundle(run_id)
    except vending.RunRoleAssumeFailedError as error:
        raise _conflict(str(error), error_code=RUN_ROLE_ASSUME_FAILED_CODE) from error
    except vending.WorkloadIdentityMisconfiguredError as error:
        raise _conflict(str(error), error_code=WORKLOAD_IDENTITY_MISCONFIGURED_CODE) from error
    except (vending.VendingUnavailableError, vending.StateCredentialsFailedError) as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": str(error), "error_code": RUN_CREDENTIALS_UNAVAILABLE_CODE},
        ) from error
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    except workspace_reads.WorkspaceNotFoundError as error:
        msg = "That run's workspace no longer exists."
        raise _not_found(msg) from error
    except workspace_reads.ConfigVersionNotFoundError as error:
        msg = "That run's config version no longer exists."
        raise _not_found(msg) from error


@runner_router.post(
    "/runs/{run_id}/artifact-uploads",
    response_model=ArtifactUpload,
    dependencies=[Depends(require_run_token())],
)
def artifact_upload(payload: ArtifactUploadCreate, run_id: str = RunId) -> dict[str, Any]:
    """Mint the presigned PUT for one of this run's artifacts. Runner only.

    The size is the caller's, not a ceiling: `Content-Length` is inside the
    signature, so S3 refuses a body of any other length. A runner therefore asks
    once per artifact, after it knows how many bytes it is about to send, and
    sends the returned headers verbatim.

    The log's key is per phase and the phase comes from the run's status, so a
    plan-phase runner cannot ask for the apply transcript's key. The applied
    outputs are an apply-phase artifact only, and a 422 anywhere else.
    """
    try:
        return service.artifact_upload(run_id, payload.artifact, payload.size_bytes)
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    except service.ArtifactTooLargeError as error:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=str(error),
        ) from error
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(error),
        ) from error


@runner_router.post(
    "/runs/{run_id}/phase-result",
    response_model=PhaseResultAccepted,
    dependencies=[Depends(require_run_token())],
)
def phase_result(payload: PhaseResult, run_id: str = RunId) -> dict[str, Any]:
    """Record a phase's outcome, advance the run and resolve its task token. Runner only.

    The runner holds no Step Functions permission, so this is how both a result and
    a failure reach the waiting state.
    """
    try:
        updated = phase_tasks.report(run_id, payload.model_dump())
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    except service.PhaseMismatchError as error:
        msg = "That run is not in the reported phase."
        raise _conflict(msg) from error
    except phase_tasks.PhaseTaskUnresolvedError as error:
        msg = "No runner task of that phase can be matched to this run."
        raise _conflict(msg, error_code=PHASE_TASK_UNRESOLVED_CODE) from error
    return {"run_id": run_id, "status": updated["status"]}


@runner_router.post(
    "/runs/{run_id}/heartbeat",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_run_token())],
)
def runner_heartbeat(payload: RunnerHeartbeat, run_id: str = RunId) -> None:
    """Keep the phase's waiting state alive with a Step Functions heartbeat. Runner only.

    The runner holds no Step Functions permission, so this is how its liveness
    reaches the state's `HeartbeatSeconds`. Every 409 means the phase is over for
    this runner, which stops its engine on one.
    """
    try:
        phase_tasks.heartbeat(run_id, payload.phase)
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    except service.PhaseMismatchError as error:
        msg = "That run is not in the reported phase."
        raise _conflict(msg, error_code=PHASE_MISMATCH_CODE) from error
    except phase_tasks.PhaseTaskUnresolvedError as error:
        msg = "No runner task of that phase can be matched to this run."
        raise _conflict(msg, error_code=PHASE_TASK_UNRESOLVED_CODE) from error
    except phase_tasks.PhaseTaskEndedError as error:
        msg = "That phase no longer waits on its runner."
        raise _conflict(msg, error_code=PHASE_TASK_ENDED_CODE) from error


@runner_router.post(
    "/runs/{run_id}/credentials",
    response_model=RunnerCredentials,
    dependencies=[Depends(require_run_token())],
)
def runner_credentials(payload: RunnerCredentialsRequest, run_id: str = RunId) -> dict[str, Any]:
    """Vend the phase's provider and state keys again, before the old ones expire. Runner only.

    A vended session lasts at most an hour, the role chaining ceiling, and a phase
    may run for longer. The keys are vended as the bundle vends them, for the phase
    the run is in, and only while that phase's runner task is the live one: a
    settled run revokes the run token, and every 409 means the phase is over.
    """
    try:
        return phase_tasks.refresh_credentials(run_id, payload.phase)
    except service.RunNotFoundError as error:
        msg = "No such run."
        raise _not_found(msg) from error
    except workspace_reads.WorkspaceNotFoundError as error:
        msg = "That run's workspace no longer exists."
        raise _not_found(msg) from error
    except service.PhaseMismatchError as error:
        msg = "That run is not in the reported phase."
        raise _conflict(msg, error_code=PHASE_MISMATCH_CODE) from error
    except phase_tasks.PhaseTaskUnresolvedError as error:
        msg = "No runner task of that phase can be matched to this run."
        raise _conflict(msg, error_code=PHASE_TASK_UNRESOLVED_CODE) from error
    except vending.RunRoleAssumeFailedError as error:
        raise _conflict(str(error), error_code=RUN_ROLE_ASSUME_FAILED_CODE) from error
    except vending.WorkloadIdentityMisconfiguredError as error:
        raise _conflict(str(error), error_code=WORKLOAD_IDENTITY_MISCONFIGURED_CODE) from error
    except (vending.VendingUnavailableError, vending.StateCredentialsFailedError) as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": str(error), "error_code": RUN_CREDENTIALS_UNAVAILABLE_CODE},
        ) from error


@runner_router.post("/runs/{run_id}/runner-token", response_model=RunnerToken)
def runner_token(payload: RunnerTokenRequest, run_id: str = RunId) -> dict[str, Any]:
    """Trade a runner task's signed identity for its run token. Runner only.

    Every refusal is the same 401, a malformed request included, so a caller
    learns nothing about which check failed or what the route expects; the reason
    is logged instead.
    """
    try:
        return {"run_token": runner_tokens.exchange(run_id, payload.headers)}
    except runner_tokens.ExchangeRefusedError as error:
        raise unauthenticated() from error


router.include_router(runner_router)
