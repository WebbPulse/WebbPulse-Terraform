"""Run triggers: an upstream workspace's apply queueing a run on a downstream workspace.

A trigger lives on its upstream workspace's row, in the `run_triggers` map keyed by
trigger id, so the workspaces domain writes it with the grant it already holds and
the runs domain reads it with the read it already has. Both domains read the map
through `workspace_triggers`, and the runs domain decides whether an apply fires a
trigger through `output_digests` and `changed_outputs`, which compare digests so no
output value, sensitive or not, is ever held beside another or logged.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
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


def output_digests(outputs: object) -> dict[str, str]:
    """A digest of each output in a state's `outputs` block, by name.

    The digest covers the value and the type, serialized canonically, so the same
    output reads the same whatever order its keys were written in.

    Args:
        outputs: A state document's `outputs` mapping.

    Returns:
        The SHA-256 hex digest of each output, by output name. Anything not a mapping reads as no outputs.
    """
    if not isinstance(outputs, Mapping):
        return {}
    digests: dict[str, str] = {}
    for name, entry in outputs.items():
        if not isinstance(entry, Mapping):
            continue
        canonical = json.dumps(
            {"type": entry.get("type"), "value": entry.get("value")},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        digests[str(name)] = hashlib.sha256(canonical.encode()).hexdigest()
    return digests


def changed_outputs(
    previous: Mapping[str, str], current: Mapping[str, str], watched: Sequence[str] | None
) -> list[str]:
    """The watched outputs whose digest differs between two states.

    An output added or removed counts as changed.

    Args:
        previous: The digests of the state before the apply.
        current: The digests of the state the apply wrote.
        watched: The names to compare, or `None` to compare every output either state holds.

    Returns:
        The changed names, sorted.
    """
    names = set(watched) if watched is not None else set(previous) | set(current)
    return sorted(name for name in names if previous.get(name) != current.get(name))


__all__ = [
    "MAX_RUN_TRIGGERS_PER_WORKSPACE",
    "MAX_WATCHED_OUTPUTS",
    "OUTPUT_NAME_PATTERN",
    "RUN_TRIGGERS_ATTRIBUTE",
    "RUN_TRIGGER_ID_PREFIX",
    "StoredRunTrigger",
    "changed_outputs",
    "output_digests",
    "workspace_triggers",
]
