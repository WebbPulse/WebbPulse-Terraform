"""The worker alias lists in the deploy and e2e workflows match the aliases the handler routes.

Deploy Backend moves every listed alias to the new version, and shared e2e's
live-alias check compares every listed alias with `$LATEST`. Both lists are kept
by hand, so a routed alias missing from either would be deployed stale or checked
by nobody. `live` is in both lists without being routed: it is the default alias
every worker version is published behind, not an event source.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Final, cast

import pytest
import yaml

from app.worker import handler as worker

WORKFLOWS: Final[Path] = Path(__file__).resolve().parents[3] / ".github" / "workflows"
UNROUTED_ALIASES: Final[frozenset[str]] = frozenset({"live"})
WORKER_TARGETS: Final[re.Pattern[str]] = re.compile(r'\(\$prefix \+ "-worker"\):\s*(\[[^\]]*\])')
ENVIRONMENTS: Final[dict[str, str]] = {"staging": "staging", "production": "prod"}


def expected_worker_aliases() -> set[str]:
    """The aliases every worker alias list should name.

    Returns:
        The handler's routed aliases plus the unrouted default alias.
    """
    return set(worker.ROUTES) | UNROUTED_ALIASES


def deploy_worker_aliases() -> list[str]:
    """The worker aliases Deploy Backend moves on each deploy.

    Returns:
        The worker entry of the jq object the zip-gate step builds.

    Raises:
        AssertionError: The workflow has no single worker entry to read.
    """
    text = (WORKFLOWS / "deploy-backend.yml").read_text(encoding="utf-8")
    matches = WORKER_TARGETS.findall(text)
    assert len(matches) == 1, "deploy-backend.yml should build exactly one worker alias list"
    return cast("list[str]", json.loads(matches[0]))


def e2e_live_alias_targets(job: str) -> dict[str, list[str]]:
    """The live-alias targets one e2e job passes to the shared workflow.

    Args:
        job: The caller job's id, `staging` or `production`.

    Returns:
        The decoded `live-alias-targets` input.
    """
    workflow = cast("dict[str, object]", yaml.safe_load((WORKFLOWS / "e2e.yml").read_text(encoding="utf-8")))
    jobs = cast("dict[str, dict[str, dict[str, str]]]", workflow["jobs"])
    return cast("dict[str, list[str]]", json.loads(jobs[job]["with"]["live-alias-targets"]))


def test_deploy_backend_moves_every_routed_worker_alias() -> None:
    """Deploy Backend's worker list is exactly the routed aliases plus `live`."""
    aliases = deploy_worker_aliases()

    assert len(aliases) == len(set(aliases))
    assert set(aliases) == expected_worker_aliases()


@pytest.mark.parametrize(("job", "slug"), ENVIRONMENTS.items())
def test_e2e_checks_every_routed_worker_alias(job: str, slug: str) -> None:
    """Each e2e caller checks the API's `live` and the same worker aliases Deploy Backend moves.

    Args:
        job: The caller job's id.
        slug: The environment's function name segment.
    """
    targets = e2e_live_alias_targets(job)
    worker_aliases = targets[f"webbpulse-terraform-{slug}-worker"]

    assert set(targets) == {f"webbpulse-terraform-{slug}-api", f"webbpulse-terraform-{slug}-worker"}
    assert targets[f"webbpulse-terraform-{slug}-api"] == ["live"]
    assert len(worker_aliases) == len(set(worker_aliases))
    assert set(worker_aliases) == expected_worker_aliases()
    assert worker_aliases == deploy_worker_aliases()
