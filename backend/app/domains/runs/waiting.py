"""What a pending run is waiting on, worked out from the run row and the run ahead of it.

A pending run stores only `queued_behind` and, once a start has been made, an
`execution_arn`. A caller reading one run needs to know whether it is queued behind
another run and what that run is doing, waiting for a speculative plan slot, or not
dispatched at all, which is the case that looks like a hang. This reads the blocker
once and states it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, TypeGuard, get_args

from app.common.runs.workspace_runs import RunStatus, reported_status

from . import service
from .schemas.run import RunWaitingOn

RunReader = Callable[[str], Mapping[str, Any]]
"""Reads one run row by id and raises `service.RunNotFoundError` when it is gone."""

_RUN_STATUSES: frozenset[str] = frozenset(get_args(RunStatus))


def _is_status(value: str) -> TypeGuard[RunStatus]:
    """Whether a stored status string is one the API knows.

    Args:
        value: The status read from a run row.

    Returns:
        True when it is a `RunStatus`.
    """
    return value in _RUN_STATUSES


def waiting_on(run: Mapping[str, Any], read_run: RunReader) -> RunWaitingOn | None:
    """Say what a run is waiting on, or `None` when it is not pending.

    Args:
        run: The stored run row.
        read_run: Reads the run named by `queued_behind`.

    Returns:
        The reason the run has not started, or `None` for a run past `pending`.
    """
    if run.get("status") != "pending":
        return None
    ahead = str(run.get("queued_behind") or "")
    if ahead.startswith(service.SPECULATIVE_SLOTS_PREFIX):
        return RunWaitingOn(
            kind="speculative_slots",
            reason="Waiting for a speculative plan slot: the workspace caps how many plans run at once.",
        )
    if ahead:
        return _behind(ahead, read_run)
    if run.get("execution_arn"):
        return RunWaitingOn(kind="start", reason="Started; waiting for the execution to pick the run up.")
    return RunWaitingOn(
        kind="dispatch",
        reason="Not queued behind anything and not started: the control plane has not dispatched this run.",
    )


def _behind(ahead: str, read_run: RunReader) -> RunWaitingOn:
    """Describe a run queued behind another run, naming that run's status.

    Args:
        ahead: The id of the run this one is queued behind.
        read_run: Reads that run.

    Returns:
        The reason, with the blocker's status when its row still exists.
    """
    try:
        status = reported_status(str(read_run(ahead).get("status", "")))
    except service.RunNotFoundError:
        return RunWaitingOn(
            kind="run",
            run_id=ahead,
            reason=f"Queued behind {ahead}, which no longer exists; the queue should move on its next ending.",
        )
    known: RunStatus | None = status if _is_status(status) else None
    return RunWaitingOn(kind="run", run_id=ahead, run_status=known, reason=f"Queued behind {ahead}, which is {status}.")


__all__ = ["RunReader", "waiting_on"]
