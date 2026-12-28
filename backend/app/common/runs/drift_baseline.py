"""The applied run a drift check compares the world with.

A check plans the configuration the workspace last applied, so what it reports is
drift from that apply and never a commit nobody applied yet. The artifacts bucket
expires configurations, so a workspace that has not applied for longer than that has
nothing left to check against.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from boto3.dynamodb.conditions import Attr, Key
from webbpulse.pagination import iter_all

from app.common.db import repositories
from app.common.db.tables import RUNS_BY_WORKSPACE_INDEX
from app.common.workspaces.reads import (
    ConfigVersionNotFoundError,
    config_key,
    config_object_exists,
    get_config_version,
)

if TYPE_CHECKING:
    from app.common.composition.settings import Settings
    from app.common.workspaces.drift import BlockedReason


def newest_applied_run(workspace_id: str, *, settings: Settings) -> dict[str, Any] | None:
    """The workspace's most recently created run that applied, or `None` when none has."""
    runs = iter_all(
        repositories.runs(settings).query_pages(
            Key("workspace_id").eq(workspace_id),
            index_name=RUNS_BY_WORKSPACE_INDEX,
            filter_expression=Attr("status").eq("applied"),
            ascending=False,
        ),
        reason="lookup-without-index",
    )
    return next(runs, None)


def baseline(workspace_id: str, *, settings: Settings) -> tuple[dict[str, Any] | None, BlockedReason | None]:
    """The run to check the workspace against, or why there is none.

    Args:
        workspace_id: The workspace to check.
        settings: The environment's settings.

    Returns:
        The newest applied run with no reason, or `None` with the reason.
    """
    run = newest_applied_run(workspace_id, settings=settings)
    if run is None:
        return None, "no_applied_run"
    if run.get("is_destroy"):
        return None, "destroyed"
    config_version_id = str(run["config_version_id"])
    try:
        version = get_config_version(workspace_id, config_version_id, settings=settings)
    except ConfigVersionNotFoundError:
        return None, "configuration_expired"
    if str(version.get("status", "")) != "uploaded" or not config_object_exists(
        config_key(workspace_id, config_version_id), settings=settings
    ):
        return None, "configuration_expired"
    return run, None


__all__ = ["baseline", "newest_applied_run"]
