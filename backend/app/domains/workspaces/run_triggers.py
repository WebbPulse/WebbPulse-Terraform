"""Run trigger storage: creating, reading, editing and deleting a workspace's outbound triggers.

A trigger is written into its upstream workspace's `run_triggers` map, never into a
table of its own, so this domain needs no grant it does not already hold. Every
write is conditional on the map as it was read, so a concurrent create cannot push
a workspace past its cap or replace another trigger.

A trigger is refused when it would close a cycle: following downstream edges from
the new downstream must never lead back to the upstream. Two creates racing in
opposite directions can each pass that check before either lands; the runs domain
still never queues more than one waiting run per downstream, so such a loop is
bounded by its applies rather than unbounded.
"""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING, Any, Final

from boto3.dynamodb.conditions import Attr
from webbpulse.dynamodb import ConditionFailed, new_ulid, now_iso

from app.common.composition.settings import Settings, get_settings
from app.common.db import repositories
from app.common.workspaces.reads import WorkspaceNotFoundError, get_workspace
from app.common.workspaces.run_triggers import (
    MAX_RUN_TRIGGERS_PER_WORKSPACE,
    RUN_TRIGGER_ID_PREFIX,
    RUN_TRIGGERS_ATTRIBUTE,
    StoredRunTrigger,
    workspace_triggers,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

WRITE_ATTEMPTS: Final = 3
"""How many times a create re-reads the upstream row after losing a race to another write."""


class RunTriggerNotFoundError(Exception):
    """No trigger with this id on this upstream workspace."""


class InvalidRunTriggerError(ValueError):
    """The trigger names a downstream it cannot run on."""


class RunTriggerCycleError(InvalidRunTriggerError):
    """The trigger would let an apply lead, through other triggers, back to its own workspace."""


class DuplicateRunTriggerError(Exception):
    """The upstream already triggers this downstream."""


class TooManyRunTriggersError(Exception):
    """The upstream already holds `MAX_RUN_TRIGGERS_PER_WORKSPACE` triggers."""


class RunTriggerConflictError(Exception):
    """Other writes to the upstream kept winning, so the create was not written."""


def list_run_triggers(workspace_id: str, *, settings: Settings | None = None) -> list[StoredRunTrigger]:
    """Every trigger the workspace fires as upstream, ordered by trigger id.

    Raises:
        WorkspaceNotFoundError: No such workspace.
    """
    resolved = settings or get_settings()
    return workspace_triggers(get_workspace(workspace_id, settings=resolved, consistent=True))


def get_run_trigger(workspace_id: str, trigger_id: str, *, settings: Settings | None = None) -> StoredRunTrigger:
    """One trigger of the workspace.

    Raises:
        WorkspaceNotFoundError: No such workspace.
        RunTriggerNotFoundError: The workspace holds no trigger with this id.
    """
    for trigger in list_run_triggers(workspace_id, settings=settings):
        if trigger["trigger_id"] == trigger_id:
            return trigger
    raise RunTriggerNotFoundError(trigger_id)


def cycle_path(upstream_id: str, downstream_id: str, *, settings: Settings | None = None) -> list[str] | None:
    """The workspaces an edge from `upstream_id` to `downstream_id` would loop through, or `None`.

    Walks the existing triggers breadth first from the downstream. A workspace that
    no longer exists ends its branch.

    Args:
        upstream_id: The workspace the new trigger fires from.
        downstream_id: The workspace it would queue runs on.
        settings: Overrides the resolved settings.

    Returns:
        The loop as workspace ids, starting and ending at `upstream_id`, or `None` when there is none.
    """
    resolved = settings or get_settings()
    if upstream_id == downstream_id:
        return [upstream_id, upstream_id]
    parents: dict[str, str] = {downstream_id: upstream_id}
    pending: deque[str] = deque([downstream_id])
    while pending:
        current = pending.popleft()
        try:
            workspace = get_workspace(current, settings=resolved, consistent=True)
        except WorkspaceNotFoundError:
            continue
        for trigger in workspace_triggers(workspace):
            following = trigger["downstream_workspace_id"]
            if following == upstream_id:
                chain = [current]
                while chain[-1] != downstream_id:
                    chain.append(parents[chain[-1]])
                return [upstream_id, *reversed(chain), upstream_id]
            if following not in parents:
                parents[following] = current
                pending.append(following)
    return None


def _check_downstream(upstream_id: str, downstream_id: str, *, settings: Settings) -> None:
    """Refuse a downstream that cannot take a triggered run, or that closes a cycle.

    Raises:
        InvalidRunTriggerError: The downstream is missing or has no repository and tracked branch.
        RunTriggerCycleError: The trigger would loop back to its upstream.
    """
    if upstream_id == downstream_id:
        msg = "A workspace cannot trigger itself."
        raise RunTriggerCycleError(msg)
    try:
        downstream = get_workspace(downstream_id, settings=settings)
    except WorkspaceNotFoundError as error:
        msg = f"No workspace {downstream_id} to trigger."
        raise InvalidRunTriggerError(msg) from error
    if not downstream.get("vcs_repo") or not downstream.get("tracked_branch"):
        msg = (
            f"Workspace {downstream_id} has no repository and tracked branch, "
            "so a triggered run would have no commit to plan."
        )
        raise InvalidRunTriggerError(msg)
    path = cycle_path(upstream_id, downstream_id, settings=settings)
    if path is not None:
        msg = "That trigger would create a cycle: " + " -> ".join(path) + "."
        raise RunTriggerCycleError(msg)


def _entry(downstream_id: str, watched_outputs: Sequence[str] | None, timestamp: str) -> dict[str, Any]:
    """The stored map entry of a new trigger."""
    entry: dict[str, Any] = {"downstream_workspace_id": downstream_id, "created_at": timestamp}
    if watched_outputs is not None:
        entry["watched_outputs"] = sorted(set(watched_outputs))
    return entry


def _write_new(upstream_id: str, trigger_id: str, entry: dict[str, Any], *, has_map: bool, settings: Settings) -> None:
    """Add one trigger to the upstream row, conditional on the map being as it was read.

    Raises:
        ConditionFailed: The map changed, or the cap was reached, since it was read.
    """
    table = repositories.workspaces(settings)
    key = {"workspace_id": upstream_id}
    if not has_map:
        table.update(
            key,
            update_expression="SET #triggers = :triggers",
            expression_names={"#triggers": RUN_TRIGGERS_ATTRIBUTE},
            expression_values={":triggers": {trigger_id: entry}},
            condition=Attr("workspace_id").exists() & Attr(RUN_TRIGGERS_ATTRIBUTE).not_exists(),
        )
        return
    table.update(
        key,
        update_expression="SET #triggers.#trigger = :entry",
        expression_names={"#triggers": RUN_TRIGGERS_ATTRIBUTE, "#trigger": trigger_id},
        expression_values={":entry": entry},
        condition=Attr("workspace_id").exists()
        & Attr(RUN_TRIGGERS_ATTRIBUTE).size().lt(MAX_RUN_TRIGGERS_PER_WORKSPACE),
    )


def create_run_trigger(
    upstream_id: str,
    downstream_id: str,
    watched_outputs: Sequence[str] | None,
    *,
    settings: Settings | None = None,
) -> StoredRunTrigger:
    """Make `upstream_id`'s applies queue runs on `downstream_id`.

    Args:
        upstream_id: The workspace whose apply fires the trigger.
        downstream_id: The workspace a fired trigger queues a run on.
        watched_outputs: The upstream outputs whose change fires it, or `None` for any output.
        settings: Overrides the resolved settings.

    Returns:
        The stored trigger.

    Raises:
        WorkspaceNotFoundError: No such upstream workspace.
        InvalidRunTriggerError: The downstream is missing or cannot take a triggered run.
        RunTriggerCycleError: The trigger would loop back to its upstream.
        DuplicateRunTriggerError: The upstream already triggers this downstream.
        TooManyRunTriggersError: The upstream is at its cap.
        RunTriggerConflictError: Concurrent writes kept changing the upstream row.
    """
    resolved = settings or get_settings()
    _check_downstream(upstream_id, downstream_id, settings=resolved)
    trigger_id = f"{RUN_TRIGGER_ID_PREFIX}{new_ulid()}"
    entry = _entry(downstream_id, watched_outputs, now_iso())
    for _attempt in range(WRITE_ATTEMPTS):
        upstream = get_workspace(upstream_id, settings=resolved, consistent=True)
        existing = workspace_triggers(upstream)
        if any(trigger["downstream_workspace_id"] == downstream_id for trigger in existing):
            raise DuplicateRunTriggerError(downstream_id)
        if len(existing) >= MAX_RUN_TRIGGERS_PER_WORKSPACE:
            raise TooManyRunTriggersError(upstream_id)
        try:
            _write_new(
                upstream_id,
                trigger_id,
                entry,
                has_map=RUN_TRIGGERS_ATTRIBUTE in upstream,
                settings=resolved,
            )
        except ConditionFailed:
            continue
        return get_run_trigger(upstream_id, trigger_id, settings=resolved)
    raise RunTriggerConflictError(upstream_id)


def update_run_trigger(
    upstream_id: str,
    trigger_id: str,
    watched_outputs: Sequence[str] | None,
    *,
    settings: Settings | None = None,
) -> StoredRunTrigger:
    """Replace a trigger's watched outputs; `None` makes it fire on any output.

    Raises:
        WorkspaceNotFoundError: No such upstream workspace.
        RunTriggerNotFoundError: The workspace holds no trigger with this id.
    """
    resolved = settings or get_settings()
    names = {"#triggers": RUN_TRIGGERS_ATTRIBUTE, "#trigger": trigger_id, "#watched": "watched_outputs"}
    values: dict[str, Any] = {":now": now_iso()}
    if watched_outputs is None:
        expression = "SET #triggers.#trigger.updated_at = :now REMOVE #triggers.#trigger.#watched"
    else:
        expression = "SET #triggers.#trigger.updated_at = :now, #triggers.#trigger.#watched = :watched"
        values[":watched"] = sorted(set(watched_outputs))
    try:
        repositories.workspaces(resolved).update(
            {"workspace_id": upstream_id},
            update_expression=expression,
            expression_names=names,
            expression_values=values,
            condition=Attr(f"{RUN_TRIGGERS_ATTRIBUTE}.{trigger_id}").exists(),
        )
    except ConditionFailed as error:
        get_workspace(upstream_id, settings=resolved)
        raise RunTriggerNotFoundError(trigger_id) from error
    return get_run_trigger(upstream_id, trigger_id, settings=resolved)


def delete_run_trigger(upstream_id: str, trigger_id: str, *, settings: Settings | None = None) -> None:
    """Delete one trigger. A run it already queued is left to finish.

    Raises:
        WorkspaceNotFoundError: No such upstream workspace.
        RunTriggerNotFoundError: The workspace holds no trigger with this id.
    """
    resolved = settings or get_settings()
    try:
        repositories.workspaces(resolved).update(
            {"workspace_id": upstream_id},
            update_expression="REMOVE #triggers.#trigger",
            expression_names={"#triggers": RUN_TRIGGERS_ATTRIBUTE, "#trigger": trigger_id},
            condition=Attr(f"{RUN_TRIGGERS_ATTRIBUTE}.{trigger_id}").exists(),
        )
    except ConditionFailed as error:
        get_workspace(upstream_id, settings=resolved)
        raise RunTriggerNotFoundError(trigger_id) from error


__all__ = [
    "DuplicateRunTriggerError",
    "InvalidRunTriggerError",
    "RunTriggerConflictError",
    "RunTriggerCycleError",
    "RunTriggerNotFoundError",
    "TooManyRunTriggersError",
    "create_run_trigger",
    "cycle_path",
    "delete_run_trigger",
    "get_run_trigger",
    "list_run_triggers",
    "update_run_trigger",
]
