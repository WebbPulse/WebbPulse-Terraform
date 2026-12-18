"""Run triggers: an upstream workspace's apply queueing a run on a downstream workspace.

A trigger lives on its upstream workspace's row, in the `run_triggers` map keyed by
trigger id, so the workspaces domain writes it with the grant it already holds and
the runs domain reads it with the read it already has. Both domains read the map
through `workspace_triggers`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, TypedDict

RUN_TRIGGERS_ATTRIBUTE: Final = "run_triggers"
"""The workspace row attribute holding its outbound triggers, keyed by trigger id."""

RUN_TRIGGER_ID_PREFIX: Final = "rt-"

MAX_RUN_TRIGGERS_PER_WORKSPACE: Final = 20
"""How many downstream workspaces one upstream workspace may trigger."""

MAX_WATCHED_OUTPUTS: Final = 50
"""How many output names one trigger may watch."""

OUTPUT_NAME_PATTERN: Final = r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$"
"""A Terraform output name, which is an identifier."""


class StoredRunTrigger(TypedDict):
    """One trigger as both domains read it off its upstream workspace's row.

    Attributes:
        trigger_id: `rt-` and a ULID.
        upstream_workspace_id: The workspace whose apply fires the trigger.
        downstream_workspace_id: The workspace a fired trigger queues a run on.
        watched_outputs: The output names whose change fires it, or `None` for any output.
        created_at: When the trigger was created.
        updated_at: When its watched outputs last changed, or `None` if never.
    """

    trigger_id: str
    upstream_workspace_id: str
    downstream_workspace_id: str
    watched_outputs: list[str] | None
    created_at: str
    updated_at: str | None


def _watched(value: object) -> list[str] | None:
    """The stored watched outputs as a sorted list, or `None` when the trigger watches every output."""
    if not isinstance(value, list | set | tuple):
        return None
    names = sorted({str(name) for name in value})
    return names or None


def workspace_triggers(workspace: Mapping[str, object]) -> list[StoredRunTrigger]:
    """The triggers a workspace row carries as their upstream, ordered by trigger id.

    Args:
        workspace: The stored workspace row.

    Returns:
        Every well formed trigger on the row; an entry missing its downstream is skipped.
    """
    stored = workspace.get(RUN_TRIGGERS_ATTRIBUTE)
    if not isinstance(stored, Mapping):
        return []
    upstream = str(workspace.get("workspace_id", ""))
    triggers: list[StoredRunTrigger] = []
    for trigger_id, entry in sorted(stored.items(), key=lambda item: str(item[0])):
        if not isinstance(entry, Mapping):
            continue
        downstream = str(entry.get("downstream_workspace_id", "") or "")
        if not downstream:
            continue
        updated_at = entry.get("updated_at")
        triggers.append(
            {
                "trigger_id": str(trigger_id),
                "upstream_workspace_id": upstream,
                "downstream_workspace_id": downstream,
                "watched_outputs": _watched(entry.get("watched_outputs")),
                "created_at": str(entry.get("created_at", "")),
                "updated_at": str(updated_at) if updated_at else None,
            }
        )
    return triggers
