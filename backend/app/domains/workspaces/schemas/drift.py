"""Request and response models for a workspace's drift detection."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.common.workspaces.drift import (
    DEFAULT_INTERVAL_HOURS,
    MAX_INTERVAL_HOURS,
    MIN_INTERVAL_HOURS,
    BlockedReason,
)

IntervalHours = Annotated[int, Field(ge=MIN_INTERVAL_HOURS, le=MAX_INTERVAL_HOURS)]
"""The hours between two checks, from one hour to one week."""


class DriftDetectionUpdate(BaseModel):
    """A workspace's new drift detection setting."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool
    """Whether the workspace is checked on a schedule. Each check is one refresh-only plan."""
    interval_hours: IntervalHours = DEFAULT_INTERVAL_HOURS
    """The hours between checks."""


class DriftCheckResult(BaseModel):
    """How the workspace's last finished check ended."""

    run_id: str
    succeeded: bool
    drifted: bool
    """Whether resources had changed outside Terraform. A failed check keeps the earlier answer."""
    resources_drifted: int
    error: str | None
    checked_at: str


class DriftDetection(BaseModel):
    """A workspace's drift detection setting, its last check and what holds the next one back."""

    enabled: bool
    interval_hours: int
    run_id: str | None
    started_at: str | None
    result: DriftCheckResult | None
    blocked_reason: BlockedReason | None
    """Why no check would start now, or `null` when the next sweep starts one."""
