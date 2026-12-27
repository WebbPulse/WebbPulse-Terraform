"""Resolving a phase's Step Functions task token on the runner's behalf.

`SendTaskSuccess` and `SendTaskFailure` accept no resource scoping for a callback
token, so a runner task allowed to call them could complete any execution's
waiting state. The runner therefore holds no Step Functions permission. It
reports through `POST /runs/{id}/phase-result` with its run token, and this module
resolves the token its phase waits on from that task's own overrides and sends
the outcome. Liveness takes the same road: `POST /runs/{id}/heartbeat` becomes a
`SendTaskHeartbeat` on that token, so a runner that goes silent is caught by the
state's heartbeat timeout. A runner that dies before it can report is failed by
the task stop consumer instead. A credential refresh is resolved the same way, so
only the live runner of the phase the run is in can get fresh keys.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, cast

import boto3
from botocore.exceptions import ClientError

from app.common.composition.settings import Settings, get_settings

from . import runner_tokens, service

if TYPE_CHECKING:
    from collections.abc import Mapping

    from mypy_boto3_stepfunctions.client import SFNClient

    from .schemas.run import Phase

_log = logging.getLogger(__name__)


def _stepfunctions(settings: Settings) -> SFNClient:
    """A Step Functions client. Imported late so nothing connects at import."""
    return boto3.client("stepfunctions", region_name=settings.AWS_REGION_NAME or None)


class PhaseTaskUnresolvedError(Exception):
    """No live runner task of this run's phase could be found to resolve."""


class PhaseTaskEndedError(Exception):
    """The phase's task token is no longer waiting, so the execution has moved on without it."""


def phase_token(run: Mapping[str, Any], phase: str, *, settings: Settings) -> str:
    """The task token this run's phase waits on.

    Raises:
        PhaseTaskUnresolvedError: No runner task exchanged for the run, or it has stopped
            or was started for another run or phase.
    """
    try:
        return runner_tokens.phase_task_token(run, phase, settings=settings)
    except runner_tokens.ExchangeRefusedError as error:
        raise PhaseTaskUnresolvedError(str(error)) from error


def succeed(
    task_token: str,
    exit_code: int,
    changes: Mapping[str, Any],
    *,
    has_changes: bool,
    settings: Settings,
) -> None:
    """Hand the state machine the phase's exit code, change counts and whether it changes anything.

    `has_changes` is what decides a plan's apply, because a plan changing only
    outputs counts no resources. The counts stay for an execution started from an
    older definition, which decides on them alone.

    Args:
        task_token: The phase task's token.
        exit_code: The phase's exit code.
        changes: The phase's add, change and destroy counts.
        has_changes: Whether the plan changes a resource or an output.
        settings: The deployment settings.
    """
    payload = {
        "exit_code": exit_code,
        "changes": {field: int(changes.get(field, 0) or 0) for field in ("add", "change", "destroy")},
        "has_changes": has_changes,
    }
    _stepfunctions(settings).send_task_success(taskToken=task_token, output=json.dumps(payload))


def fail(run_id: str, task_token: str, error: str, cause: str, *, settings: Settings) -> bool:
    """Hand the state machine the runner's error name, returning whether it was sent.

    A token already consumed means the execution moved on, which is work done.
    """
    try:
        _stepfunctions(settings).send_task_failure(
            taskToken=task_token,
            error=error[: service.ERROR_MAX_LENGTH],
            cause=cause[: service.CAUSE_MAX_LENGTH],
        )
    except ClientError as client_error:
        code = str(client_error.response.get("Error", {}).get("Code", ""))
        if code in service.CONSUMED_TOKEN_ERRORS:
            return False
        raise
    _log.info(
        "Failed a phase on the runner's report.",
        extra={"event": "runs.phase_task.reported_failure", "run_id": run_id, "error": error},
    )
    return True


REPORTED_FAILURE_ERROR = "PhaseFailed"
"""The error name for a phase result that carries a failing exit code but no name."""


def report(run_id: str, result: dict[str, Any], *, settings: Settings | None = None) -> dict[str, Any]:
    """Record a phase's outcome and resolve the task token its state waits on.

    A result naming an `error_name` is a runner failure: only the token is failed,
    and the state machine's own error path marks the run, so the run's error reads
    `The run failed with <error_name>.` exactly as the run role check expects. A name
    in `service.EXPLAINED_FAILURES` also gets its cause written after the name. Any
    other result is recorded as before and then sent as the task's success, or as
    `PhaseFailed` when its exit code says the phase failed.

    A plan reported as successful is refused when the policy sets its run was given do
    not let it stand (see `service.plan_policy_refusal`). It is then a failure under the
    refusal's own name, exactly as if the runner had reported it.

    The token is resolved before anything is written, so a report from a task that
    cannot be matched to the phase changes nothing. Diagnostics the result carries
    are stored before the token is resolved as failed, so the run is errored only
    once they are on it, and the check reporting its failure can list them.

    Raises:
        RunNotFoundError: No such run.
        PhaseMismatchError: The reported phase is not the one the run is in.
        PhaseTaskUnresolvedError: The phase's runner task cannot be resolved.
    """
    resolved = settings or get_settings()
    run = service.get_run(run_id, settings=resolved)
    phase = str(result["phase"])
    expected = {"plan": "planning", "apply": "applying"}[phase]
    if run.get("status") != expected:
        msg = f"{run_id} is {run.get('status')}, not {expected}"
        raise service.PhaseMismatchError(msg)
    token = phase_token(run, phase, settings=resolved)
    diagnostics = list(result.get("diagnostics") or [])
    if diagnostics:
        service.record_diagnostics(run, cast("Phase", phase), diagnostics, settings=resolved)

    exit_code = int(result.get("exit_code", 0))
    failed = exit_code != 0 and not (phase == "plan" and exit_code == service.PLAN_CHANGES_EXIT)
    error_name = str(result.get("error_name") or "")
    cause = str(result.get("error") or "")
    if phase == "plan" and not failed and not error_name:
        refusal = service.plan_policy_refusal(run, settings=resolved)
        if refusal is not None:
            error_name, cause = refusal.error_name, refusal.cause
    if error_name:
        if fail(run_id, token, error_name, cause, settings=resolved):
            service.explain_runner_failure(run_id, error_name, cause, settings=resolved)
        return run

    updated = service.record_phase_result(run_id, result, settings=resolved)
    if failed:
        fail(run_id, token, REPORTED_FAILURE_ERROR, cause, settings=resolved)
    else:
        succeed(
            token,
            exit_code,
            dict(result.get("changes") or {}),
            has_changes=bool(updated.get("has_changes")),
            settings=resolved,
        )
    return updated


def heartbeat(run_id: str, phase: str, *, settings: Settings | None = None) -> dict[str, Any]:
    """Tell the phase's waiting state that its runner is still alive.

    Resolved exactly like a result, so a runner can only keep its own phase
    alive. A token Step Functions has already timed out or completed is
    `PhaseTaskEndedError`, which tells the runner to stop its engine.

    Raises:
        RunNotFoundError: No such run.
        PhaseMismatchError: The run is not in the phase the runner is running.
        PhaseTaskUnresolvedError: The phase's runner task cannot be resolved.
        PhaseTaskEndedError: The phase's task token no longer waits.
    """
    resolved = settings or get_settings()
    run = service.get_run(run_id, settings=resolved)
    expected = {"plan": "planning", "apply": "applying"}[phase]
    if run.get("status") != expected:
        msg = f"{run_id} is {run.get('status')}, not {expected}"
        raise service.PhaseMismatchError(msg)
    token = phase_token(run, phase, settings=resolved)
    try:
        _stepfunctions(resolved).send_task_heartbeat(taskToken=token)
    except ClientError as client_error:
        code = str(client_error.response.get("Error", {}).get("Code", ""))
        if code in service.CONSUMED_TOKEN_ERRORS or code == "InvalidToken":
            raise PhaseTaskEndedError(code) from client_error
        raise
    return run


def _live_phase_run(run_id: str, phase: str, *, settings: Settings) -> dict[str, Any]:
    """The run, once it is in `phase` and that phase's runner task is resolvable.

    Raises:
        RunNotFoundError: No such run.
        PhaseMismatchError: The run is not in the phase the runner is running.
        PhaseTaskUnresolvedError: The phase's runner task cannot be resolved.
    """
    run = service.get_run(run_id, settings=settings)
    expected = {"plan": "planning", "apply": "applying"}[phase]
    if run.get("status") != expected:
        msg = f"{run_id} is {run.get('status')}, not {expected}"
        raise service.PhaseMismatchError(msg)
    phase_token(run, phase, settings=settings)
    return run


def refresh_credentials(run_id: str, phase: Phase, *, settings: Settings | None = None) -> dict[str, Any]:
    """Vend the live runner of a run's current phase a fresh pair of keys.

    A settled run, a run that has left `phase` and a task that is no longer the
    phase's runner are all refused before anything is vended, so a refresh never
    outlives the phase or crosses into the next one.

    Raises:
        RunNotFoundError: No such run.
        PhaseMismatchError: The run is not in the phase the runner is running.
        PhaseTaskUnresolvedError: The phase's runner task cannot be resolved.
    """
    resolved = settings or get_settings()
    run = _live_phase_run(run_id, phase, settings=resolved)
    return service.refresh_credentials(run, phase, settings=resolved)


__all__ = [
    "REPORTED_FAILURE_ERROR",
    "PhaseTaskEndedError",
    "PhaseTaskUnresolvedError",
    "fail",
    "heartbeat",
    "phase_token",
    "refresh_credentials",
    "report",
    "succeed",
]
