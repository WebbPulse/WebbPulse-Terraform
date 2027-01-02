"""The `tfe.v2` runs the cloud backend creates, polls, confirms and streams logs from.

The CLI's plan and apply are a loop over these routes, so each case asserts the
shape and the status go-tfe reads at one step of that loop.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import boto3
import pytest

from app.common.composition.settings import get_settings
from app.common.core.auth import RUNS_READ, RUNS_WRITE, WORKSPACES_READ
from app.common.db import repositories
from app.domains.runs import run_options, tfe_runs
from app.domains.runs import service as runs_service
from app.domains.workspaces import service as workspaces_service
from tests.conftest import ARTIFACTS_BUCKET, REGION, STATE_BUCKET, WORKSPACE_PAYLOAD
from tests.domains.runs.test_logs import write_events

if TYPE_CHECKING:
    from fastapi.testclient import TestClient
    from httpx2 import Response

    from app.common.composition.settings import Settings
    from app.domains.runs.schemas.run import Phase

API = "/api/v2"
JSON_API = "application/vnd.api+json"


def _config_version(auth_client, workspace_id: str, *, speculative: bool) -> str:
    """An uploaded config version created the way the cloud backend creates one."""
    body = {"data": {"type": "configuration-versions", "attributes": {"speculative": speculative}}}
    response = auth_client.post(
        f"{API}/workspaces/{workspace_id}/configuration-versions",
        content=json.dumps(body),
        headers={"Content-Type": JSON_API},
    )
    assert response.status_code == 201, response.text
    config_version_id = response.json()["data"]["id"]
    workspaces_service.mark_config_version_uploaded(config_version_id)
    return config_version_id


def _create(client, workspace_id: str, config_version_id: str, **attributes):
    """POST a run the way go-tfe does."""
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
    return client.post(f"{API}/runs", content=json.dumps(body), headers={"Content-Type": JSON_API})


def _log_path(url: str) -> str:
    """The path of a signed log URL, which the test client serves."""
    return urlparse(url).path


@pytest.mark.usefixtures("state_machine")
def test_a_run_on_a_speculative_version_is_plan_only(auth_client, workspace):
    """`terraform plan` without `-out` uploads a speculative version and expects a plan only run."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(auth_client, workspace_id, speculative=True)
    response = _create(auth_client, workspace_id, config_version_id, **{"auto-apply": False})
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["type"] == "runs"
    assert data["id"].startswith("run-")
    assert data["attributes"]["plan-only"] is True
    assert data["attributes"]["status"] in ("pending", "planning")
    assert data["relationships"]["plan"]["data"] == {"type": "plans", "id": tfe_runs.plan_id(data["id"])}
    assert data["relationships"]["workspace"]["data"]["id"] == workspace_id


@pytest.mark.usefixtures("state_machine")
def test_run_options_reach_the_stored_run(auth_client, workspace):
    """Targets, replacements, refresh flags and `-var` values are stored, the values sealed."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(auth_client, workspace_id, speculative=False)
    response = _create(
        auth_client,
        workspace_id,
        config_version_id,
        **{
            "target-addrs": ["terraform_data.a"],
            "replace-addrs": ["terraform_data.b"],
            "refresh": False,
            "variables": [{"key": "name", "value": '"example"'}],
            "is-destroy": True,
        },
    )
    assert response.status_code == 201, response.text
    attributes = response.json()["data"]["attributes"]
    assert attributes["target-addrs"] == ["terraform_data.a"]
    assert attributes["replace-addrs"] == ["terraform_data.b"]
    assert attributes["refresh"] is False
    assert attributes["is-destroy"] is True
    assert attributes["variables"] == [{"key": "name"}]
    row = runs_service.get_run(response.json()["data"]["id"])
    assert run_options.SEALED_ATTRIBUTE in row
    assert "example" not in json.dumps(row, default=str)


@pytest.mark.usefixtures("state_machine")
def test_an_unparseable_run_variable_is_a_json_api_422(auth_client, workspace):
    """A `-var` value that is not one HCL expression is refused before a run exists."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(auth_client, workspace_id, speculative=False)
    response = _create(auth_client, workspace_id, config_version_id, variables=[{"key": "name", "value": "{"}])
    assert response.status_code == 422, response.text
    assert response.json()["errors"][0]["status"] == "422"


@pytest.mark.usefixtures("state_machine")
def test_a_saved_plan_never_applies_on_its_own(auth_client, workspace):
    """`terraform plan -out` saves the plan, which waits for `terraform apply <planfile>`."""
    workspace_id = workspace["workspace_id"]
    workspaces_service.update_workspace(workspace_id, {"auto_apply": True})
    config_version_id = _config_version(auth_client, workspace_id, speculative=False)
    response = _create(auth_client, workspace_id, config_version_id, **{"save-plan": True})
    assert response.status_code == 201, response.text
    attributes = response.json()["data"]["attributes"]
    assert attributes["save-plan"] is True
    assert attributes["plan-only"] is False
    assert attributes["auto-apply"] is False
    row = runs_service.get_run(response.json()["data"]["id"])
    assert row["save_plan"] is True
    assert runs_service.auto_apply_eligible(row | {"status": "awaiting_confirmation"}) is False


@pytest.mark.usefixtures("state_machine")
def test_save_plan_on_a_speculative_version_is_plan_only(auth_client, workspace):
    """A speculative version cannot be applied, so it is never saved."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(auth_client, workspace_id, speculative=True)
    response = _create(auth_client, workspace_id, config_version_id, **{"save-plan": True})
    assert response.status_code == 201, response.text
    assert response.json()["data"]["attributes"]["save-plan"] is False
    assert "save_plan" not in runs_service.get_run(response.json()["data"]["id"])


@pytest.mark.usefixtures("state_machine")
def test_auto_approve_needs_runs_apply(scoped_client, auth_client, workspace):
    """`-auto-approve` is a confirmation made up front, so it needs the apply scope."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(auth_client, workspace_id, speculative=False)
    client = scoped_client(RUNS_READ, RUNS_WRITE)
    response = _create(client, workspace_id, config_version_id, **{"auto-apply": True})
    assert response.status_code == 422


@pytest.mark.usefixtures("state_machine")
def test_auto_approve_overrides_the_workspace(auth_client, workspace):
    """A run that asks to auto-apply does, whatever the workspace's own setting."""
    workspace_id = workspace["workspace_id"]
    config_version_id = _config_version(auth_client, workspace_id, speculative=False)
    response = _create(auth_client, workspace_id, config_version_id, **{"auto-apply": True})
    assert response.status_code == 201, response.text
    assert response.json()["data"]["attributes"]["auto-apply"] is True
    row = runs_service.get_run(response.json()["data"]["id"])
    assert row[runs_service.AUTO_APPLY_OVERRIDE_ATTRIBUTE] is True
    assert runs_service.auto_apply_eligible(row | {"status": "awaiting_confirmation"}) is True


def _create_with(client, relationships: dict[str, object], **attributes: object) -> Response:
    """POST a run with exactly these relationships."""
    body = {"data": {"type": "runs", "attributes": attributes, "relationships": relationships}}
    return client.post(f"{API}/runs", content=json.dumps(body), headers={"Content-Type": JSON_API})


def _to_workspace(workspace_id: str) -> dict[str, object]:
    """The relationships of a run that names only its workspace."""
    return {"workspace": {"data": {"type": "workspaces", "id": workspace_id}}}


def _stored_config_version(workspace_id: str, suffix: str, created_at: str, **fields: object) -> str:
    """Store an uploaded config version row created at a given time, and return its id."""
    config_version_id = f"cv-01M9F5FQWF4RREEHBPSTYANH{suffix}"
    repositories.config_versions(get_settings()).put(
        {
            "config_version_id": config_version_id,
            "workspace_id": workspace_id,
            "key": f"configs/{workspace_id}/{config_version_id}.tar.gz",
            "status": "uploaded",
            "size_bytes": 1024,
            "source": "api",
            "created_at": created_at,
            **fields,
        }
    )
    return config_version_id


@pytest.mark.usefixtures("state_machine")
@pytest.mark.parametrize("extra", [{}, {"configuration-version": {"data": None}}])
def test_a_run_naming_no_version_uses_the_latest_usable_one(auth_client, workspace, extra):
    """Newer speculative, still pending and starter versions are passed over for the latest usable upload."""
    workspace_id = workspace["workspace_id"]
    _stored_config_version(workspace_id, "V1", "2026-12-10T01:00:00+00:00")
    latest = _stored_config_version(workspace_id, "V2", "2026-12-10T02:00:00+00:00")
    _stored_config_version(workspace_id, "V3", "2026-12-10T03:00:00+00:00", speculative=True)
    _stored_config_version(workspace_id, "V4", "2026-12-10T04:00:00+00:00", status="pending")
    _stored_config_version(workspace_id, "V5", "2026-12-10T05:00:00+00:00", source="aws_connect")
    response = _create_with(auth_client, _to_workspace(workspace_id) | extra)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["relationships"]["configuration-version"]["data"]["id"] == latest
    assert data["attributes"]["plan-only"] is False


@pytest.mark.usefixtures("state_machine")
def test_a_run_naming_no_version_on_a_repository_uses_its_tracked_branch(auth_client):
    """A pull request, another branch, another repository and an upload never become the default."""
    created = auth_client.post(
        "/api/v1/workspaces",
        json={**WORKSPACE_PAYLOAD, "name": "tracked", "vcs_repo": "WebbPulse/Example", "tracked_branch": "main"},
    )
    assert created.status_code == 201, created.text
    workspace_id = created.json()["workspace_id"]
    push = {"repo": "WebbPulse/Example", "sha": "a" * 40, "branch": "main", "pr_number": None}
    pull = push | {"pr_number": 7}
    head = _stored_config_version(workspace_id, "V1", "2026-12-10T01:00:00+00:00", source="vcs_push", vcs=push)
    _stored_config_version(workspace_id, "V2", "2026-12-10T02:00:00+00:00", source="vcs_pr", speculative=True, vcs=pull)
    _stored_config_version(workspace_id, "V3", "2026-12-10T03:00:00+00:00", source="vcs", vcs=pull)
    _stored_config_version(
        workspace_id, "V4", "2026-12-10T04:00:00+00:00", source="vcs_push", vcs=push | {"branch": "other"}
    )
    _stored_config_version(
        workspace_id, "V5", "2026-12-10T05:00:00+00:00", source="vcs_push", vcs=push | {"repo": "WebbPulse/Other"}
    )
    _stored_config_version(workspace_id, "V6", "2026-12-10T06:00:00+00:00")
    response = _create_with(auth_client, _to_workspace(workspace_id))
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["relationships"]["configuration-version"]["data"]["id"] == head
    assert data["attributes"]["plan-only"] is False


def test_a_run_naming_no_version_is_a_422_when_the_workspace_has_none_usable(auth_client, workspace):
    """A speculative version and the Quick setup starter are not something to default to."""
    workspace_id = workspace["workspace_id"]
    _stored_config_version(workspace_id, "V1", "2026-12-10T01:00:00+00:00", speculative=True)
    _stored_config_version(workspace_id, "V2", "2026-12-10T02:00:00+00:00", source="aws_connect")
    response = _create_with(auth_client, _to_workspace(workspace_id))
    assert response.status_code == 422, response.text
    assert "configuration version" in response.json()["errors"][0]["detail"]
    assert runs_service.list_runs(workspace_id) == []


@pytest.mark.usefixtures("uploaded_config_version")
@pytest.mark.parametrize("malformed", [{"data": {"type": "configuration-versions", "id": ""}}, {}, "cv-1"])
def test_a_malformed_configuration_version_is_a_422_and_never_the_default(auth_client, workspace, malformed):
    """A relationship that is present but names nothing is refused, not run on the latest version."""
    workspace_id = workspace["workspace_id"]
    response = _create_with(auth_client, _to_workspace(workspace_id) | {"configuration-version": malformed})
    assert response.status_code == 422, response.text
    assert runs_service.list_runs(workspace_id) == []


@pytest.mark.usefixtures("state_machine")
def test_a_named_configuration_version_wins_over_a_newer_one(auth_client, workspace):
    """An explicit relationship is used as given."""
    workspace_id = workspace["workspace_id"]
    named = _stored_config_version(workspace_id, "V1", "2026-12-10T01:00:00+00:00")
    _stored_config_version(workspace_id, "V2", "2026-12-10T02:00:00+00:00")
    response = _create(auth_client, workspace_id, named)
    assert response.status_code == 201, response.text
    assert response.json()["data"]["relationships"]["configuration-version"]["data"]["id"] == named


def test_a_run_naming_no_workspace_is_a_422(auth_client, uploaded_config_version):
    """A configuration version alone does not say where to run."""
    config_version_id = uploaded_config_version["config_version_id"]
    relationships: dict[str, object] = {
        "configuration-version": {"data": {"type": "configuration-versions", "id": config_version_id}}
    }
    assert _create_with(auth_client, relationships).status_code == 422
    assert _create_with(auth_client, {}).status_code == 422


def test_a_run_naming_only_an_unknown_workspace_is_a_404(auth_client):
    """An unknown workspace is not reported as one missing its configuration."""
    assert _create_with(auth_client, _to_workspace("ws-01M9F5FQWF4RREEHBPSTYANHZZ")).status_code == 404


def test_a_plan_waiting_on_its_token_still_reads_running(auth_client, planned_with_changes):
    """Until the token lands the CLI must keep streaming, or it would find nothing to confirm."""
    run_id = planned_with_changes["run_id"]
    body = auth_client.get(f"{API}/runs/{run_id}", params={"include": "plan,workspace"}).json()
    assert body["data"]["attributes"]["status"] == "planning"
    assert body["data"]["attributes"]["actions"]["is-confirmable"] is False
    included = {item["type"]: item for item in body["included"]}
    assert included["plans"]["attributes"]["status"] == "running"
    assert included["plans"]["attributes"]["has-changes"] is True
    assert included["workspaces"]["id"] == planned_with_changes["workspace_id"]


def test_a_plan_changing_only_outputs_reads_as_having_changes(auth_client, created_run):
    """The plan's `has-changes` counts output changes, as HCP's does, though no resource changes."""
    run_id = created_run["run_id"]
    runs_service.record_phase_result(
        run_id,
        {"phase": "plan", "exit_code": 0, "changes": {"add": 0, "change": 0, "destroy": 0}, "has_changes": True},
    )
    plan = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]
    assert plan["attributes"]["has-changes"] is True
    assert plan["attributes"]["resource-additions"] == 0


def test_a_confirmable_run_reads_planned(auth_client, awaiting_confirmation):
    """With its token held the run is `planned`, confirmable, and its plan finished."""
    run_id = awaiting_confirmation["run_id"]
    data = auth_client.get(f"{API}/runs/{run_id}").json()["data"]
    assert data["attributes"]["status"] == "planned"
    assert data["attributes"]["actions"]["is-confirmable"] is True
    assert data["attributes"]["actions"]["is-discardable"] is True
    assert data["attributes"]["permissions"]["can-apply"] is True
    plan = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]
    assert plan["attributes"]["status"] == "finished"
    assert plan["attributes"]["resource-additions"] == 2
    assert plan["attributes"]["log-read-url"].startswith("http")
    apply = auth_client.get(f"{API}/applies/{tfe_runs.apply_id(run_id)}").json()["data"]
    assert apply["attributes"]["status"] == "pending"


def test_a_confirmable_saved_plan_reads_planned_and_saved(auth_client, awaiting_confirmation):
    """A saved plan reads as HCP's `planned_and_saved` and is still confirmable by its apply."""
    run_id = awaiting_confirmation["run_id"]
    runs_service._update_run(run_id, {"save_plan": True}, settings=get_settings())
    data = auth_client.get(f"{API}/runs/{run_id}", params={"include": "workspace"}).json()["data"]
    assert data["attributes"]["status"] == "planned_and_saved"
    assert data["attributes"]["save-plan"] is True
    assert data["attributes"]["actions"]["is-confirmable"] is True
    response = auth_client.post(f"{API}/runs/{run_id}/actions/apply", content=b"{}")
    assert response.status_code == 202, response.text
    assert runs_service.get_run(run_id)["status"] == "applying"


def _write_state(workspace_id: str, serial: int, lineage: str = "lineage-a") -> None:
    """Write the workspace's state object the way a run's engine would."""
    body = json.dumps({"version": 4, "serial": serial, "lineage": lineage, "resources": []})
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=STATE_BUCKET, Key=runs_service.state_key(workspace_id), Body=body.encode()
    )


def _plan_with_changes(run_id: str) -> None:
    """Report a successful plan with changes for the run."""
    runs_service.record_phase_result(
        run_id, {"phase": "plan", "exit_code": 0, "changes": {"add": 1, "change": 0, "destroy": 0}, "error": ""}
    )


def _parked_saved_plan(auth_client, workspace_id: str) -> str:
    """A saved plan that planned with changes and holds its confirmation token."""
    config_version_id = _config_version(auth_client, workspace_id, speculative=False)
    response = _create(auth_client, workspace_id, config_version_id, **{"save-plan": True})
    assert response.status_code == 201, response.text
    run_id = response.json()["data"]["id"]
    _plan_with_changes(run_id)
    runs_service.store_confirm_task_token(run_id, f"token-{run_id}")
    return run_id


def _applying_run(auth_client, workspace_id: str) -> dict:
    """A run created behind whatever the workspace holds."""
    config_version_id = _config_version(auth_client, workspace_id, speculative=False)
    response = _create(auth_client, workspace_id, config_version_id)
    assert response.status_code == 201, response.text
    return runs_service.get_run(response.json()["data"]["id"])


@pytest.mark.usefixtures("state_machine")
def test_a_parked_saved_plan_releases_the_queue(auth_client, workspace):
    """A run queued behind a saved plan starts once the plan parks, and a later run never queues."""
    workspace_id = workspace["workspace_id"]
    _write_state(workspace_id, 3)
    config_version_id = _config_version(auth_client, workspace_id, speculative=False)
    saved = _create(auth_client, workspace_id, config_version_id, **{"save-plan": True}).json()["data"]["id"]
    queued = _applying_run(auth_client, workspace_id)
    assert queued["status"] == "pending"
    assert queued["queued_behind"] == saved

    _plan_with_changes(saved)
    assert runs_service.get_run(queued["run_id"])["status"] == "pending"
    runs_service.store_confirm_task_token(saved, f"token-{saved}")

    row = runs_service.get_run(saved)
    assert row["status"] == "awaiting_confirmation"
    assert row["plan_state"] == {"serial": 3, "lineage": "lineage-a"}
    assert runs_service.get_run(queued["run_id"])["status"] == "planning"
    active = runs_service.active_run(workspace_id)
    assert active is not None
    assert active["run_id"] == queued["run_id"]


@pytest.mark.usefixtures("state_machine")
def test_a_current_saved_plan_still_applies(auth_client, workspace):
    """A saved plan whose state has not moved applies through `actions/apply`."""
    workspace_id = workspace["workspace_id"]
    _write_state(workspace_id, 3)
    run_id = _parked_saved_plan(auth_client, workspace_id)
    data = auth_client.get(f"{API}/runs/{run_id}").json()["data"]
    assert data["attributes"]["status"] == "planned_and_saved"
    response = auth_client.post(f"{API}/runs/{run_id}/actions/apply", content=b"{}")
    assert response.status_code == 202, response.text
    assert runs_service.get_run(run_id)["status"] == "applying"


@pytest.mark.usefixtures("state_machine")
def test_a_stale_saved_plan_reads_discarded(auth_client, workspace):
    """A saved plan whose state moved on is discarded when the CLI reads it."""
    workspace_id = workspace["workspace_id"]
    run_id = _parked_saved_plan(auth_client, workspace_id)
    assert runs_service.get_run(run_id)["plan_state"] == {"absent": True}
    _write_state(workspace_id, 1)
    data = auth_client.get(f"{API}/runs/{run_id}").json()["data"]
    assert data["attributes"]["status"] == "discarded"
    assert data["attributes"]["actions"]["is-confirmable"] is False
    row = runs_service.get_run(run_id)
    assert row["decision"]["actor"]["id"] == runs_service.STALE_PLAN_ACTOR["id"]


@pytest.mark.usefixtures("state_machine")
def test_applying_a_stale_saved_plan_is_a_conflict(auth_client, workspace):
    """Confirming a saved plan made against an older serial is refused and discards it."""
    workspace_id = workspace["workspace_id"]
    _write_state(workspace_id, 3)
    run_id = _parked_saved_plan(auth_client, workspace_id)
    _write_state(workspace_id, 4)
    response = auth_client.post(f"{API}/runs/{run_id}/actions/apply", content=b"{}")
    assert response.status_code == 409, response.text
    assert "stale" in response.json()["errors"][0]["detail"]
    assert runs_service.get_run(run_id)["status"] == "discarded"


@pytest.mark.usefixtures("state_machine")
def test_a_saved_plan_waits_for_an_executing_run(auth_client, workspace):
    """A saved plan cannot apply while another run executes on its workspace."""
    workspace_id = workspace["workspace_id"]
    run_id = _parked_saved_plan(auth_client, workspace_id)
    other = _applying_run(auth_client, workspace_id)
    assert other["status"] == "planning"
    response = auth_client.post(f"{API}/runs/{run_id}/actions/apply", content=b"{}")
    assert response.status_code == 409, response.text
    assert runs_service.get_run(run_id)["status"] == "awaiting_confirmation"


@pytest.mark.usefixtures("state_machine")
def test_an_applied_run_discards_the_stale_saved_plans(auth_client, workspace):
    """A run applying after a saved plan parked leaves that plan discarded."""
    workspace_id = workspace["workspace_id"]
    _write_state(workspace_id, 3)
    saved = _parked_saved_plan(auth_client, workspace_id)
    other = _applying_run(auth_client, workspace_id)["run_id"]
    _plan_with_changes(other)
    runs_service.store_confirm_task_token(other, f"token-{other}")
    runs_service.confirm_run(other)
    _write_state(workspace_id, 4)
    runs_service.record_phase_result(
        other, {"phase": "apply", "exit_code": 0, "changes": {"add": 1, "change": 0, "destroy": 0}, "error": ""}
    )
    assert runs_service.get_run(other)["status"] == "applied"
    assert runs_service.get_run(saved)["status"] == "discarded"


def test_stage_includes_read_as_empty(auth_client, awaiting_confirmation):
    """Task stages, policy evaluations, checks and cost estimates are empty, as on a workspace with none."""
    run_id = awaiting_confirmation["run_id"]
    response = auth_client.get(f"{API}/runs/{run_id}", params={"include": "task_stages,tf_policy_evaluations"})
    assert response.status_code == 200, response.text
    relationships = response.json()["data"]["relationships"]
    assert relationships["task-stages"] == {"data": []}
    assert relationships["tf-policy-evaluations"] == {"data": []}
    assert relationships["policy-checks"] == {"data": []}
    assert relationships["cost-estimate"] == {"data": None}


def test_apply_confirms_the_run(auth_client, awaiting_confirmation):
    """Answering `yes` confirms the run, and its apply then reads running."""
    run_id = awaiting_confirmation["run_id"]
    response = auth_client.post(f"{API}/runs/{run_id}/actions/apply", content=b"{}")
    assert response.status_code == 202, response.text
    assert runs_service.get_run(run_id)["status"] == "applying"
    apply = auth_client.get(f"{API}/applies/{tfe_runs.apply_id(run_id)}").json()["data"]
    assert apply["attributes"]["status"] == "running"
    again = auth_client.post(f"{API}/runs/{run_id}/actions/apply", content=b"{}")
    assert again.status_code == 409


def test_discard_ends_the_run(auth_client, awaiting_confirmation):
    """Answering anything else discards the run."""
    run_id = awaiting_confirmation["run_id"]
    response = auth_client.post(f"{API}/runs/{run_id}/actions/discard", content=b"{}")
    assert response.status_code == 202, response.text
    data = auth_client.get(f"{API}/runs/{run_id}").json()["data"]
    assert data["attributes"]["status"] == "discarded"
    apply = auth_client.get(f"{API}/applies/{tfe_runs.apply_id(run_id)}").json()["data"]
    assert apply["attributes"]["status"] == "unreachable"


def _store_live_log(run_id: str, text: str, phase: Phase = "plan") -> None:
    """Replace the live copy of a phase's log, as the runner does while the phase runs."""
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=runs_service.live_log_key(run_id, phase), Body=text.encode()
    )


def _wait_for_late_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Move the clock past the time CloudWatch gets to show an earlier batch."""
    later = time.time() + tfe_runs.LATE_BATCH_SECONDS + 5
    monkeypatch.setattr(time, "time", lambda: later)


class ReadableEvents:
    """A CloudWatch Logs client whose readable events a test chooses, each with its age."""

    def __init__(self) -> None:
        """Start with nothing readable."""
        self.events: list[dict[str, object]] = []

    def show(self, *batches: tuple[list[str], float]) -> None:
        """Make only these batches readable, each a list of messages and how many seconds ago it was ingested."""
        now = time.time()
        self.events = [
            {"timestamp": 0, "message": message, "ingestionTime": int((now - age) * 1000)}
            for messages, age in batches
            for message in messages
        ]

    def get_log_events(self, **kwargs: object) -> dict[str, object]:
        """Every readable event, then the stream's end."""
        return {"events": [] if kwargs.get("nextToken") else self.events, "nextForwardToken": "f/end"}


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> ReadableEvents:
    """The events CloudWatch shows, in place of the runner's stream."""
    events = ReadableEvents()
    monkeypatch.setattr(runs_service, "_logs", lambda _settings: events)
    return events


def _poll(client: TestClient, path: str, received: bytes, limit: int = 65536) -> bytes:
    """What the CLI holds after one more read at its own offset, as go-tfe's `LogReader` polls."""
    response = client.get(path, params={"limit": limit, "offset": len(received)})
    assert response.status_code == 200, response.text
    return received + response.content


@pytest.mark.usefixtures("runner_log_group")
def test_a_log_batch_that_becomes_readable_late_does_not_corrupt_the_stream(
    auth_client: TestClient, client: TestClient, created_run: dict[str, Any]
) -> None:
    """CloudWatch showing the second batch before the first never reaches the CLI."""
    run_id = created_run["run_id"]
    first = [f"  # aws_s3_bucket.first[{index}] will be destroyed" for index in range(5)]
    second = [f"  # aws_s3_bucket.second[{index}] will be created, \u00e9" for index in range(5)]
    transcript = "\n".join([*first, *second]) + "\n"
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    path = _log_path(url)

    write_events(run_id, "plan", second)
    received = _poll(client, path, b"")
    _store_live_log(run_id, "\n".join(first) + "\n")
    received = _poll(client, path, received)
    _store_live_log(run_id, transcript)
    received = _poll(client, path, received, limit=50)
    assert (b"\x02" + transcript.encode()).startswith(received)

    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=runs_service.log_key(run_id, "plan"), Body=transcript.encode()
    )
    repositories.runs(get_settings()).update(
        {"run_id": run_id},
        update_expression="SET #status = :status",
        expression_names={"#status": "status"},
        expression_values={":status": "discarded"},
    )
    while not received.endswith(tfe_runs.ETX):
        before = len(received)
        received = _poll(client, path, received, limit=50)
        assert len(received) > before
    assert received == b"\x02" + transcript.encode() + b"\x03"


@pytest.mark.usefixtures("runner_log_group")
def test_a_plan_that_failed_without_a_transcript_keeps_its_live_log(
    auth_client: TestClient, client: TestClient, created_run: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed plan uploads no transcript, so the stream ends from the live copy it began with."""
    run_id = created_run["run_id"]
    write_events(run_id, "plan", ["only a later batch"])
    _store_live_log(run_id, "Initializing...\nError: bad\n")
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    received = _poll(client, _log_path(url), b"")
    _errored(run_id, None)
    _wait_for_late_batches(monkeypatch)
    assert _poll(client, _log_path(url), received) == b"\x02Initializing...\nError: bad\n\x03"


@pytest.mark.usefixtures("runner_log_group")
def test_a_cancelled_apply_ends_with_what_it_logged_after_its_live_log_stopped(
    auth_client: TestClient,
    client: TestClient,
    awaiting_confirmation: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling revokes the runner's token, so the rest of the apply is only in CloudWatch."""
    run_id = awaiting_confirmation["run_id"]
    assert auth_client.post(f"{API}/runs/{run_id}/actions/apply", content=b"{}").status_code == 202
    _store_live_log(run_id, "Creating...\n", "apply")
    url = auth_client.get(f"{API}/applies/{tfe_runs.apply_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    received = _poll(client, _log_path(url), b"")
    preamble = b"\x02" + tfe_runs.APPLY_LOG_PREAMBLE.encode()
    assert received == preamble + b"Creating...\n"

    write_events(run_id, "apply", ["Creating...", "Interrupt received.", "Apply cancelled."])
    repositories.runs(get_settings()).update(
        {"run_id": run_id},
        update_expression="SET #status = :status",
        expression_names={"#status": "status"},
        expression_values={":status": "cancelled"},
    )
    _wait_for_late_batches(monkeypatch)
    received = _poll(client, _log_path(url), received)
    assert received == preamble + b"Creating...\nInterrupt received.\nApply cancelled.\n\x03"


@pytest.mark.usefixtures("runner_log_group")
def test_a_batch_readable_after_the_one_that_followed_it_never_shifts_a_finished_log(
    client: TestClient, applying_run: str, readable: ReadableEvents
) -> None:
    """What lies past the live copy is held back, with the end marker, until an earlier batch has had time to show."""
    path = _apply_log_path(applying_run)
    _store_live_log(applying_run, "one\n", "apply")
    runs_service.finish_run(applying_run, "errored", extra={"error": "RunnerStopped"})
    live = b"\x02" + tfe_runs.APPLY_LOG_PREAMBLE.encode() + b"one\n"

    readable.show((["one"], 60), (["four", "five"], 1))
    received = _poll(client, path, b"")
    assert received == live

    readable.show((["one"], 60), (["two", "three"], 10), (["four", "five"], 1))
    received = _poll(client, path, received)
    assert received == live + b"two\nthree\n"

    readable.show((["one"], 60), (["two", "three"], 20), (["four", "five"], 10))
    received = _poll(client, path, received)
    assert received == live + b"two\nthree\nfour\nfive\nError: RunnerStopped\n\x03"


@pytest.mark.usefixtures("runner_log_group")
def test_a_failed_phase_whose_live_log_is_whole_ends_at_once(
    client: TestClient, applying_run: str, readable: ReadableEvents
) -> None:
    """CloudWatch lagging behind the live copy does not hold up the end marker."""
    _store_live_log(applying_run, "one\nError: bad\n", "apply")
    runs_service.finish_run(applying_run, "errored")
    readable.show((["one"], 0))
    assert _poll(client, _apply_log_path(applying_run), b"").endswith(b"one\nError: bad\n\x03")


@pytest.mark.usefixtures("runner_log_group")
def test_a_run_cancelled_just_now_holds_its_end_marker_for_events_still_to_show(
    client: TestClient, applying_run: str, readable: ReadableEvents
) -> None:
    """A cancelled runner cannot finish its live copy, so its log is not over because CloudWatch shows no more."""
    path = _apply_log_path(applying_run)
    _store_live_log(applying_run, "one\n", "apply")
    readable.show((["one"], 60))
    runs_service.finish_run(applying_run, "cancelled")
    received = _poll(client, path, b"")
    assert received.endswith(b"one\n")

    _set_finished_at(applying_run, time.time() - 30)
    readable.show((["one"], 60), (["Apply cancelled."], 20))
    assert _poll(client, path, received) == received + b"Apply cancelled.\n\x03"


@pytest.mark.usefixtures("runner_log_group")
@pytest.mark.parametrize("status", ["cancelled", "errored"])
def test_a_line_of_one_space_does_not_hide_what_follows_the_live_log(
    client: TestClient, applying_run: str, readable: ReadableEvents, status: str
) -> None:
    """CloudWatch cannot tell such a line from an empty one, and the bytes already sent stay as they were."""
    path = _apply_log_path(applying_run)
    _store_live_log(applying_run, "one\n \n\ntwo\n", "apply")
    received = _poll(client, path, b"")
    assert received.endswith(b"one\n \n\ntwo\n")

    runs_service.finish_run(applying_run, status)
    _set_finished_at(applying_run, time.time() - 30)
    readable.show((["one", " ", " ", "two", " ", "three"], 20))
    assert _poll(client, path, received) == received + b"\nthree\n\x03"


@pytest.mark.usefixtures("runner_log_group")
def test_a_finished_log_with_nothing_stored_reads_from_cloudwatch(
    auth_client: TestClient, client: TestClient, created_run: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A phase whose runner stored nothing still shows what it logged."""
    run_id = created_run["run_id"]
    write_events(run_id, "plan", ["Initializing...", " ", "stopped"])
    _errored(run_id, None)
    _wait_for_late_batches(monkeypatch)
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    assert _poll(client, _log_path(url), b"") == b"\x02Initializing...\n\nstopped\n\x03"


def test_a_running_plan_log_streams_without_its_end_marker(auth_client, client, created_run):
    """The log URL reads with no bearer, starts with STX, and holds back ETX while the plan runs."""
    run_id = created_run["run_id"]
    _store_live_log(run_id, "Initializing...\n\nPlan: 1 to add\n")
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    response = client.get(_log_path(url), params={"limit": 65536, "offset": 0})
    assert response.status_code == 200, response.text
    assert response.content == b"\x02Initializing...\n\nPlan: 1 to add\n"
    window = client.get(_log_path(url), params={"limit": 4, "offset": 1})
    assert window.content == b"Init"


def test_a_finished_plan_log_reads_its_transcript_and_ends(auth_client, client, awaiting_confirmation):
    """A done phase reads the uploaded transcript and ends with ETX."""
    run_id = awaiting_confirmation["run_id"]
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=runs_service.log_key(run_id, "plan"), Body=b"Plan: 2 to add\n"
    )
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    response = client.get(_log_path(url), params={"limit": 65536, "offset": 0})
    assert response.content == b"\x02Plan: 2 to add\n\x03"


def test_an_apply_log_carries_the_lines_the_cli_skips(auth_client, client, awaiting_confirmation):
    """The cloud backend drops an apply log's first three lines, so they are a preamble."""
    run_id = awaiting_confirmation["run_id"]
    auth_client.post(f"{API}/runs/{run_id}/actions/discard", content=b"{}")
    url = auth_client.get(f"{API}/applies/{tfe_runs.apply_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    body = client.get(_log_path(url), params={"limit": 65536, "offset": 0}).content
    assert body.startswith(b"\x02" + tfe_runs.APPLY_LOG_PREAMBLE.encode())
    assert tfe_runs.APPLY_LOG_PREAMBLE.count("\n") == 3
    assert body.endswith(b"\x03")


ASSUME_ROLE_ERROR = (
    "The run failed with AssumeRoleFailed: bundle fetch returned 409: assume role failed: AccessDenied: "
    "User is not authorized to perform: sts:AssumeRole on resource: arn:aws:iam::123456789012:role/run"
)


def _errored(run_id: str, error: str | None) -> None:
    """Mark a run errored the way the state machine's `MarkErrored` does, with or without an error."""
    if error is None:
        repositories.runs(get_settings()).update(
            {"run_id": run_id},
            update_expression="SET #status = :status",
            expression_names={"#status": "status"},
            expression_values={":status": "errored"},
        )
        return
    repositories.runs(get_settings()).update(
        {"run_id": run_id},
        update_expression="SET #status = :status, #error = :error",
        expression_names={"#status": "status", "#error": "error"},
        expression_values={":status": "errored", ":error": error},
    )


def test_an_errored_run_carries_its_error_message(auth_client, created_run):
    """A run that errored before Terraform started says why through the runs API."""
    run_id = created_run["run_id"]
    _errored(run_id, ASSUME_ROLE_ERROR)
    attributes = auth_client.get(f"{API}/runs/{run_id}").json()["data"]["attributes"]
    assert attributes["status"] == "errored"
    assert attributes["error-message"] == ASSUME_ROLE_ERROR


def test_a_run_without_an_error_has_a_null_error_message(auth_client, created_run):
    """A run that has not failed carries a null error message, as before."""
    attributes = auth_client.get(f"{API}/runs/{created_run['run_id']}").json()["data"]["attributes"]
    assert attributes["error-message"] is None


@pytest.mark.usefixtures("runner_log_group")
def test_an_errored_plan_with_no_log_reads_its_error(auth_client, client, created_run):
    """A plan that failed before the runner wrote a line still ends its log with the reason."""
    run_id = created_run["run_id"]
    _errored(run_id, ASSUME_ROLE_ERROR)
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    response = client.get(_log_path(url), params={"limit": 65536, "offset": 0})
    assert response.content == b"\x02Error: " + ASSUME_ROLE_ERROR.encode() + b"\n\x03"


def test_an_errored_plan_log_keeps_its_lines_and_ends_with_the_error(auth_client, client, created_run):
    """The run's error follows the transcript, so offsets the CLI already read stay valid."""
    run_id = created_run["run_id"]
    error = "The run failed with RunnerStopped: OutOfMemoryError: Container killed; runner exited 137"
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=runs_service.log_key(run_id, "plan"), Body=b"Initializing..."
    )
    _errored(run_id, error)
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    response = client.get(_log_path(url), params={"limit": 65536, "offset": 0})
    assert response.content == b"\x02Initializing...\nError: " + error.encode() + b"\n\x03"


def test_an_errored_plan_log_does_not_repeat_an_error_it_already_holds(auth_client, client, created_run):
    """A transcript that already ends with the run's error is served unchanged."""
    run_id = created_run["run_id"]
    error = "The run failed with InitFailed: init exited 1"
    transcript = f"Initializing...\nError: {error}\n".encode()
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=runs_service.log_key(run_id, "plan"), Body=transcript
    )
    _errored(run_id, error)
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    response = client.get(_log_path(url), params={"limit": 65536, "offset": 0})
    assert response.content == b"\x02" + transcript + b"\x03"


@pytest.mark.usefixtures("runner_log_group")
def test_an_errored_run_without_an_error_reads_an_empty_log(auth_client, client, created_run):
    """With nothing to say, the errored plan's log is still just its frame."""
    run_id = created_run["run_id"]
    _errored(run_id, None)
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    response = client.get(_log_path(url), params={"limit": 65536, "offset": 0})
    assert response.content == b"\x02\x03"


def test_an_unreachable_apply_log_does_not_carry_the_plans_error(auth_client, client, created_run):
    """The error belongs to the phase that failed, never to an apply that never ran."""
    run_id = created_run["run_id"]
    _errored(run_id, ASSUME_ROLE_ERROR)
    url = auth_client.get(f"{API}/applies/{tfe_runs.apply_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    body = client.get(_log_path(url), params={"limit": 65536, "offset": 0}).content
    assert b"AssumeRoleFailed" not in body


def test_a_log_token_reads_only_its_own_phase(auth_client, client, created_run):
    """A plan's token does not read the apply, and a tampered one reads nothing."""
    run_id = created_run["run_id"]
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}").json()["data"]["attributes"]["log-read-url"]
    token = url.rsplit("/", 1)[1]
    assert client.get(f"{API}/applies/{tfe_runs.apply_id(run_id)}/logs/{token}").status_code == 404
    tampered = token[:-1] + ("B" if token.endswith("A") else "A")
    assert client.get(f"{API}/plans/{tfe_runs.plan_id(run_id)}/logs/{tampered}").status_code == 404


def test_an_expired_log_token_is_refused(settings):
    """A token reads until its expiry and not after."""
    issued = 1_000_000.0
    token = tfe_runs.log_token("plan-X", settings, now=issued)
    assert tfe_runs.verify_log_token("plan-X", token, settings, now=issued + 60)
    assert not tfe_runs.verify_log_token("plan-X", token, settings, now=issued + tfe_runs.LOG_URL_TTL_SECONDS + 1)
    assert not tfe_runs.verify_log_token("plan-Y", token, settings, now=issued + 60)


MINUTE = 60


def _read_log(client: TestClient, run_id: str, phase: Phase, *, issued: float) -> Response:
    """Read a phase's log with a token issued at a Unix time."""
    kind, identifier = (
        ("plans", tfe_runs.plan_id(run_id)) if phase == "plan" else ("applies", tfe_runs.apply_id(run_id))
    )
    token = tfe_runs.log_token(identifier, get_settings(), now=issued)
    return client.get(f"{API}/{kind}/{identifier}/logs/{token}", params={"limit": 65536, "offset": 0})


def _apply_log_path(run_id: str) -> str:
    """The path of a run's apply log, signed now."""
    identifier = tfe_runs.apply_id(run_id)
    return f"{API}/applies/{identifier}/logs/{tfe_runs.log_token(identifier, get_settings())}"


def _set_finished_at(run_id: str, moment: float) -> None:
    """Move a finished run's end to a Unix time."""
    repositories.runs(get_settings()).update(
        {"run_id": run_id},
        update_expression="SET finished_at = :finished",
        expression_values={":finished": datetime.fromtimestamp(moment, UTC).isoformat()},
    )


@pytest.fixture
def applying_run(auth_client: TestClient, awaiting_confirmation: dict[str, Any]) -> str:
    """The id of a run whose apply is running."""
    run_id = str(awaiting_confirmation["run_id"])
    assert auth_client.post(f"{API}/runs/{run_id}/actions/apply", content=b"{}").status_code == 202
    return run_id


@pytest.mark.usefixtures("runner_log_group")
def test_a_log_token_reads_for_as_long_as_its_plan_runs(client: TestClient, created_run: dict[str, Any]) -> None:
    """The CLI fetches one URL and streams a two hour plan from it, up to the hard limit."""
    run_id = str(created_run["run_id"])
    now = time.time()
    assert _read_log(client, run_id, "plan", issued=now - 120 * MINUTE).status_code == 200
    past_limit = now - tfe_runs.LOG_URL_TTL_SECONDS - MINUTE
    assert _read_log(client, run_id, "plan", issued=past_limit).status_code == 404


@pytest.mark.usefixtures("runner_log_group")
def test_a_log_token_reads_the_end_of_its_apply_and_then_stops(client: TestClient, applying_run: str) -> None:
    """A token issued mid-apply reads the end marker within the grace, and nothing after it."""
    now = time.time()
    issued = now - 240 * MINUTE
    assert _read_log(client, applying_run, "apply", issued=issued).status_code == 200

    runs_service.finish_run(applying_run, "applied")
    _set_finished_at(applying_run, now - MINUTE)
    ending = _read_log(client, applying_run, "apply", issued=issued)
    assert ending.status_code == 200
    assert ending.content.endswith(b"\x03")

    _set_finished_at(applying_run, now - 3 * MINUTE)
    assert _read_log(client, applying_run, "apply", issued=issued).status_code == 404
    assert _read_log(client, applying_run, "apply", issued=now - 4 * MINUTE).status_code == 404


@pytest.mark.usefixtures("runner_log_group")
def test_a_finished_phase_reads_for_fifteen_minutes_from_issue(client: TestClient, applying_run: str) -> None:
    """A token issued to read a finished log lasts fifteen minutes."""
    now = time.time()
    runs_service.finish_run(applying_run, "applied")
    _set_finished_at(applying_run, now - 60 * MINUTE)
    assert _read_log(client, applying_run, "apply", issued=now - 14 * MINUTE).status_code == 200
    assert _read_log(client, applying_run, "apply", issued=now - 16 * MINUTE).status_code == 404


@pytest.mark.usefixtures("runner_log_group")
def test_a_run_not_yet_settled_still_reads_its_end(client: TestClient, created_run: dict[str, Any]) -> None:
    """The state machine's endings carry no end time at first, and must not cut the CLI off."""
    run_id = str(created_run["run_id"])
    _errored(run_id, ASSUME_ROLE_ERROR)
    issued = time.time() - 60 * MINUTE
    assert _read_log(client, run_id, "plan", issued=issued).status_code == 200
    _set_finished_at(run_id, time.time() - 3 * MINUTE)
    assert _read_log(client, run_id, "plan", issued=issued).status_code == 404


def test_a_plan_token_ends_with_its_plan_not_its_run(
    client: TestClient, settings: Settings, awaiting_confirmation: dict[str, Any]
) -> None:
    """A plan's token closes on the transcript's time, and a later decision does not reopen it."""
    run_id = str(awaiting_confirmation["run_id"])
    s3 = boto3.client("s3", region_name=REGION)
    key = runs_service.log_key(run_id, "plan")
    s3.put_object(Bucket=ARTIFACTS_BUCKET, Key=key, Body=b"Plan: 2 to add\n")
    ended = s3.head_object(Bucket=ARTIFACTS_BUCKET, Key=key)["LastModified"].timestamp()
    issued = ended - 60 * MINUTE
    assert _read_log(client, run_id, "plan", issued=issued).status_code == 200

    token = tfe_runs.log_token(tfe_runs.plan_id(run_id), settings, now=issued)
    within, after = ended + MINUTE, ended + 3 * MINUTE
    assert tfe_runs.log_token_in_window(token, awaiting_confirmation, "plan", settings, now=within)
    assert not tfe_runs.log_token_in_window(token, awaiting_confirmation, "plan", settings, now=after)

    discarded = runs_service.finish_run(run_id, "discarded")
    discarded["finished_at"] = datetime.fromtimestamp(after, UTC).isoformat()
    assert not tfe_runs.log_token_in_window(token, discarded, "plan", settings, now=after)


def test_a_plan_without_a_transcript_ends_when_its_run_last_moved(
    settings: Settings, awaiting_confirmation: dict[str, Any]
) -> None:
    """With no transcript to date a waiting plan by, its run's last write closes the token."""
    ended = datetime.fromisoformat(awaiting_confirmation["updated_at"]).timestamp()
    token = tfe_runs.log_token("plan-X", settings, now=ended - 60 * MINUTE)
    assert tfe_runs.log_token_in_window(token, awaiting_confirmation, "plan", settings, now=ended + MINUTE)
    assert not tfe_runs.log_token_in_window(token, awaiting_confirmation, "plan", settings, now=ended + 3 * MINUTE)


def test_the_queue_routes_answer_empty(auth_client, created_run):
    """The workspace's runs list its run; the organization queue and capacity are empty."""
    workspace_id = created_run["workspace_id"]
    runs = auth_client.get(f"{API}/workspaces/{workspace_id}/runs").json()
    assert [item["id"] for item in runs["data"]] == [created_run["run_id"]]
    assert runs["meta"]["pagination"]["total-count"] == 1
    queue = auth_client.get(f"{API}/organizations/WebbPulse/runs/queue").json()
    assert queue["data"] == []
    capacity = auth_client.get(f"{API}/organizations/WebbPulse/capacity").json()["data"]
    assert capacity["type"] == "organization-capacity"
    events = auth_client.get(f"{API}/runs/{created_run['run_id']}/run-events").json()
    assert events["data"] == []


def test_an_unknown_run_is_a_json_api_404(auth_client):
    """go-tfe maps a 404 to `ErrResourceNotFound`."""
    response = auth_client.get(f"{API}/runs/run-01JQZZZZZZZZZZZZZZZZZZZZZZ")
    assert response.status_code == 404
    assert response.json()["errors"][0]["status"] == "404"


def test_reading_a_run_needs_runs_read(scoped_client, created_run):
    """The run routes keep the scopes the v1 routes hold."""

    response = scoped_client(WORKSPACES_READ).get(f"{API}/runs/{created_run['run_id']}")
    assert response.status_code == 403


def test_settings_give_an_absolute_log_url(auth_client, created_run):
    """go-tfe parses the log URL as absolute, so it carries a scheme and host."""
    url = auth_client.get(f"{API}/plans/{tfe_runs.plan_id(created_run['run_id'])}").json()["data"]["attributes"][
        "log-read-url"
    ]
    parsed = urlparse(url)
    assert parsed.scheme in ("http", "https")
    assert parsed.netloc
    assert get_settings().API_BASE_URL in url


PR_HEAD = "a" * 40
OTHER_HEAD = "b" * 40
PUSH_SHA = "c" * 40


def _vcs_run(workspace_id: str, config_version_id: str, *, plan_only: bool, **vcs: str) -> dict:
    """A run created the way the ingest consumer creates one for a commit."""
    return runs_service.create_run(
        {"workspace_id": workspace_id, "config_version_id": config_version_id, "plan_only": plan_only},
        actor=None,
        source="vcs_pr" if "head_sha" in vcs else "vcs_push",
        vcs={"repo": "octo/infra", "ref": "refs/heads/main", **vcs},
    )


def _listed_ids(auth_client, workspace_id: str, query: str) -> list[str]:
    """The run ids a filtered workspace runs list answers with."""
    response = auth_client.get(f"{API}/workspaces/{workspace_id}/runs?{query}")
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["data"]]


@pytest.mark.usefixtures("state_machine")
def test_search_commit_returns_only_that_commits_runs(auth_client, workspace, uploaded_config_version):
    """Two pull requests' runs on one workspace: each commit finds only its own run."""
    workspace_id = workspace["workspace_id"]
    config_version_id = uploaded_config_version["config_version_id"]
    first = _vcs_run(workspace_id, config_version_id, plan_only=True, sha="1" * 40, head_sha=PR_HEAD)
    second = _vcs_run(workspace_id, config_version_id, plan_only=True, sha="2" * 40, head_sha=OTHER_HEAD)

    assert _listed_ids(auth_client, workspace_id, f"search[commit]={PR_HEAD}") == [first["run_id"]]
    assert _listed_ids(auth_client, workspace_id, f"search[commit]={OTHER_HEAD}") == [second["run_id"]]
    assert _listed_ids(auth_client, workspace_id, f"search[commit]={PR_HEAD.upper()}") == [first["run_id"]]
    response = auth_client.get(f"{API}/workspaces/{workspace_id}/runs?search[commit]={PR_HEAD}").json()
    assert response["meta"]["pagination"]["total-count"] == 1
    assert response["data"][0]["attributes"]["commit-sha"] == PR_HEAD


def test_search_commit_never_matches_a_prefix_or_an_unknown_commit(
    auth_client, workspace, uploaded_config_version, created_run
):
    """A SHA prefix, an unknown SHA and a run no commit triggered all answer an empty list."""
    workspace_id = workspace["workspace_id"]
    _vcs_run(workspace_id, uploaded_config_version["config_version_id"], plan_only=True, sha="1" * 40, head_sha=PR_HEAD)

    assert _listed_ids(auth_client, workspace_id, f"search[commit]={PR_HEAD[:7]}") == []
    assert _listed_ids(auth_client, workspace_id, f"search[commit]={'d' * 40}") == []
    cli_run = auth_client.get(f"{API}/runs/{created_run['run_id']}").json()["data"]
    assert cli_run["attributes"]["commit-sha"] is None


@pytest.mark.usefixtures("state_machine")
def test_search_commit_finds_a_push_run_by_its_commit(auth_client, workspace, uploaded_config_version):
    """A push's run is for the pushed commit."""
    workspace_id = workspace["workspace_id"]
    pushed = _vcs_run(workspace_id, uploaded_config_version["config_version_id"], plan_only=False, sha=PUSH_SHA)

    assert _listed_ids(auth_client, workspace_id, f"search[commit]={PUSH_SHA}") == [pushed["run_id"]]


def test_filter_operation_narrows_by_operation(auth_client, workspace, uploaded_config_version, created_run):
    """`filter[operation]` takes go-tfe's operation names, comma separated."""
    workspace_id = workspace["workspace_id"]
    speculative = _vcs_run(
        workspace_id, uploaded_config_version["config_version_id"], plan_only=True, sha="1" * 40, head_sha=PR_HEAD
    )

    assert _listed_ids(auth_client, workspace_id, "filter[operation]=plan_only") == [speculative["run_id"]]
    assert _listed_ids(auth_client, workspace_id, "filter[operation]=plan_and_apply") == [created_run["run_id"]]
    assert set(_listed_ids(auth_client, workspace_id, "filter[operation]=plan_only,plan_and_apply")) == {
        speculative["run_id"],
        created_run["run_id"],
    }
    assert _listed_ids(auth_client, workspace_id, "filter[operation]=destroy") == []
    assert _listed_ids(auth_client, workspace_id, f"search[commit]={PR_HEAD}&filter[operation]=plan_and_apply") == []


def test_filter_status_narrows_by_hcp_status(auth_client, workspace, uploaded_config_version, created_run):
    """`filter[status]` matches the status the run reads as, so a queued run reads `pending`."""
    workspace_id = workspace["workspace_id"]
    queued = _vcs_run(workspace_id, uploaded_config_version["config_version_id"], plan_only=False, sha=PUSH_SHA)
    active = tfe_runs.run_status(runs_service.get_run(created_run["run_id"]))

    assert active != "pending"
    assert _listed_ids(auth_client, workspace_id, "filter[status]=pending") == [queued["run_id"]]
    assert _listed_ids(auth_client, workspace_id, f"filter[status]={active}") == [created_run["run_id"]]
    assert set(_listed_ids(auth_client, workspace_id, f"filter[status]=pending,{active}")) == {
        queued["run_id"],
        created_run["run_id"],
    }
