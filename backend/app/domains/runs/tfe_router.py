"""The runs function's share of `tfe.v2`: runs, their plans and applies, and the logs the CLI streams.

These are the calls `terraform plan` and `apply` make through a `cloud {}` block once
the configuration is uploaded: create a run, poll it and its workspace's queue, stream
the plan's log, then confirm or discard it and stream the apply's. Every route answers
in HCP's JSON:API shapes and reuses the runs service, so a CLI run is the same run the
console and the v1 API see.

Served at `/api/v2` behind no authorizer, like the workspaces function's share, because
the CLI sends the `terraform login` key as a bearer token. The two log routes take no
bearer at all: go-tfe fetches a log URL bare, so its credential is the HMAC in the path.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from webbpulse.identity.claims import AuthorizerClaims
from webbpulse.identity.scopes import claims_scopes

from app.common import audit, provenance
from app.common.composition.settings import get_settings
from app.common.core import variable_cipher
from app.common.core.auth import RUNS_APPLY, RUNS_READ, RUNS_WRITE, run_api_workspace_binding, scopes
from app.common.tfe.jsonapi import (
    JsonApiRoute,
    conflict,
    document,
    not_found,
    paginate,
    related_id,
    request_attributes,
    resource,
    unprocessable,
)
from app.common.tfe.resources import require_organization, workspace_resource
from app.common.workspaces import reads as workspace_reads

from . import run_options, service, tfe_runs
from .actor import actor_from_claims

if TYPE_CHECKING:  # pragma: no cover
    from .schemas.run import Phase


router = APIRouter(
    prefix="/api/v2",
    include_in_schema=False,
    route_class=JsonApiRoute,
    dependencies=[Depends(run_api_workspace_binding)],
)

ULID = r"[0-9A-HJKMNP-TV-Z]{26}"

RunId = Path(min_length=4, max_length=64, pattern=rf"^run-{ULID}$")

PlanId = Path(min_length=5, max_length=64, pattern=rf"^plan-{ULID}$")

ApplyId = Path(min_length=6, max_length=64, pattern=rf"^apply-{ULID}$")

WorkspaceId = Path(min_length=4, max_length=64, pattern=rf"^ws-{ULID}$")

LogToken = Path(min_length=3, max_length=128, pattern=r"^[0-9]+\.[A-Za-z0-9_-]+$")

MAX_LOG_CHUNK = 1024 * 1024
"""The most bytes one log read returns, well past go-tfe's 64 KiB reads."""


def _run_or_404(run_id: str) -> dict[str, Any]:
    """One run, or the 404 go-tfe maps to `ErrResourceNotFound`."""
    try:
        return service.get_run(run_id)
    except service.RunNotFoundError as error:
        msg = "run"
        raise not_found(msg) from error


def _base_url(request: Request) -> str:
    """The public origin log URLs are built on, the configured API host where there is one."""
    return (get_settings().API_BASE_URL or str(request.base_url)).rstrip("/")


def _log_url(request: Request, kind: str, phase_identifier: str) -> str:
    """A signed log URL for one plan or apply, readable without a bearer until shortly after its phase ends."""
    try:
        token = tfe_runs.log_token(phase_identifier, get_settings())
    except variable_cipher.MasterKeyUnavailableError as error:
        raise HTTPException(
            status_code=503,
            detail={"message": "Run logs cannot be signed in this environment.", "error_code": "UNAVAILABLE"},
        ) from error
    return f"{_base_url(request)}/api/v2/{kind}/{phase_identifier}/logs/{token}"


def _plan(run: Mapping[str, Any], request: Request) -> dict[str, Any]:
    """The run's plan resource with its signed log URL."""
    return tfe_runs.plan_resource(run, _log_url(request, "plans", tfe_runs.plan_id(str(run["run_id"]))))


def _apply(run: Mapping[str, Any], request: Request) -> dict[str, Any]:
    """The run's apply resource with its signed log URL."""
    return tfe_runs.apply_resource(run, _log_url(request, "applies", tfe_runs.apply_id(str(run["run_id"]))))


def _included(run: Mapping[str, Any], request: Request, held: Iterable[str]) -> list[dict[str, Any]]:
    """The resources a run read's `include` asks for. Unknown names are ignored, as HCP does."""
    wanted = {name.strip() for name in request.query_params.get("include", "").split(",") if name.strip()}
    included: list[dict[str, Any]] = []
    if "workspace" in wanted:
        try:
            workspace = workspace_reads.get_workspace(str(run["workspace_id"]))
        except workspace_reads.WorkspaceNotFoundError:
            workspace = None
        if workspace is not None:
            included.append(workspace_resource(workspace, held))
    if "plan" in wanted:
        included.append(_plan(run, request))
    if "apply" in wanted:
        included.append(_apply(run, request))
    return included


def _variables(value: object) -> dict[str, str] | None:
    """A run's `variables` list as the key and HCL value map the service takes."""
    if value is None:
        return None
    if not isinstance(value, list):
        msg = "variables must be a list of key and value objects."
        raise unprocessable(msg)
    variables: dict[str, str] = {}
    for entry in value:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("key"), str):
            msg = "Each run variable needs a string key and value."
            raise unprocessable(msg)
        variables[str(entry["key"])] = str(entry.get("value", ""))
    return variables


def _create_payload(
    attributes: Mapping[str, Any], workspace_id: str, config_version_id: str, *, speculative: bool
) -> dict[str, Any]:
    """The runs service's create payload for one `POST /runs` body."""
    payload: dict[str, Any] = {
        "workspace_id": workspace_id,
        "config_version_id": config_version_id,
        "plan_only": bool(attributes.get("plan-only") or speculative),
        "is_destroy": bool(attributes.get("is-destroy", False)),
        "message": str(attributes.get("message") or ""),
        "target_addrs": attributes.get("target-addrs"),
        "replace_addrs": attributes.get("replace-addrs"),
        "refresh": attributes.get("refresh", True),
        "refresh_only": attributes.get("refresh-only", False),
        "run_variables": _variables(attributes.get("variables")),
    }
    if isinstance(attributes.get("auto-apply"), bool):
        payload["auto_apply"] = attributes["auto-apply"]
    if attributes.get("save-plan") is True and not payload["plan_only"]:
        payload["save_plan"] = True
    return payload


def _requested_config_version_id(relationships: Mapping[str, Any], workspace_id: str) -> str:
    """The configuration version a create names, or the workspace's latest when it names none.

    Only an absent or null relationship asks for the default. One that is present but
    carries no id is a mistake, and is refused rather than run on another version.

    Args:
        relationships: The request's relationships.
        workspace_id: The workspace the run is for.

    Returns:
        The configuration version's id.

    Raises:
        HTTPException: A 422 when the relationship is malformed or the workspace has no
            configuration version to default to.
        WorkspaceNotFoundError: No workspace with this id, when the default is asked for.
    """
    named = related_id(relationships, "configuration-version")
    if named:
        return named
    relationship = relationships.get("configuration-version")
    if relationship is not None and not (
        isinstance(relationship, Mapping) and "data" in relationship and relationship["data"] is None
    ):
        msg = "The configuration-version relationship names no configuration version."
        raise unprocessable(msg)
    latest = tfe_runs.default_config_version_id(workspace_id)
    if latest is None:
        msg = (
            "This run names no configuration version, and the workspace has no uploaded, non-speculative "
            "configuration version to default to."
        )
        raise unprocessable(msg)
    return latest


@router.post("/runs", status_code=201)
async def create_run(
    request: Request,
    current: Annotated[AuthorizerClaims, Depends(scopes(RUNS_WRITE))],
) -> Response:
    """Queue or start a run on an uploaded configuration version.

    A run that names no configuration version uses the workspace's latest uploaded one
    that may apply, as on HCP: never a speculative or pull request one, and on a
    workspace bound to a repository only one from its tracked branch. A workspace with
    none is a 422.

    A run on a speculative configuration version is plan only, which is how a
    `terraform plan` without `-out` asks for one. `auto-apply`, which the CLI sends
    for `-auto-approve`, needs `runs:apply`, since it is a confirmation made up front.
    A caller without that scope who leaves it out on a workspace that auto-applies gets a
    run that waits for a confirmation.
    `save-plan`, which `terraform plan -out` sends, keeps the plan waiting for the
    `terraform apply <planfile>` that confirms it, and never applies on its own.
    A run that is not plan only on a configuration version from a pull request or an
    untracked branch is a 422 with the code `CONFIG_VERSION_PLAN_ONLY`.
    An `is-destroy` run, plan only or not, on a workspace with `allow-destroy-plan` off is
    a 422 with the code `DESTROY_PLAN_NOT_ALLOWED`.
    """
    attributes, relationships = await request_attributes(request)
    held = claims_scopes(current)
    workspace_id = related_id(relationships, "workspace")
    if not workspace_id:
        msg = "A run needs a workspace."
        raise unprocessable(msg)
    try:
        config_version_id = _requested_config_version_id(relationships, workspace_id)
        config_version = workspace_reads.get_config_version(workspace_id, config_version_id)
        payload = _create_payload(
            attributes, workspace_id, config_version_id, speculative=bool(config_version.get("speculative"))
        )
        created = service.create_run(
            payload,
            actor=actor_from_claims(current),
            created_by=provenance.from_request(request, current),
            may_apply=RUNS_APPLY in held,
        )
    except workspace_reads.WorkspaceNotFoundError as error:
        msg = "workspace"
        raise not_found(msg) from error
    except workspace_reads.ConfigVersionNotFoundError as error:
        msg = "configuration version"
        raise not_found(msg) from error
    except service.AutoApplyNotPermittedError as error:
        raise unprocessable(str(error)) from error
    except service.ConfigVersionNotReadyError as error:
        msg = "That configuration version has no uploaded configuration."
        raise unprocessable(msg) from error
    except workspace_reads.RunRoleMissingError as error:
        msg = "This workspace has no run role yet, so a run has nothing to assume."
        raise conflict(msg) from error
    except run_options.InvalidRunOptionsError as error:
        raise unprocessable(str(error)) from error
    except variable_cipher.MasterKeyUnavailableError as error:
        msg = "Run variables cannot be sealed in this environment."
        raise unprocessable(msg) from error
    except (service.ConfigVersionPlanOnlyError, service.DestroyPlanNotAllowedError) as error:
        raise unprocessable(str(error), error_code=error.code) from error
    return document(tfe_runs.run_resource(created, held), status_code=201)


@router.get("/runs/{run_id}")
def read_run(
    request: Request,
    *,
    run_id: str = RunId,
    current: Annotated[AuthorizerClaims, Depends(scopes(RUNS_READ))],
) -> Response:
    """One run, with the workspace, plan and apply it names when `include` asks for them.

    A saved plan whose state moved on is discarded here first, so `terraform apply
    <planfile>` reads it as discarded rather than confirmable.
    """
    held = claims_scopes(current)
    run = _run_or_404(run_id)
    run = service.discard_if_stale(run) or run
    return document(tfe_runs.run_resource(run, held), included=_included(run, request, held))


def _listed(value: str | None) -> frozenset[str]:
    """The values of one comma separated `filter[...]` parameter, empty when it is absent."""
    return frozenset(part.strip() for part in (value or "").split(",") if part.strip())


def _matches(run: Mapping[str, Any], commit: str, statuses: frozenset[str], operations: frozenset[str]) -> bool:
    """Whether a run passes the list's commit, status and operation filters.

    Args:
        run: A stored run row.
        commit: The lowercased `search[commit]`, or empty for any commit.
        statuses: The HCP statuses `filter[status]` names, or empty for any status.
        operations: The operations `filter[operation]` names, or empty for any operation.

    Returns:
        True when every filter given matches. A commit matches only exactly, so a SHA
        prefix and a run no commit triggered never match one.
    """
    if commit and (tfe_runs.commit_sha(run) or "").lower() != commit:
        return False
    if statuses and tfe_runs.run_status(run) not in statuses:
        return False
    return not operations or tfe_runs.run_operation(run) in operations


@router.get("/workspaces/{workspace_id}/runs")
def list_workspace_runs(
    request: Request,
    *,
    workspace_id: str = WorkspaceId,
    current: Annotated[AuthorizerClaims, Depends(scopes(RUNS_READ))],
) -> Response:
    """A workspace's runs, newest first, which the CLI walks to place its run in the queue.

    `search[commit]`, `filter[status]` and `filter[operation]` narrow the list before it
    is paged, as on HCP; the filters take comma separated values.
    """
    held = claims_scopes(current)
    try:
        runs = service.list_runs(workspace_id)
    except workspace_reads.WorkspaceNotFoundError as error:
        msg = "workspace"
        raise not_found(msg) from error
    params = request.query_params
    commit = (params.get("search[commit]") or "").strip().lower()
    statuses = _listed(params.get("filter[status]"))
    operations = _listed(params.get("filter[operation]"))
    runs = [run for run in runs if _matches(run, commit, statuses, operations)]
    page, meta = paginate(runs, request)
    return document([tfe_runs.run_resource(run, held) for run in page], meta=meta)


@router.get("/runs/{run_id}/run-events")
def list_run_events(
    request: Request,
    *,
    run_id: str = RunId,
    _: Annotated[AuthorizerClaims, Depends(scopes(RUNS_READ))],
) -> Response:
    """A run's events, which are empty: the run's timeline lives on the run itself."""
    _run_or_404(run_id)
    page, meta = paginate([], request)
    return document(page, meta=meta)


@router.post("/runs/{run_id}/actions/apply", status_code=202)
def apply_run(
    request: Request,
    *,
    run_id: str = RunId,
    current: Annotated[AuthorizerClaims, Depends(scopes(RUNS_APPLY))],
) -> Response:
    """Confirm a planned run, which is what answering `yes` at the CLI's prompt sends."""
    try:
        confirmed = service.confirm_run(
            run_id,
            actor=actor_from_claims(current),
            moved_by=provenance.from_request(request, current),
        )
    except service.RunNotFoundError as error:
        msg = "run"
        raise not_found(msg) from error
    except service.SavedPlanStaleError as error:
        raise conflict(service.SAVED_PLAN_STALE_MESSAGE) from error
    except service.WorkspaceBusyError as error:
        raise conflict(service.WORKSPACE_BUSY_MESSAGE) from error
    except service.RunNotConfirmableError as error:
        msg_0 = "This run is not awaiting a confirmation."
        raise conflict(msg_0) from error
    except service.ConfigVersionPlanOnlyError as error:
        raise unprocessable(str(error), error_code=service.CONFIG_VERSION_PLAN_ONLY_CODE) from error
    audit.record_run_decision(audit.RUN_CONFIRMED, request=request, claims=current, run=confirmed)
    return Response(status_code=202)


@router.post("/runs/{run_id}/actions/discard", status_code=202)
def discard_run(
    request: Request,
    *,
    run_id: str = RunId,
    current: Annotated[AuthorizerClaims, Depends(scopes(RUNS_WRITE))],
) -> Response:
    """Discard a planned run, which is what answering anything else at the prompt sends."""
    try:
        discarded = service.discard_run(
            run_id,
            actor=actor_from_claims(current),
            moved_by=provenance.from_request(request, current),
        )
    except service.RunNotFoundError as error:
        msg = "run"
        raise not_found(msg) from error
    except service.RunNotDiscardableError as error:
        msg = "This run has no plan awaiting a decision."
        raise conflict(msg) from error
    audit.record_run_decision(audit.RUN_DISCARDED, request=request, claims=current, run=discarded)
    return Response(status_code=202)


@router.post("/runs/{run_id}/actions/cancel", status_code=202)
def cancel_run(
    request: Request,
    *,
    run_id: str = RunId,
    current: Annotated[AuthorizerClaims, Depends(scopes(RUNS_WRITE))],
) -> Response:
    """Cancel a run, which is what an interrupt at the CLI sends, recording who cancelled it."""
    try:
        service.cancel_run(run_id, moved_by=provenance.from_request(request, current))
    except service.RunNotFoundError as error:
        msg = "run"
        raise not_found(msg) from error
    except service.RunNotCancellableError as error:
        msg = "This run can no longer be cancelled."
        raise conflict(msg) from error
    return Response(status_code=202)


@router.get("/plans/{plan_id}")
def read_plan(
    request: Request,
    *,
    plan_id: str = PlanId,
    _: Annotated[AuthorizerClaims, Depends(scopes(RUNS_READ))],
) -> Response:
    """A run's plan, which go-tfe reads for its log URL and again to know the log is done."""
    return document(_plan(_run_or_404(tfe_runs.run_id_of(plan_id)), request))


@router.get("/applies/{apply_id}")
def read_apply(
    request: Request,
    *,
    apply_id: str = ApplyId,
    _: Annotated[AuthorizerClaims, Depends(scopes(RUNS_READ))],
) -> Response:
    """A run's apply, read like its plan."""
    return document(_apply(_run_or_404(tfe_runs.run_id_of(apply_id)), request))


def _log(phase_identifier: str, token: str, phase: Phase, offset: int, limit: int) -> Response:
    """One window of a phase's log, for a path token signed for that phase and still in its window."""
    settings = get_settings()
    msg = "log"
    if not tfe_runs.verify_log_token(phase_identifier, token, settings):
        raise not_found(msg)
    run = _run_or_404(tfe_runs.run_id_of(phase_identifier))
    if not tfe_runs.log_token_in_window(token, run, phase, settings):
        raise not_found(msg)
    body = tfe_runs.log_window(run, phase, offset, limit, settings)
    return Response(content=body, media_type="text/plain", headers={"Cache-Control": "no-store"})


@router.get("/plans/{plan_id}/logs/{token}")
def read_plan_log(
    plan_id: str = PlanId,
    token: str = LogToken,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=0)] = MAX_LOG_CHUNK,
) -> Response:
    """The plan's log from `offset`, framed for go-tfe's log reader."""
    return _log(plan_id, token, "plan", offset, min(limit, MAX_LOG_CHUNK))


@router.get("/applies/{apply_id}/logs/{token}")
def read_apply_log(
    apply_id: str = ApplyId,
    token: str = LogToken,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=0)] = MAX_LOG_CHUNK,
) -> Response:
    """The apply's log from `offset`, framed for go-tfe's log reader."""
    return _log(apply_id, token, "apply", offset, min(limit, MAX_LOG_CHUNK))


@router.get("/organizations/{organization}/runs/queue")
def read_run_queue(
    organization: str,
    request: Request,
    _: Annotated[AuthorizerClaims, Depends(scopes(RUNS_READ))],
) -> Response:
    """The organization's run queue, empty: runs queue per workspace, never on shared capacity."""
    require_organization(organization)
    page, meta = paginate([], request)
    return document(page, meta=meta)


@router.get("/organizations/{organization}/capacity")
def read_capacity(
    organization: str,
    _: Annotated[AuthorizerClaims, Depends(scopes(RUNS_READ))],
) -> Response:
    """The organization's run capacity, which has no organization wide limit to report."""
    require_organization(organization)
    return document(resource("organization-capacity", organization, {"pending": 0, "running": 0}))
