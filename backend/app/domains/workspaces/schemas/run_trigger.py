"""Request and response models for run triggers between workspaces."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.common.workspaces.run_triggers import MAX_WATCHED_OUTPUTS, OUTPUT_NAME_PATTERN

from .workspace import WorkspaceIdValue

OutputName = Annotated[str, StringConstraints(pattern=OUTPUT_NAME_PATTERN)]
"""A Terraform output name."""

WatchedOutputs = Annotated[list[OutputName], Field(min_length=1, max_length=MAX_WATCHED_OUTPUTS)]
"""The output names whose change fires a trigger. At least one; `null` instead means any output."""


class RunTriggerCreate(BaseModel):
    """A new trigger from the workspace in the path to `downstream_workspace_id`."""

    model_config = ConfigDict(extra="forbid")

    downstream_workspace_id: WorkspaceIdValue
    """The workspace a fired trigger queues a run on. It needs a repository and tracked branch."""
    watched_outputs: WatchedOutputs | None = None
    """The upstream outputs whose change fires the trigger. Absent or `null` fires on any output change."""


class RunTriggerUpdate(BaseModel):
    """A replacement of a trigger's watched outputs."""

    model_config = ConfigDict(extra="forbid")

    watched_outputs: WatchedOutputs | None
    """The new watched outputs. `null` fires on any output change."""


class RunTrigger(BaseModel):
    """A stored trigger."""

    trigger_id: str
    upstream_workspace_id: str
    """The workspace whose apply fires the trigger."""
    downstream_workspace_id: str
    """The workspace a fired trigger queues a run on."""
    watched_outputs: list[str] | None = None
    """The outputs whose change fires the trigger, or `null` for any output."""
    created_at: str
    updated_at: str | None = None


class RunTriggerList(BaseModel):
    """Every trigger a workspace fires as upstream."""

    items: list[RunTrigger]
