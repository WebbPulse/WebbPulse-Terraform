"""Only code that reached a workspace's tracked branch may apply, over both APIs (TF-275).

A configuration version that is speculative, came from a pull request, or came from a
push to any other branch can only be planned. A run that could apply on one is a 422
carrying `CONFIG_VERSION_PLAN_ONLY` from `service.create_run`, which v1 and v2 share, and
nothing is written. These are the regression cases for the run that would have
auto-applied pull request #121's configuration version to a production workspace.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.common.composition.settings import get_settings
from app.common.db import repositories
from app.domains.runs import service as runs_service
from tests.conftest import WORKSPACE_PAYLOAD

V1_RUNS = "/api/v1/runs"
V2 = "/api/v2"
JSON_API = "application/vnd.api+json"
REPO = "WebbPulse/WebbPulse-Platform"


@pytest.fixture
def vcs_workspace(auth_client) -> dict[str, Any]:
    """An auto-apply workspace bound to a repository, tracking `main`."""
    payload = {**WORKSPACE_PAYLOAD, "name": "platform", "vcs_repo": REPO, "tracked_branch": "main", "auto_apply": True}
    response = auth_client.post("/api/v1/workspaces", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _config_version(
    workspace_id: str,
    suffix: str,
    *,
    source: str = "vcs",
    branch: str | None = None,
    pr_number: int | None = None,
    speculative: bool | None = None,
) -> str:
    """Store an uploaded config version row the way ingest or an upload leaves it, and return its id."""
    config_version_id = f"cv-01M9F5FQWF4RREEHBPSTYANH{suffix}"
    item: dict[str, Any] = {
        "config_version_id": config_version_id,
        "workspace_id": workspace_id,
        "key": f"workspaces/{workspace_id}/configs/{config_version_id}.tar.gz",
        "status": "uploaded",
        "size_bytes": 1024,
        "source": source,
        "created_at": "2026-12-10T05:00:00+00:00",
    }
    if source != "api":
        item["vcs"] = {
            "repo": REPO,
            "sha": "a" * 40,
            "branch": branch,
            "pr_number": pr_number,
        }
    if speculative is not None:
        item["speculative"] = speculative
    repositories.config_versions(get_settings()).put(item)
    return config_version_id


def _v1(client, workspace_id: str, config_version_id: str, *, plan_only: bool):
    """POST a v1 run."""
    return client.post(
        V1_RUNS,
        json={
            "workspace_id": workspace_id,
            "config_version_id": config_version_id,
            "plan_only": plan_only,
            "message": "TF-275",
        },
    )


def _v2(client, workspace_id: str, config_version_id: str, **attributes: Any):
    """POST a v2 run the way go-tfe does."""
    body = {
        "data": {
            "type": "runs",
            "attributes": attributes,
            "relationships": {
                "workspace": {"data": {"type": "workspaces", "id": workspace_id}},
                "configuration-version": {"data": {"type": "configuration-versions", "id": config_version_id}},
            },
        }
    }
    return client.post(f"{V2}/runs", content=json.dumps(body), headers={"Content-Type": JSON_API})


def _refused_v1(response) -> str:
    """Assert a v1 refusal for a plan only config version and return its message."""
    assert response.status_code == 422, response.text
    detail = response.json()
    assert detail["error_code"] == runs_service.CONFIG_VERSION_PLAN_ONLY_CODE
    return str(detail["message"])


def _refused_v2(response) -> str:
    """Assert a v2 JSON:API refusal for a plan only config version and return its detail."""
    assert response.status_code == 422, response.text
    [error] = response.json()["errors"]
    assert error["status"] == "422"
    assert error["code"] == runs_service.CONFIG_VERSION_PLAN_ONLY_CODE
    return str(error["detail"])


def _runs_on(workspace_id: str) -> list[dict[str, Any]]:
    """Every run stored on a workspace."""
    return runs_service.list_runs(workspace_id)


def test_v2_refuses_an_auto_apply_run_on_a_pull_request_config_version(auth_client, vcs_workspace, state_machine):
    """The incident: an auto-applying run on PR #121's configuration version is refused and nothing is stored."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "D3", pr_number=121)

    response = _v2(auth_client, workspace_id, config_version_id, **{"auto-apply": True, "plan-only": False})

    assert "pull request #121" in _refused_v2(response)
    assert _runs_on(workspace_id) == []


def test_v1_refuses_an_apply_capable_run_on_a_pull_request_config_version(auth_client, vcs_workspace, state_machine):
    """v1 takes `plan_only` from the body, and `false` on a pull request's version is refused."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "D3", pr_number=121)

    assert "pull request #121" in _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    assert _runs_on(workspace_id) == []


def test_both_apis_still_plan_a_pull_request_config_version(auth_client, vcs_workspace, state_machine):
    """A plan only run on a pull request's version is what a PR plan is, and it is still allowed."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "D3", pr_number=121)

    v1 = _v1(auth_client, workspace_id, config_version_id, plan_only=True)
    v2 = _v2(auth_client, workspace_id, config_version_id, **{"plan-only": True})

    assert v1.status_code == 201, v1.text
    assert v1.json()["plan_only"] is True
    assert v2.status_code == 201, v2.text
    assert v2.json()["data"]["attributes"]["plan-only"] is True
    assert all(run["auto_apply"] is False for run in _runs_on(workspace_id))


def test_v1_refuses_an_apply_capable_run_on_a_speculative_config_version(auth_client, workspace, state_machine):
    """A speculative version can only be planned, even on a workspace with no repository."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "S1", source="api", speculative=True)

    assert "speculative" in _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    assert _runs_on(workspace_id) == []


def test_v2_runs_a_speculative_config_version_plan_only(auth_client, workspace, state_machine):
    """v2 already makes a speculative version's run plan only, so the CLI's `terraform plan` is unchanged."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "S1", source="api", speculative=True)

    response = _v2(auth_client, workspace_id, config_version_id, **{"plan-only": False})

    assert response.status_code == 201, response.text
    assert response.json()["data"]["attributes"]["plan-only"] is True


@pytest.mark.parametrize("branch", ["feature/unmerged", "staging", None])
def test_both_apis_refuse_an_apply_capable_run_on_an_untracked_branch(
    auth_client, vcs_workspace, state_machine, branch
):
    """A push to any branch but the tracked one, or a VCS version naming no branch, only plans."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "B1", branch=branch)

    v1 = _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    v2 = _refused_v2(_v2(auth_client, workspace_id, config_version_id, **{"auto-apply": True}))

    assert "tracked branch main" in v1
    assert "tracked branch main" in v2
    assert _runs_on(workspace_id) == []


def test_both_apis_apply_a_push_to_the_tracked_branch(auth_client, vcs_workspace, state_machine):
    """A configuration version from the tracked branch is merged code, so it may apply over either API."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "M1", branch="main", speculative=False)

    v1 = _v1(auth_client, workspace_id, config_version_id, plan_only=False)
    assert v1.status_code == 201, v1.text
    assert v1.json()["plan_only"] is False
    runs_service.cancel_run(v1.json()["run_id"])
    v2 = _v2(auth_client, workspace_id, config_version_id, **{"auto-apply": True})
    assert v2.status_code == 201, v2.text
    assert v2.json()["data"]["attributes"]["plan-only"] is False


def test_a_role_check_on_a_pull_request_config_version_is_plan_only_and_allowed(vcs_workspace, state_machine):
    """A run role check is always plan only, so the refusal never reaches it."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "D3", pr_number=121)
    repositories.workspaces(get_settings()).update(
        {"workspace_id": workspace_id},
        update_expression="SET pending_run_role_arn = :r",
        expression_values={":r": WORKSPACE_PAYLOAD["run_role_arn"]},
    )

    run = runs_service.create_run(
        {"workspace_id": workspace_id, "config_version_id": config_version_id, "run_role_check": True},
        actor=None,
    )

    assert run["plan_only"] is True


@pytest.mark.parametrize(
    ("config_version", "workspace", "refused"),
    [
        ({"source": "api"}, {}, False),
        ({}, {"tracked_branch": "main"}, False),
        ({"source": "api", "speculative": True}, {}, True),
        ({"source": "vcs", "vcs": {"branch": "main"}}, {"tracked_branch": "main"}, False),
        ({"source": "vcs_push", "vcs": {"branch": "main"}}, {"tracked_branch": "main"}, False),
        ({"source": "vcs", "vcs": {"branch": "main", "pr_number": 7}}, {"tracked_branch": "main"}, True),
        ({"source": "vcs_pr", "vcs": {"pr_number": 7}}, {"tracked_branch": "main"}, True),
        ({"source": "vcs", "vcs": {"branch": "dev"}}, {"tracked_branch": "main"}, True),
        ({"source": "vcs", "vcs": {"branch": "main"}}, {}, True),
        ({"source": "vcs"}, {"tracked_branch": "main"}, True),
    ],
)
def test_apply_refusal(config_version: dict[str, Any], workspace: dict[str, Any], refused: bool) -> None:
    """Which config versions an apply-capable run may name."""
    assert (runs_service.apply_refusal(config_version, workspace) is not None) is refused
