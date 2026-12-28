"""Only code that reached a workspace's tracked branch may apply, over both APIs (TF-275).

A configuration version that is speculative, came from a pull request, came from a
push to any other branch, or was uploaded to a workspace bound to a repository can
only be planned. A run that could apply on one is a 422
carrying `CONFIG_VERSION_PLAN_ONLY` from `service.create_run`, which v1 and v2 share, and
nothing is written. These are the regression cases for the run that would have
auto-applied pull request #121's configuration version to a production workspace.
"""

from __future__ import annotations

import json
from typing import Any

import boto3
import pytest

from app.common.composition.settings import get_settings
from app.common.db import repositories
from app.common.db.tables import CONFIG_VERSIONS, local_table_name
from app.domains.runs import service as runs_service
from app.domains.runs.consumers import confirmations
from app.domains.workspaces import service as workspaces_service
from scripts.backfill_config_version_source import backfill
from tests.conftest import ENVIRONMENT, REGION, WORKSPACE_PAYLOAD
from tests.domains.runs.aws_calls import recorded_operations, writes

V1_RUNS = "/api/v1/runs"
V2 = "/api/v2"
JSON_API = "application/vnd.api+json"
REPO = "WebbPulse/WebbPulse-Platform"
OTHER_REPO = "WebbPulse/WebbPulse-Organization"
TASK_TOKEN = "plan-only-confirm-task-token"  # noqa: S105


@pytest.fixture
def vcs_workspace(auth_client) -> dict[str, Any]:
    """An auto-apply workspace bound to a repository, tracking `main`."""
    payload = {**WORKSPACE_PAYLOAD, "name": "platform", "vcs_repo": REPO, "tracked_branch": "main", "auto_apply": True}
    response = auth_client.post("/api/v1/workspaces", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _config_version(  # noqa: PLR0913
    workspace_id: str,
    suffix: str,
    *,
    source: str = "vcs",
    branch: str | None = None,
    pr_number: int | None = None,
    speculative: bool | None = None,
    repo: str | None = REPO,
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
            "repo": repo,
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


@pytest.mark.usefixtures("state_machine")
def test_v2_refuses_an_auto_apply_run_on_a_pull_request_config_version(auth_client, vcs_workspace):
    """The incident: an auto-applying run on PR #121's configuration version is refused and nothing is stored."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "D3", pr_number=121)

    response = _v2(auth_client, workspace_id, config_version_id, **{"auto-apply": True, "plan-only": False})

    assert "pull request #121" in _refused_v2(response)
    assert _runs_on(workspace_id) == []


@pytest.mark.usefixtures("state_machine")
def test_v1_refuses_an_apply_capable_run_on_a_pull_request_config_version(auth_client, vcs_workspace):
    """v1 takes `plan_only` from the body, and `false` on a pull request's version is refused."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "D3", pr_number=121)

    assert "pull request #121" in _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    assert _runs_on(workspace_id) == []


@pytest.mark.usefixtures("state_machine")
def test_both_apis_still_plan_a_pull_request_config_version(auth_client, vcs_workspace):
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


@pytest.mark.usefixtures("state_machine")
def test_v1_refuses_an_apply_capable_run_on_a_speculative_config_version(auth_client, workspace):
    """A speculative version can only be planned, even on a workspace with no repository."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "S1", source="api", speculative=True)

    assert "speculative" in _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    assert _runs_on(workspace_id) == []


@pytest.mark.usefixtures("state_machine")
def test_v2_runs_a_speculative_config_version_plan_only(auth_client, workspace):
    """v2 already makes a speculative version's run plan only, so the CLI's `terraform plan` is unchanged."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "S1", source="api", speculative=True)

    response = _v2(auth_client, workspace_id, config_version_id, **{"plan-only": False})

    assert response.status_code == 201, response.text
    assert response.json()["data"]["attributes"]["plan-only"] is True


@pytest.mark.usefixtures("state_machine")
@pytest.mark.parametrize("branch", ["feature/unmerged", "staging", None])
def test_both_apis_refuse_an_apply_capable_run_on_an_untracked_branch(auth_client, vcs_workspace, branch):
    """A push to any branch but the tracked one, or a VCS version naming no branch, only plans."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "B1", branch=branch)

    v1 = _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    v2 = _refused_v2(_v2(auth_client, workspace_id, config_version_id, **{"auto-apply": True}))

    assert "tracked branch main" in v1
    assert "tracked branch main" in v2
    assert _runs_on(workspace_id) == []


@pytest.mark.usefixtures("state_machine")
def test_both_apis_apply_a_push_to_the_tracked_branch(auth_client, vcs_workspace):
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


@pytest.mark.usefixtures("state_machine")
def test_both_apis_refuse_to_apply_a_pull_request_version_missing_its_number(auth_client, vcs_workspace):
    """A `vcs_pr` row is refused on its source alone, even without `speculative` or a pull request number."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "R1", source="vcs_pr", branch="main", speculative=False)

    v1 = _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    v2 = _refused_v2(_v2(auth_client, workspace_id, config_version_id, **{"auto-apply": True}))

    assert "pull request" in v1
    assert "pull request" in v2
    assert _runs_on(workspace_id) == []


@pytest.mark.usefixtures("state_machine")
def test_both_apis_refuse_to_apply_a_push_from_another_repository(auth_client, vcs_workspace):
    """A tracked branch push from a repository the workspace no longer binds only plans."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(
        workspace_id, "R2", source="vcs_push", branch="main", speculative=False, repo=OTHER_REPO
    )

    v1 = _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    v2 = _refused_v2(_v2(auth_client, workspace_id, config_version_id, **{"auto-apply": True}))

    assert f"repository {OTHER_REPO}" in v1
    assert f"repository {OTHER_REPO}" in v2
    assert _runs_on(workspace_id) == []


@pytest.mark.usefixtures("state_machine")
def test_both_apis_only_plan_a_push_that_records_no_repository(auth_client, vcs_workspace):
    """A tracked branch push with no recorded repository is refused an apply and may still plan."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(
        workspace_id, "R3", source="vcs_push", branch="main", speculative=False, repo=None
    )

    v1 = _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    v2 = _refused_v2(_v2(auth_client, workspace_id, config_version_id, **{"auto-apply": True}))

    assert "repository (unknown)" in v1
    assert "repository (unknown)" in v2
    assert _runs_on(workspace_id) == []

    planned = _v1(auth_client, workspace_id, config_version_id, plan_only=True)

    assert planned.status_code == 201, planned.text
    assert planned.json()["plan_only"] is True


@pytest.mark.usefixtures("state_machine")
def test_a_role_check_on_a_pull_request_config_version_is_plan_only_and_allowed(vcs_workspace):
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
        ({"source": "vcs", "vcs": {"branch": "main"}}, {"tracked_branch": "main"}, True),
        ({"source": "vcs_push", "vcs": {"branch": "main"}}, {"tracked_branch": "main"}, True),
        ({"source": "vcs", "vcs": {"branch": "main", "pr_number": 7}}, {"tracked_branch": "main"}, True),
        ({"source": "vcs_pr", "vcs": {"pr_number": 7}}, {"tracked_branch": "main"}, True),
        ({"source": "vcs", "vcs": {"branch": "dev"}}, {"tracked_branch": "main"}, True),
        ({"source": "vcs", "vcs": {"branch": "main"}}, {}, True),
        ({"source": "vcs"}, {"tracked_branch": "main"}, True),
        ({"source": "api"}, {"vcs_repo": REPO, "tracked_branch": "main"}, True),
        ({}, {"vcs_repo": REPO, "tracked_branch": "main"}, True),
        ({"source": "aws_connect"}, {"vcs_repo": REPO, "tracked_branch": "main"}, True),
        ({"source": "vcs", "vcs": {"branch": "main"}}, {"vcs_repo": REPO, "tracked_branch": "main"}, True),
        ({"source": "vcs_push", "vcs": {"branch": "main"}}, {"vcs_repo": REPO, "tracked_branch": "main"}, True),
        (
            {"source": "vcs_push", "vcs": {"branch": "main"}},
            {"vcs_repo": REPO, "vcs_repository_id": "1", "tracked_branch": "main"},
            True,
        ),
        (
            {"source": "vcs_push", "vcs": {"repository_id": "1", "branch": "main"}},
            {"vcs_repo": REPO, "tracked_branch": "main"},
            True,
        ),
        (
            {"source": "vcs_push", "vcs": {"repository_id": "1", "branch": "main"}},
            {"vcs_repo": REPO, "vcs_repository_id": "1", "tracked_branch": "main"},
            False,
        ),
        (
            {"source": "vcs_pr", "vcs": {"repo": REPO, "branch": "main"}},
            {"vcs_repo": REPO, "tracked_branch": "main"},
            True,
        ),
        ({"source": "vcs_pr"}, {"tracked_branch": "main"}, True),
        (
            {"source": "vcs_push", "vcs": {"repo": OTHER_REPO, "branch": "main"}},
            {"vcs_repo": REPO, "tracked_branch": "main"},
            True,
        ),
        ({"source": "vcs_push", "vcs": {"repo": REPO, "branch": "main"}}, {"tracked_branch": "main"}, True),
        (
            {"source": "vcs_push", "vcs": {"repo": REPO.upper(), "branch": "main"}},
            {"vcs_repo": REPO, "tracked_branch": "main"},
            False,
        ),
        (
            {"source": "vcs_push", "vcs": {"repo": REPO, "repository_id": "2", "branch": "main"}},
            {"vcs_repo": REPO, "vcs_repository_id": "1", "tracked_branch": "main"},
            True,
        ),
        (
            {"source": "vcs_push", "vcs": {"repo": OTHER_REPO, "repository_id": "1", "branch": "main"}},
            {"vcs_repo": REPO, "vcs_repository_id": "1", "tracked_branch": "main"},
            False,
        ),
        (
            {"source": "vcs_push", "vcs": {"repo": OTHER_REPO, "repository_id": "1", "branch": "main"}},
            {"vcs_repo": REPO, "tracked_branch": "main"},
            True,
        ),
    ],
)
def test_apply_refusal(config_version: dict[str, Any], workspace: dict[str, Any], *, refused: bool) -> None:
    """Which config versions an apply-capable run may name."""
    assert (runs_service.apply_refusal(config_version, workspace) is not None) is refused


def _refused_upload_v1(response) -> None:
    """Assert a v1 refusal of an applyable upload to a workspace bound to a repository."""
    assert response.status_code == 422, response.text
    assert response.json()["error_code"] == workspaces_service.CONFIG_VERSION_VCS_WORKSPACE_CODE


def _v2_upload(client, workspace_id: str, *, speculative: bool):
    """Create a v2 configuration version the way `terraform plan` or `apply` does."""
    body = {"data": {"type": "configuration-versions", "attributes": {"speculative": speculative}}}
    return client.post(
        f"{V2}/workspaces/{workspace_id}/configuration-versions",
        content=json.dumps(body),
        headers={"Content-Type": JSON_API},
    )


def test_v1_refuses_an_upload_to_a_workspace_bound_to_a_repository(auth_client, vcs_workspace):
    """A v1 upload that is not speculative could apply, so a VCS workspace refuses it and stores nothing."""
    workspace_id = vcs_workspace["workspace_id"]

    _refused_upload_v1(auth_client.post(f"/api/v1/workspaces/{workspace_id}/config-versions", json={"size_bytes": 10}))
    _refused_upload_v1(
        auth_client.post(
            f"/api/v1/workspaces/{workspace_id}/config-versions", json={"size_bytes": 10, "speculative": False}
        )
    )
    assert workspaces_service.list_config_versions(workspace_id) == []


def test_v1_takes_a_speculative_upload_to_a_workspace_bound_to_a_repository(auth_client, vcs_workspace):
    """`wp-tf plan` uploads a speculative version, which a VCS workspace takes and only a plan may use."""
    workspace_id = vcs_workspace["workspace_id"]

    response = auth_client.post(
        f"/api/v1/workspaces/{workspace_id}/config-versions", json={"size_bytes": 10, "speculative": True}
    )

    assert response.status_code == 201, response.text
    assert response.json()["config_version"]["speculative"] is True
    [stored] = workspaces_service.list_config_versions(workspace_id)
    assert stored["speculative"] is True
    assert runs_service.apply_refusal(stored, vcs_workspace) is not None


def test_v2_refuses_an_applyable_upload_to_a_workspace_bound_to_a_repository(auth_client, vcs_workspace):
    """`terraform apply` through the cloud block cannot upload code a VCS workspace would apply."""
    workspace_id = vcs_workspace["workspace_id"]

    response = _v2_upload(auth_client, workspace_id, speculative=False)

    assert response.status_code == 422, response.text
    [error] = response.json()["errors"]
    assert error["code"] == workspaces_service.CONFIG_VERSION_VCS_WORKSPACE_CODE
    assert workspaces_service.list_config_versions(workspace_id) == []


def test_v2_still_takes_a_speculative_upload_to_a_workspace_bound_to_a_repository(auth_client, vcs_workspace):
    """`terraform plan` through the cloud block still plans a VCS workspace."""
    response = _v2_upload(auth_client, vcs_workspace["workspace_id"], speculative=True)

    assert response.status_code == 201, response.text
    assert response.json()["data"]["attributes"]["speculative"] is True


def test_both_apis_still_take_uploads_on_a_workspace_with_no_repository(auth_client, workspace):
    """A workspace not bound to a repository applies what is uploaded, as before."""
    workspace_id = workspace["workspace_id"]

    v1 = auth_client.post(f"/api/v1/workspaces/{workspace_id}/config-versions", json={"size_bytes": 10})
    v2 = _v2_upload(auth_client, workspace_id, speculative=False)

    assert v1.status_code == 201, v1.text
    assert v2.status_code == 201, v2.text


@pytest.mark.usefixtures("state_machine")
def test_both_apis_refuse_to_apply_an_upload_already_on_a_workspace_bound_to_a_repository(auth_client, vcs_workspace):
    """A version uploaded before the refusal, or before the repository was bound, still only plans."""
    workspace_id = vcs_workspace["workspace_id"]
    config_version_id = _config_version(workspace_id, "U1", source="api", speculative=False)

    v1 = _refused_v1(_v1(auth_client, workspace_id, config_version_id, plan_only=False))
    v2 = _refused_v2(_v2(auth_client, workspace_id, config_version_id, **{"auto-apply": True}))
    planned = _v1(auth_client, workspace_id, config_version_id, plan_only=True)

    assert "uploaded" in v1
    assert "uploaded" in v2
    assert planned.status_code == 201, planned.text
    assert planned.json()["plan_only"] is True


def test_v2_reads_back_an_ingested_version_as_github(auth_client, vcs_workspace):
    """A push's or a pull request's version reads as `github` over v2, the legacy `vcs` too."""
    workspace_id = vcs_workspace["workspace_id"]
    ids = [
        _config_version(workspace_id, "P1", source="vcs_push", branch="main", speculative=False),
        _config_version(workspace_id, "P2", source="vcs_pr", pr_number=3, speculative=True),
        _config_version(workspace_id, "P3", source="vcs", branch="main"),
    ]

    for config_version_id in ids:
        response = auth_client.get(f"{V2}/configuration-versions/{config_version_id}")
        assert response.status_code == 200, response.text
        assert response.json()["data"]["attributes"]["source"] == "github"


def test_backfill_splits_legacy_vcs_rows_and_is_idempotent(vcs_workspace):
    """Legacy `vcs` rows become `vcs_pr` and speculative or `vcs_push`; other rows are left alone."""
    workspace_id = vcs_workspace["workspace_id"]
    pull_request = _config_version(workspace_id, "L1", pr_number=121)
    push = _config_version(workspace_id, "L2", branch="main")
    uploaded = _config_version(workspace_id, "L3", source="api", speculative=False)
    table = boto3.resource("dynamodb", region_name=REGION).Table(local_table_name(CONFIG_VERSIONS, ENVIRONMENT))
    rows = repositories.config_versions(get_settings())

    with recorded_operations(table.meta.client) as operations:
        dry = backfill(table)
    assert "Scan" in operations
    assert writes(operations) == []
    assert (dry["eligible"], dry["pull_requests"], dry["pushes"], dry["updated"]) == (2, 1, 1, 0)
    assert (rows.get({"config_version_id": pull_request}) or {})["source"] == "vcs"

    after = None
    updated = 0
    with recorded_operations(table.meta.client) as operations:
        for _ in range(10):
            result = backfill(table, write=True, page_size=1, max_pages=1, after=after)
            updated += result["updated"]
            after = result["next_after"]
            if after is None:
                break

    assert writes(operations) == ["UpdateItem", "UpdateItem"]
    assert after is None
    assert updated == 2
    pr_row = rows.get({"config_version_id": pull_request}) or {}
    push_row = rows.get({"config_version_id": push}) or {}
    upload_row = rows.get({"config_version_id": uploaded}) or {}
    assert (pr_row["source"], pr_row["speculative"]) == ("vcs_pr", True)
    assert (push_row["source"], push_row["speculative"]) == ("vcs_push", False)
    assert (upload_row["source"], upload_row["speculative"]) == ("api", False)
    assert backfill(table, write=True)["updated"] == 0


class _RecordedConfirmations:
    """Stands in for the Step Functions client, recording confirmations and passing every other call through."""

    def __init__(self, factory: Any) -> None:
        """Start with no confirmations.

        Args:
            factory: The real client factory, which every other call goes through.
        """
        self.factory = factory
        self.client: Any = None
        self.tokens: list[str] = []

    def bind(self, settings: Any) -> _RecordedConfirmations:
        """Stand in for the client factory, keeping the real client for every other call.

        Args:
            settings: The settings the real factory takes.

        Returns:
            This recorder.
        """
        self.client = self.factory(settings)
        return self

    def __getattr__(self, name: str) -> Any:
        """Send every call but the confirmation to the moto backed client.

        Args:
            name: The client method asked for.

        Returns:
            The real client's attribute.
        """
        return getattr(self.client, name)

    def send_task_success(self, **kwargs: Any) -> None:
        """Record the confirmed task token.

        Args:
            **kwargs: The `SendTaskSuccess` request.
        """
        self.tokens.append(str(kwargs["taskToken"]))


@pytest.fixture
def sent(monkeypatch) -> _RecordedConfirmations:
    """The confirmations sent to Step Functions, recorded instead of sent."""
    recorder = _RecordedConfirmations(runs_service._stepfunctions)
    monkeypatch.setattr(runs_service, "_stepfunctions", recorder.bind)
    return recorder


def _awaiting_run_on_a_pull_request(auth_client, workspace_id: str) -> str:
    """A run planned and awaiting confirmation whose config version turned out to be a pull request's.

    The run is created on a tracked branch version, which passes the create check,
    and the row is then rewritten as the pull request version a run created before
    the check could have named.
    """
    config_version_id = _config_version(workspace_id, "C1", branch="main", speculative=False)
    created = _v1(auth_client, workspace_id, config_version_id, plan_only=False)
    assert created.status_code == 201, created.text
    run_id = str(created.json()["run_id"])
    _config_version(workspace_id, "C1", pr_number=121)
    runs_service.record_phase_result(
        run_id,
        {"phase": "plan", "exit_code": 0, "changes": {"add": 1, "change": 0, "destroy": 0}, "error": ""},
    )
    return run_id


def _deliver_token(run_id: str) -> None:
    """Hand the run's confirmation task token to the consumer, as the state machine does."""
    body = {"kind": confirmations.CONFIRMATION_KIND, "run_id": run_id, "task_token": TASK_TOKEN}
    confirmations.handle_record({"messageId": f"msg-{run_id}", "body": json.dumps(body)})


@pytest.mark.usefixtures("state_machine")
def test_auto_apply_holds_a_run_whose_config_version_may_only_be_planned(auth_client, vcs_workspace, sent):
    """A run created before the create check, on a pull request's version, never auto-applies."""
    run_id = _awaiting_run_on_a_pull_request(auth_client, vcs_workspace["workspace_id"])

    _deliver_token(run_id)

    stored = runs_service.get_run(run_id)
    assert stored["status"] == "awaiting_confirmation"
    assert stored["auto_apply"] is False
    assert not stored.get("decision")
    assert sent.tokens == []


@pytest.mark.usefixtures("state_machine")
def test_both_apis_refuse_to_confirm_a_run_whose_config_version_may_only_be_planned(auth_client, vcs_workspace, sent):
    """A person confirming the held run gets the same 422 the create check gives, over v1 and v2."""
    workspace_id = vcs_workspace["workspace_id"]
    patched = auth_client.patch(f"/api/v1/workspaces/{workspace_id}", json={"auto_apply": False})
    assert patched.status_code == 200, patched.text
    run_id = _awaiting_run_on_a_pull_request(auth_client, workspace_id)
    _deliver_token(run_id)

    v1 = _refused_v1(auth_client.post(f"{V1_RUNS}/{run_id}/confirm"))
    v2 = _refused_v2(auth_client.post(f"{V2}/runs/{run_id}/actions/apply"))

    assert "pull request #121" in v1
    assert "pull request #121" in v2
    stored = runs_service.get_run(run_id)
    assert stored["status"] == "awaiting_confirmation"
    assert stored["confirm_task_token"] == TASK_TOKEN
    assert sent.tokens == []


@pytest.mark.usefixtures("state_machine")
def test_confirming_a_run_on_the_tracked_branch_still_applies(auth_client, vcs_workspace, sent):
    """The re-check passes merged code through, so a person's confirmation still applies it."""
    workspace_id = vcs_workspace["workspace_id"]
    patched = auth_client.patch(f"/api/v1/workspaces/{workspace_id}", json={"auto_apply": False})
    assert patched.status_code == 200, patched.text
    config_version_id = _config_version(workspace_id, "C2", branch="main", speculative=False)
    run_id = str(_v1(auth_client, workspace_id, config_version_id, plan_only=False).json()["run_id"])
    runs_service.record_phase_result(
        run_id,
        {"phase": "plan", "exit_code": 0, "changes": {"add": 1, "change": 0, "destroy": 0}, "error": ""},
    )
    _deliver_token(run_id)

    response = auth_client.post(f"{V1_RUNS}/{run_id}/confirm")

    assert response.status_code == 200, response.text
    assert runs_service.get_run(run_id)["status"] == "applying"
    assert sent.tokens == [TASK_TOKEN]
