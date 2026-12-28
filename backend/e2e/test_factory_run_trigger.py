"""A factory run manages a run trigger through the published provider, end to end on staging.

A run's API token never holds `runs:write`, so the control plane lets a run token holding
the live factory grant create and update run triggers instead. Only a real apply proves
that path: the token comes from the control plane, the runner hands it to Terraform, and
the provider sends the calls. This case grants a throwaway workspace the factory scopes,
then creates, updates and destroys one trigger between two other throwaway workspaces,
reading the trigger back through the API after each apply.

The upstream never runs, so the trigger never fires. The downstream needs a repository to
be a valid target, and watches a random directory no commit touches.

A missing repository or App fails the case rather than skipping it, since a skip here
would read as proof. The case runs on staging alone, because the provider release its
configuration pins is signed with the staging registry's key.
"""

from __future__ import annotations

import io
import json
import os
import secrets
import tarfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from test_product_flows import (
    APPLY_SUCCESS,
    APPLY_TERMINAL,
    APPLY_TIMEOUT_SECONDS,
    PLAN_TERMINAL,
    PLAN_TIMEOUT_SECONDS,
    _create_run,
    _describe,
    _require_status,
    _wait_for,
)
from test_vcs_connect import _repository

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [
    pytest.mark.e2e_writes,
    pytest.mark.skipif(
        os.environ.get("E2E_ENVIRONMENT", "").strip().lower() != "staging",
        reason="the pinned provider release is signed with the staging key",
    ),
]

CONFIGURATION = Path(__file__).resolve().parent / "factory_run_trigger"
FILES = ("main.tf", ".terraform.lock.hcl")

FACTORY_SCOPES = ("workspaces:read", "workspaces:write", "workspaces:factory")
"""The least grant that manages triggers on other workspaces: no variable or registry scope."""

FIRST_OUTPUTS = ("network_id",)
SECOND_OUTPUTS = ("network_id", "subnet_ids")


def _tarball() -> bytes:
    """The configuration and its lock file as a gzipped tar, built in memory."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in FILES:
            archive.add(CONFIGURATION / name, arcname=name)
    return buffer.getvalue()


def _upload(api: Any, workspace_id: str) -> str:
    """Create a config version, PUT the configuration to it and return the config version id."""
    payload = _tarball()
    response = api.post(f"/api/v1/workspaces/{workspace_id}/config-versions", json={"size_bytes": len(payload)})
    assert response.status_code in (200, 201), response.text[:400]
    body = response.json()
    put = httpx.put(body["upload_url"], content=payload, headers=body["headers"], timeout=60)
    assert put.status_code in (200, 204), f"the presigned PUT answered {put.status_code}: {put.text[:400]}"
    return str(body["config_version"]["config_version_id"])


def _connect_repository(api: Any, workspace_id: str) -> None:
    """Give the downstream the repository and tracked branch a trigger's target needs."""
    response = api.patch(
        f"/api/v1/workspaces/{workspace_id}",
        json={
            "vcs_repo": _repository(),
            "working_directory": f"e2e/{secrets.token_hex(4)}",
            "speculative_plans": False,
        },
    )
    assert response.status_code == 200, response.text[:400]
    assert response.json()["tracked_branch"], "connecting the repository set no tracked branch"


def _grant_factory(step_up_again: Callable[[], Any], workspace_id: str) -> None:
    """Grant the workspace's runs the factory scopes, which takes an admin's fresh step-up."""
    response = step_up_again().patch(
        f"/api/v1/workspaces/{workspace_id}", json={"run_api_token_scopes": list(FACTORY_SCOPES)}
    )
    assert response.status_code == 200, response.text[:400]
    assert set(response.json()["run_api_token_scopes"]) == set(FACTORY_SCOPES)


def _set_variable(api: Any, workspace_id: str, key: str, value: str, *, hcl: bool = False) -> None:
    """Set one Terraform variable, parsed as an HCL expression when `hcl`."""
    response = api.put(
        f"/api/v1/workspaces/{workspace_id}/variables/{key}",
        json={"value": value, "category": "terraform", "sensitive": False, "hcl": hcl},
    )
    assert response.status_code in (200, 201), response.text[:400]


def _triggers(api: Any, upstream_id: str) -> list[dict[str, Any]]:
    """Every trigger the upstream holds, read through the API."""
    response = api.get(f"/api/v1/workspaces/{upstream_id}/run-triggers")
    assert response.status_code == 200, response.text[:400]
    return [dict(item) for item in response.json()["items"]]


def _only_trigger(api: Any, upstream_id: str, downstream_id: str, watched_outputs: tuple[str, ...]) -> str:
    """Fail unless the upstream holds exactly the expected trigger, returning its id."""
    triggers = _triggers(api, upstream_id)
    assert len(triggers) == 1, f"expected one trigger, found {triggers}"
    assert triggers[0]["downstream_workspace_id"] == downstream_id
    assert set(triggers[0]["watched_outputs"] or ()) == set(watched_outputs)
    return str(triggers[0]["trigger_id"])


def _apply(
    api: Any, step_up_again: Callable[[], Any], workspace_id: str, config_version_id: str, *, is_destroy: bool = False
) -> dict[str, Any]:
    """Plan, confirm and apply one run, returning it once applied."""
    run_id = _create_run(api, workspace_id, config_version_id, plan_only=False, is_destroy=is_destroy)
    planned = _wait_for(api, run_id, PLAN_TERMINAL, PLAN_TIMEOUT_SECONDS)
    _require_status(planned, ("planned", "awaiting_confirmation"), "plan")
    confirmed = step_up_again().post(f"/api/v1/runs/{run_id}/confirm")
    assert confirmed.status_code in (200, 202), confirmed.text[:400]
    applied = _wait_for(api, run_id, APPLY_TERMINAL, APPLY_TIMEOUT_SECONDS)
    return _require_status(applied, APPLY_SUCCESS, "apply")


def _require_changes(run: dict[str, Any], *, add: int = 0, change: int = 0, destroy: int = 0) -> None:
    """Fail unless the run's plan held exactly these resource counts."""
    changes = run.get("changes") or {}
    found = tuple(changes.get(key, 0) for key in ("add", "change", "destroy"))
    assert found == (add, change, destroy), _describe(run)


def test_a_factory_run_creates_updates_and_deletes_a_run_trigger(
    api: Any,
    make_workspace: Callable[[], dict[str, Any]],
    step_up_again: Callable[[], Any],
    record_property: Callable[[str, object], None],
) -> None:
    """Three applies create one trigger, edit it in place and delete it, each seen through the API."""
    factory_id, upstream_id, downstream_id = (str(make_workspace()["workspace_id"]) for _ in range(3))
    _connect_repository(api, downstream_id)
    _grant_factory(step_up_again, factory_id)
    _set_variable(api, factory_id, "upstream_workspace_id", upstream_id)
    _set_variable(api, factory_id, "downstream_workspace_id", downstream_id)
    _set_variable(api, factory_id, "watched_outputs", json.dumps(FIRST_OUTPUTS), hcl=True)
    config_version_id = _upload(api, factory_id)

    def report(action: str, run: dict[str, Any]) -> None:
        """Print the run behind one action and keep its id in the JUnit results."""
        print(f"factory run trigger {action}: {_describe(run)}")  # noqa: T201
        record_property(f"{action}_run_id", str(run["run_id"]))

    created = _apply(api, step_up_again, factory_id, config_version_id)
    report("create", created)
    _require_changes(created, add=1)
    trigger_id = _only_trigger(api, upstream_id, downstream_id, FIRST_OUTPUTS)

    _set_variable(api, factory_id, "watched_outputs", json.dumps(SECOND_OUTPUTS), hcl=True)
    updated = _apply(api, step_up_again, factory_id, config_version_id)
    report("update", updated)
    _require_changes(updated, change=1)
    assert _only_trigger(api, upstream_id, downstream_id, SECOND_OUTPUTS) == trigger_id

    destroyed = _apply(api, step_up_again, factory_id, config_version_id, is_destroy=True)
    report("delete", destroyed)
    _require_changes(destroyed, destroy=1)
    assert _triggers(api, upstream_id) == []
