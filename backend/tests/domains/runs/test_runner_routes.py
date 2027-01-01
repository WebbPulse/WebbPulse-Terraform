"""The routes the runner owns, and the token that gates them.

The bundle carries decrypted sensitive variables and, on an apply, the run
role's unrestricted session keys, so the gate is the security boundary of this domain
and is tested from every angle a caller could come at it.
"""

import fnmatch
import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from fastapi.testclient import TestClient

from app.common.composition import settings as settings_module
from app.common.core.auth import RUNNER_SCOPE
from app.common.db import repositories
from app.common.policies import results as policy_results
from app.common.policies.run_policies import NO_USABLE_VERSION
from app.common.policies.sets import bundle_key, find_version_row
from app.domains.runs import phase_tasks, run_options, vending
from app.domains.runs import service as runs_service
from tests.conftest import ARTIFACTS_BUCKET, REGION, STATE_KMS_KEY_ARN, WORKSPACE_PAYLOAD, mint_key, runner_token
from tests.domains.policies.test_effective_policy_sets import _attach, _set, _upload

BASE = "/api/v1/runs"
TASK_TOKEN = "phase-task-token"  # noqa: S105


class RecordingStepFunctions:
    """Records the task outcomes the phase result route sends."""

    def __init__(self) -> None:
        self.successes: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []
        self.heartbeats: list[dict[str, Any]] = []
        self.heartbeat_error = ""

    def send_task_success(self, **kwargs: Any) -> None:
        """Record a success."""
        self.successes.append(kwargs)

    def send_task_failure(self, **kwargs: Any) -> None:
        """Record a failure."""
        self.failures.append(kwargs)

    def send_task_heartbeat(self, **kwargs: Any) -> None:
        """Record a heartbeat, or refuse it with the configured error code."""

        if self.heartbeat_error:
            raise ClientError({"Error": {"Code": self.heartbeat_error, "Message": "no"}}, "SendTaskHeartbeat")
        self.heartbeats.append(kwargs)


@pytest.fixture
def stepfunctions(monkeypatch):
    """The phase's task token resolves to a fixed one and its outcome is recorded."""
    recorder = RecordingStepFunctions()
    monkeypatch.setattr(phase_tasks, "phase_token", lambda *_args, **_kwargs: TASK_TOKEN)
    monkeypatch.setattr(phase_tasks, "_stepfunctions", lambda *_args, **_kwargs: recorder)
    return recorder


class RecordingSTS:
    """Records every AssumeRole the bundle route makes and returns distinct keys per role."""

    def __init__(self, requests: list[dict[str, Any]], refuse: str = "") -> None:
        self.requests = requests
        self.refuse = refuse

    def assume_role(self, **kwargs: Any) -> dict[str, Any]:
        """Record the request and hand back keys named after the role."""

        self.requests.append(kwargs)
        if self.refuse and kwargs["RoleArn"] == self.refuse:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "not trusted"}}, "AssumeRole")
        name = kwargs["RoleArn"].rsplit("/", 1)[-1]
        return {
            "Credentials": {
                "AccessKeyId": f"ASIA-{name}",
                "SecretAccessKey": f"secret-{name}",
                "SessionToken": f"token-{name}",
                "Expiration": "2026-09-26T13:00:00Z",
            }
        }


@pytest.fixture
def sts_requests(monkeypatch):
    """The AssumeRole requests the bundle route makes, answered without AWS."""
    requests: list[dict[str, Any]] = []
    monkeypatch.setattr(vending, "_sts", lambda *_args, **_kwargs: RecordingSTS(requests))
    return requests


def test_the_bundle_needs_a_token(client, created_run):
    """No credential at all is a 401, not an anonymous bundle."""
    assert client.get(f"{BASE}/{created_run['run_id']}/bundle").status_code == 401


def test_a_human_scope_cannot_open_the_bundle(auth_client, created_run):
    """A person's key, however scoped, is not a run token.

    The bundle decrypts sensitive variables, so no human scope opens it. Only the
    run's own minted token does.
    """
    response = auth_client.get(f"{BASE}/{created_run['run_id']}/bundle")
    assert response.status_code == 401


@pytest.mark.usefixtures("state_machine")
def test_another_runs_token_cannot_open_this_bundle(app, auth_client, workspace, uploaded_config_version, created_run):
    """A run token is bound to its own run and no other.

    Without the binding check any runner token would be a master key to every
    run's variables, since all of them carry the same `runner` scope.
    """
    other = auth_client.post(
        BASE,
        json={
            "workspace_id": workspace["workspace_id"],
            "config_version_id": uploaded_config_version["config_version_id"],
            "plan_only": False,
        },
    ).json()
    runs_service.finish_run(created_run["run_id"], "applied")
    assert runs_service.get_run(other["run_id"])["status"] == "planning"
    token = mint_key(RUNNER_SCOPE, user_id=other["run_id"])

    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as runner:
        response = runner.get(f"{BASE}/{created_run['run_id']}/bundle")
    assert response.status_code == 401


def test_a_key_without_the_runner_scope_is_refused(app, created_run):
    """A `wpk_` key minted with other scopes cannot stand in for a run token."""
    token = mint_key("runs:read", "runs:write", "runs:apply")
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as caller:
        response = caller.get(f"{BASE}/{created_run['run_id']}/bundle")
    assert response.status_code == 401


def test_a_garbage_token_is_refused(app, created_run):
    """An unparseable bearer is a 401."""
    with TestClient(app, headers={"Authorization": "Bearer wpk_not-a-real-key"}) as caller:
        response = caller.get(f"{BASE}/{created_run['run_id']}/bundle")
    assert response.status_code == 401


def test_the_bundle_carries_the_engine_and_the_config(runner_client, created_run, workspace):
    """The runner gets what it needs to fetch and run the configuration."""
    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()
    assert body["run_id"] == created_run["run_id"]
    assert body["engine"] == workspace["engine"]
    assert body["engine_version"] == workspace["engine_version"]
    assert body["config_url"].startswith("https://")
    assert body["run_role_arn"] == workspace["run_role_arn"]


def test_the_bundle_says_whether_the_plan_destroys(runner_client, created_run):
    """An ordinary run's bundle carries `is_destroy` false."""
    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()
    assert body["is_destroy"] is False


@pytest.mark.usefixtures("state_machine")
def test_a_destroy_runs_bundle_asks_for_a_destroy_plan(app, auth_client, workspace, uploaded_config_version):
    """The runner learns to plan `-destroy` from the bundle alone."""
    created = auth_client.post(
        BASE,
        json={
            "workspace_id": workspace["workspace_id"],
            "config_version_id": uploaded_config_version["config_version_id"],
            "is_destroy": True,
        },
    ).json()
    with TestClient(app, headers={"Authorization": f"Bearer {runner_token(created['run_id'])}"}) as runner:
        body = runner.get(f"{BASE}/{created['run_id']}/bundle").json()
    assert body["is_destroy"] is True
    assert body["phase"] == "plan"


@pytest.mark.usefixtures("state_machine")
def test_a_runs_options_reach_its_bundle(app, workspace, uploaded_config_version):
    """Targets, replacements, refresh flags and run variables travel from the create to the runner."""
    created = runs_service.create_run(
        {
            "workspace_id": workspace["workspace_id"],
            "config_version_id": uploaded_config_version["config_version_id"],
            "target_addrs": ["null_resource.a"],
            "replace_addrs": ["terraform_data.b"],
            "refresh": False,
            "run_variables": {"size": "3", "names": '["a", "b"]'},
        },
        actor=None,
    )
    stored = runs_service.get_run(created["run_id"])
    assert "run_variables" not in stored
    assert stored[run_options.KEYS_ATTRIBUTE] == ["names", "size"]
    assert '["a", "b"]' not in json.dumps(runs_service.render_run(stored))
    with TestClient(app, headers={"Authorization": f"Bearer {runner_token(created['run_id'])}"}) as runner:
        body = runner.get(f"{BASE}/{created['run_id']}/bundle").json()
    assert body["target_addrs"] == ["null_resource.a"]
    assert body["replace_addrs"] == ["terraform_data.b"]
    assert body["refresh"] is False
    assert body["refresh_only"] is False
    assert body["run_variables"] == {"size": "3", "names": '["a", "b"]'}


def test_an_ordinary_bundle_carries_default_run_options(runner_client, created_run):
    """A run created without options plans exactly as before."""
    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()
    assert body["target_addrs"] == []
    assert body["replace_addrs"] == []
    assert body["refresh"] is True
    assert body["run_variables"] == {}


@pytest.mark.usefixtures("state_machine")
@pytest.mark.parametrize(
    "options",
    [
        {"target_addrs": ["a\n-destroy"]},
        {"target_addrs": "null_resource.a"},
        {"replace_addrs": [""]},
        {"refresh": "no"},
        {"run_variables": {"bad name": "1"}},
        {"run_variables": {"size": "1)\nother = (2"}},
    ],
)
def test_malformed_run_options_are_refused(workspace, uploaded_config_version, options):
    """An option that is not one clean flag value never reaches a row."""
    with pytest.raises(run_options.InvalidRunOptionsError):
        runs_service.create_run(
            {
                "workspace_id": workspace["workspace_id"],
                "config_version_id": uploaded_config_version["config_version_id"],
                **options,
            },
            actor=None,
        )


def test_the_bundle_backend_points_at_the_workspace_state(runner_client, created_run, workspace):
    """The backend points at this workspace's state key under the KMS key.

    The runner writes these four values straight into the S3 backend override
    and always adds `use_lockfile = true`, which is the only thing stopping two
    runs from writing the same state.
    """
    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()
    backend = body["backend"]
    assert backend["key"] == f"workspaces/{workspace['workspace_id']}/terraform.tfstate"
    assert backend["bucket"]
    assert backend["region"]
    assert backend["kms_key_id"] == STATE_KMS_KEY_ARN


def test_the_bundle_refuses_to_serve_an_empty_kms_key(created_run, settings, monkeypatch):
    """An unset `STATE_KMS_KEY_ARN` fails here rather than at `terraform init`.

    The runner copies the value into the backend override verbatim, and terraform
    rejects an empty `kms_key_id`, so a deployment that never set the variable
    would otherwise only surface as a failed init inside every run.
    """
    monkeypatch.setattr(settings, "STATE_KMS_KEY_ARN", "")
    with pytest.raises(runs_service.StateKmsKeyMissingError):
        runs_service.run_bundle(created_run["run_id"], settings=settings)


def test_the_bundle_carries_decrypted_variables(auth_client, runner_client, created_run, workspace):
    """A sensitive value reaches the runner in the clear, split by category.

    This is the one place a sealed value is opened, and the reason the route is
    gated by a run token rather than a human scope.
    """
    workspace_id = workspace["workspace_id"]
    auth_client.put(
        f"/api/v1/workspaces/{workspace_id}/variables/secret_token",
        json={"value": "super-secret", "category": "env", "sensitive": True},
    )
    auth_client.put(
        f"/api/v1/workspaces/{workspace_id}/variables/region",
        json={"value": "us-west-2", "category": "terraform", "sensitive": False},
    )
    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()
    assert body["environment_variables"]["secret_token"] == "super-secret"  # noqa: S105
    assert body["terraform_variables"]["region"] == "us-west-2"


def _put_variable(auth_client, workspace_id: str, key: str, **body: Any) -> None:
    """Store one workspace variable through the API."""
    response = auth_client.put(f"/api/v1/workspaces/{workspace_id}/variables/{key}", json=body)
    assert response.status_code in (200, 201), response.text


def test_the_bundle_flags_exactly_the_sensitive_variables(auth_client, runner_client, created_run, workspace):
    """Sensitive keys are listed by category, HCL ones under terraform, and plain values are left unflagged."""
    workspace_id = workspace["workspace_id"]
    _put_variable(auth_client, workspace_id, "db_password", value="hunter22", category="terraform", sensitive=True)
    _put_variable(
        auth_client, workspace_id, "secrets", value='{ a = "one" }', category="terraform", hcl=True, sensitive=True
    )
    _put_variable(auth_client, workspace_id, "GITHUB_TOKEN", value="ghs_example", category="env", sensitive=True)
    _put_variable(auth_client, workspace_id, "environment", value="staging", category="terraform", sensitive=False)
    _put_variable(auth_client, workspace_id, "tags", value='{ env = "staging" }', category="terraform", hcl=True)
    _put_variable(auth_client, workspace_id, "TF_LOG", value="full", category="env", sensitive=False)

    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()

    assert body["sensitive_variables"] == {"terraform": ["db_password", "secrets"], "env": ["GITHUB_TOKEN"]}
    assert body["terraform_variables"]["environment"] == "staging"
    assert body["hcl_variables"]["secrets"] == '{ a = "one" }'


def test_the_bundle_flags_a_variable_made_sensitive_after_it_was_plain(
    auth_client, runner_client, created_run, workspace
):
    """The flag is read with the value, so a variable turned sensitive is flagged on the next bundle."""
    workspace_id = workspace["workspace_id"]
    _put_variable(auth_client, workspace_id, "api_key_id", value="abcd1234", category="terraform", sensitive=False)
    before = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()["sensitive_variables"]
    _put_variable(auth_client, workspace_id, "api_key_id", value="abcd1234", category="terraform", sensitive=True)

    after = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()["sensitive_variables"]

    assert before == {"terraform": [], "env": []}
    assert after == {"terraform": ["api_key_id"], "env": []}


def test_every_bundled_variable_is_flagged_unless_stored_plain(auth_client, runner_client, created_run, workspace):
    """No key reaches the runner unflagged without a plain row behind it, so nothing unknown is unmasked."""
    workspace_id = workspace["workspace_id"]
    _put_variable(auth_client, workspace_id, "region", value="us-west-2", category="terraform", sensitive=False)
    _put_variable(auth_client, workspace_id, "sealed", value="s3cr3t-value", category="terraform", sensitive=True)
    _put_variable(auth_client, workspace_id, "SEALED_ENV", value="s3cr3t-env", category="env", sensitive=True)
    _put_variable(
        auth_client, workspace_id, "sealed_hcl", value='["x"]', category="terraform", hcl=True, sensitive=True
    )

    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()
    listed = {
        item["key"]: item for item in auth_client.get(f"/api/v1/workspaces/{workspace_id}/variables").json()["items"]
    }
    flags = body["sensitive_variables"]

    for key in [*body["terraform_variables"], *body["hcl_variables"]]:
        assert (key in flags["terraform"]) is bool(listed[key]["sensitive"])
    for key in body["environment_variables"]:
        assert (key in flags["env"]) is bool(listed[key]["sensitive"])
    assert set(flags["terraform"]) == {"sealed", "sealed_hcl"}
    assert flags["env"] == ["SEALED_ENV"]


def test_the_bundle_carries_only_the_read_direction(runner_client, created_run):
    """The bundle mints the plan download and no upload.

    An upload's URL signs the exact `Content-Length` the client will send, which
    is unknown when the bundle is built, so a put url here could only be signed
    for a ceiling and S3 would refuse every real PUT against it.
    """
    artifacts = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()["artifacts"]
    assert artifacts["plan_get_url"].startswith("https://")
    assert set(artifacts) == {"plan_get_url", "workdir_get_url"}
    assert artifacts["workdir_get_url"] is None


def test_an_apply_bundle_carries_the_planned_working_directory(auth_client, runner_client, awaiting_confirmation):
    """The apply restores the working directory its plan archived, and a plan never
    reads one, so only an applying run whose plan left the archive is given its URL."""

    run_id = awaiting_confirmation["run_id"]
    auth_client.post(f"{BASE}/{run_id}/confirm")
    missing = runner_client.get(f"{BASE}/{run_id}/bundle").json()["artifacts"]
    assert missing["workdir_get_url"] is None

    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=runs_service.workdir_key(run_id), Body=b"workdir"
    )
    applying = runner_client.get(f"{BASE}/{run_id}/bundle").json()["artifacts"]
    assert f"runs/{run_id}/workdir.tar.gz" in applying["workdir_get_url"]


def test_a_bundle_without_attached_sets_carries_none(runner_client, created_run):
    """An empty list tells the runner to evaluate nothing."""
    assert runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()["policy_sets"] == []


def test_a_plan_bundle_carries_the_attached_policy_sets(auth_client, runner_client, created_run, workspace):
    """The runner gets every field it judges with, and a URL for the version the upload settled on."""
    policies = [{"name": "deny", "query": "data.terraform.deny", "enforcement-level": "mandatory"}]
    policy_set_id = _set(auth_client, "guard", policies=policies, **{"policies-path": "opa"})
    _attach(auth_client, policy_set_id, "workspaces", workspace["workspace_id"])
    version_id = _upload(auth_client, policy_set_id)

    (entry,) = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()["policy_sets"]
    source = urlparse(entry.pop("source_url"))
    assert source.path.endswith(bundle_key(policy_set_id, version_id))
    assert parse_qs(source.query)["versionId"] == [find_version_row(version_id)["object_version_id"]]
    (lifetime,) = parse_qs(source.query)["X-Amz-Expires"]
    assert int(lifetime) <= 900
    assert entry == {
        "policy_set_id": policy_set_id,
        "name": "guard",
        "overridable": False,
        "policies": [{"name": "deny", "query": "data.terraform.deny", "enforcement_level": "hard-mandatory"}],
        "policies_path": "opa",
        "policy_tool_version": "",
        "unavailable_reason": "",
    }


def test_a_plan_bundle_leaves_out_a_set_attached_to_another_workspace(
    auth_client, runner_client, created_run, workspace
):
    """A run token reads only the policies its own workspace is judged by."""
    payload = {**WORKSPACE_PAYLOAD, "name": "another-workspace"}
    other = auth_client.post("/api/v1/workspaces", json=payload)
    assert other.status_code == 201, other.text
    mine = _set(auth_client, "mine")
    theirs = _set(auth_client, "theirs")
    _attach(auth_client, mine, "workspaces", workspace["workspace_id"])
    _attach(auth_client, theirs, "workspaces", other.json()["workspace_id"])
    _upload(auth_client, theirs)
    bundle = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle")
    assert [entry["policy_set_id"] for entry in bundle.json()["policy_sets"]] == [mine]
    assert theirs not in bundle.text


def test_a_set_with_no_bundle_still_reaches_the_runner(auth_client, runner_client, created_run, workspace):
    """An attached set that cannot be fetched travels with the reason, so its policies fail rather than vanish."""
    policy_set_id = _set(auth_client, "empty")
    _attach(auth_client, policy_set_id, "workspaces", workspace["workspace_id"])
    (entry,) = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()["policy_sets"]
    assert entry["source_url"] is None
    assert entry["unavailable_reason"] == NO_USABLE_VERSION


def test_an_apply_bundle_carries_no_policy_sets(auth_client, runner_client, awaiting_confirmation, workspace):
    """The plan was already judged, so the apply is not."""
    policy_set_id = _set(auth_client, "guard")
    _attach(auth_client, policy_set_id, "workspaces", workspace["workspace_id"])
    run_id = awaiting_confirmation["run_id"]
    auth_client.post(f"{BASE}/{run_id}/confirm")
    bundle = runner_client.get(f"{BASE}/{run_id}/bundle").json()
    assert bundle["phase"] == "apply"
    assert bundle["policy_sets"] == []


def test_a_plan_bundle_never_carries_a_working_directory(runner_client, created_run):
    """A plan builds its working directory, even when an earlier archive is in the bucket."""

    run_id = created_run["run_id"]
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=runs_service.workdir_key(run_id), Body=b"workdir"
    )
    planning = runner_client.get(f"{BASE}/{run_id}/bundle").json()["artifacts"]
    assert planning["workdir_get_url"] is None


def test_the_workdir_upload_is_a_plan_artifact(auth_client, runner_client, created_run, awaiting_confirmation):
    """Only a planning run may write the working directory archive, so an apply cannot
    replace what a later apply of the same run would restore."""
    body = runner_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": "workdir", "size_bytes": 64},
    ).json()
    assert f"runs/{created_run['run_id']}/workdir.tar.gz" in body["url"]
    assert body["headers"]["Content-Type"] == "application/gzip"

    run_id = awaiting_confirmation["run_id"]
    auth_client.post(f"{BASE}/{run_id}/confirm")
    refused = runner_client.post(
        f"{BASE}/{run_id}/artifact-uploads",
        json={"artifact": "workdir", "size_bytes": 64},
    )
    assert refused.status_code == 422


def test_the_policy_results_upload_is_a_plan_artifact(auth_client, runner_client, created_run, awaiting_confirmation):
    """Only a planning run writes its policy results, so an apply cannot replace the verdict it was confirmed on."""
    body = runner_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": "policy_results", "size_bytes": 64},
    ).json()
    assert f"runs/{created_run['run_id']}/policy-results.json" in body["url"]
    assert body["headers"]["Content-Type"] == "application/json"

    run_id = awaiting_confirmation["run_id"]
    auth_client.post(f"{BASE}/{run_id}/confirm")
    refused = runner_client.post(
        f"{BASE}/{run_id}/artifact-uploads",
        json={"artifact": "policy_results", "size_bytes": 64},
    )
    assert refused.status_code == 422


def test_an_artifact_upload_is_signed_for_the_declared_size(runner_client, created_run):
    """The route hands back a URL and the headers its signature requires."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": "plan", "size_bytes": 4096},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["url"].startswith("https://")
    assert f"runs/{created_run['run_id']}/plan.tfplan" in body["url"]
    assert body["headers"]["Content-Type"] == "application/octet-stream"
    assert body["headers"]["Content-Length"] == "4096"
    assert body["expires_in"] == runs_service.ARTIFACT_URL_TTL


@pytest.mark.parametrize(
    ("artifact", "key", "content_type"),
    [
        ("plan", "plan.tfplan", "application/octet-stream"),
        ("plan_json", "plan.json", "application/json"),
        ("log", "plan.log", "text/plain"),
        ("live_log", "plan.live.log", "text/plain"),
    ],
)
def test_each_artifact_kind_has_its_own_key_and_type(runner_client, created_run, artifact, key, content_type):
    """Each kind signs its own key and its content type."""
    body = runner_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": artifact, "size_bytes": 128},
    ).json()
    assert f"runs/{created_run['run_id']}/{key}" in body["url"]
    assert body["headers"]["Content-Type"] == content_type


@pytest.mark.parametrize(("artifact", "suffix"), [("log", "log"), ("live_log", "live.log")])
def test_the_log_upload_key_is_per_phase(  # noqa: PLR0913, PLR0917
    auth_client: TestClient,
    runner_client: TestClient,
    created_run: dict[str, Any],
    awaiting_confirmation: dict[str, Any],
    artifact: str,
    suffix: str,
) -> None:
    """A plan and an apply upload to different keys, so neither overwrites the other.

    Both transcripts have to survive, because the plan's output is the evidence
    the apply was confirmed against. The phase comes from the run's status, so a
    plan-phase runner cannot ask for the apply key.
    """
    plan = runner_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": artifact, "size_bytes": 64},
    ).json()
    assert f"runs/{created_run['run_id']}/plan.{suffix}" in plan["url"]

    run_id = awaiting_confirmation["run_id"]
    auth_client.post(f"{BASE}/{run_id}/confirm")
    apply = runner_client.post(
        f"{BASE}/{run_id}/artifact-uploads",
        json={"artifact": artifact, "size_bytes": 64},
    ).json()
    assert f"runs/{run_id}/apply.{suffix}" in apply["url"]


def test_the_outputs_upload_is_an_apply_artifact(auth_client, runner_client, created_run, awaiting_confirmation):
    """The applied outputs have their own key, and only an applying run may write it."""
    refused = runner_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": "outputs_json", "size_bytes": 64},
    )
    assert refused.status_code == 422

    run_id = awaiting_confirmation["run_id"]
    auth_client.post(f"{BASE}/{run_id}/confirm")
    body = runner_client.post(
        f"{BASE}/{run_id}/artifact-uploads",
        json={"artifact": "outputs_json", "size_bytes": 64},
    ).json()
    assert f"runs/{run_id}/outputs.json" in body["url"]
    assert body["headers"]["Content-Type"] == "application/json"


@pytest.mark.parametrize(
    ("artifact", "size_bytes"),
    [
        ("plan", 500_000_001),
        ("plan_json", 500_000_001),
        ("log", 50_000_001),
        ("workdir", 500_000_001),
        ("policy_results", 10_000_001),
    ],
)
def test_an_upload_above_the_ceiling_is_413(runner_client, created_run, artifact, size_bytes):
    """A size past the artifact's ceiling is refused rather than signed.

    The ceiling is the only bound on what a signed URL can park in the bucket,
    since S3 enforces the declared length and nothing else.
    """
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": artifact, "size_bytes": size_bytes},
    )
    assert response.status_code == 413
    assert str(size_bytes) in response.json()["message"]


def test_a_zero_size_upload_is_422(runner_client, created_run):
    """Nothing to upload is not an upload, and `presigned_put` refuses it anyway."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": "plan", "size_bytes": 0},
    )
    assert response.status_code == 422


def test_an_unknown_artifact_kind_is_422(runner_client, created_run):
    """Only the three kinds the runner uploads are accepted."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": "state", "size_bytes": 128},
    )
    assert response.status_code == 422


def test_an_artifact_upload_needs_a_token(client, created_run):
    """No credential at all is a 401, not a signed URL into the artifacts bucket."""
    response = client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": "plan", "size_bytes": 128},
    )
    assert response.status_code == 401


def test_a_human_scope_cannot_mint_an_artifact_upload(auth_client, created_run):
    """A person's key is not a run token here either.

    A signed PUT over a run's plan key would let a caller replace the plan an
    apply is about to run, so the gate is the run's own token.
    """
    response = auth_client.post(
        f"{BASE}/{created_run['run_id']}/artifact-uploads",
        json={"artifact": "plan", "size_bytes": 128},
    )
    assert response.status_code == 401


def test_a_token_cannot_mint_an_upload_for_another_run(runner_client):
    """A token refuses an id that is not its own run, present or not."""
    response = runner_client.post(
        f"{BASE}/run-01JBQ0000000000000000000AA/artifact-uploads",
        json={"artifact": "plan", "size_bytes": 128},
    )
    assert response.status_code == 401


def test_the_bundle_vends_the_run_role_through_the_vending_role(
    runner_client, created_run, workspace, sts_requests, settings
):
    """The API assumes the vending role, then the run role with the workspace id as the external id.

    The runner receives keys, never a role it could assume itself, so nothing a
    plan runs can reach another workspace's role through the task.
    """
    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()
    vending_request, run_role_request, state_request = sts_requests
    assert vending_request["RoleArn"] == settings.RUN_CREDENTIALS_ROLE_ARN
    assert run_role_request["RoleArn"] == workspace["run_role_arn"]
    assert run_role_request["ExternalId"] == workspace["workspace_id"]
    assert run_role_request["DurationSeconds"] == 3600
    assert run_role_request["RoleSessionName"] == f"{created_run['run_id']}-plan@{workspace['name']}"
    assert state_request["RoleArn"] == settings.RUN_STATE_ROLE_ARN
    assert state_request["RoleSessionName"] == f"{created_run['run_id']}-plan"
    assert "ExternalId" not in state_request
    role_name = workspace["run_role_arn"].rsplit("/", 1)[-1]
    assert body["run_role_arn"] == workspace["run_role_arn"]
    assert body["aws_credentials"]["access_key_id"] == f"ASIA-{role_name}"
    state_name = settings.RUN_STATE_ROLE_ARN.rsplit("/", 1)[-1]
    assert body["backend"]["credentials"]["access_key_id"] == f"ASIA-{state_name}"
    assert "run_role" not in body


def test_the_plan_phase_gets_a_read_only_session(runner_client, created_run, sts_requests):
    """A planning run's workspace session is ReadOnlyAccess, and its state keys only take the lock.

    A plan that could write is the whole risk being designed out here: the
    read-only session is what makes an unreviewed plan safe to run.
    """
    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle").json()
    assert body["phase"] == "plan"
    run_role_request, state_request = sts_requests[1], sts_requests[2]
    assert run_role_request["PolicyArns"] == [{"arn": "arn:aws:iam::aws:policy/ReadOnlyAccess"}]
    run_role_sids = {statement["Sid"] for statement in json.loads(run_role_request["Policy"])["Statement"]}
    assert run_role_sids == {"PlanReadSecretValues", "PlanDecryptViaSecretsAndSsm", "PlanReadsReadOnlyAccessOmits"}
    sids = {statement["Sid"] for statement in json.loads(state_request["Policy"])["Statement"]}
    assert sids == {"WorkspaceStateReads", "WorkspaceStateLocks", "ListWorkspaceState", "StateEncryption"}


def test_the_state_keys_are_scoped_to_the_workspace_prefix(runner_client, created_run, workspace, sts_requests):
    """The state session reaches only `workspaces/<id>/`, so another workspace's state is out of reach."""
    runner_client.get(f"{BASE}/{created_run['run_id']}/bundle")
    document = json.loads(sts_requests[2]["Policy"])
    prefix = f"workspaces/{workspace['workspace_id']}/"
    for statement in document["Statement"]:
        if statement["Sid"] == "ListWorkspaceState":
            assert statement["Condition"]["StringLike"]["s3:prefix"] == [f"{prefix}*"]
        elif statement["Sid"] != "StateEncryption":
            assert all(f"/{prefix}" in resource for resource in statement["Resource"])


def test_the_apply_phase_gets_an_unrestricted_session(auth_client, runner_client, awaiting_confirmation, sts_requests):
    """An applying run needs to make the changes its plan described, and to write its state."""
    run_id = awaiting_confirmation["run_id"]
    auth_client.post(f"{BASE}/{run_id}/confirm")
    body = runner_client.get(f"{BASE}/{run_id}/bundle").json()
    assert body["phase"] == "apply"
    run_role_request, state_request = sts_requests[-2], sts_requests[-1]
    assert "PolicyArns" not in run_role_request
    assert "Policy" not in run_role_request
    sids = {statement["Sid"] for statement in json.loads(state_request["Policy"])["Statement"]}
    assert "WorkspaceStateWrites" in sids


def test_the_phase_comes_from_the_status_not_the_caller(runner_client, created_run, sts_requests):
    """A plan-phase runner cannot request the apply session by asking for it.

    Deriving the phase from the stored status closes the escalation where a
    compromised plan runner asks for unrestricted keys.
    """
    body = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle", params={"phase": "apply"}).json()
    assert body["phase"] == "plan"
    assert sts_requests[1]["PolicyArns"] == [{"arn": "arn:aws:iam::aws:policy/ReadOnlyAccess"}]


def test_a_run_role_that_refuses_the_vending_role_is_409(runner_client, created_run, workspace, monkeypatch):
    """The refusal is the run role check's failure, which the runner reports as `AssumeRoleFailed`."""
    requests: list[dict[str, Any]] = []
    refusing = RecordingSTS(requests, refuse=workspace["run_role_arn"])
    monkeypatch.setattr(vending, "_sts", lambda *_args, **_kwargs: refusing)
    response = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle")
    assert response.status_code == 409
    assert response.json()["error_code"] == "RUN_ROLE_ASSUME_FAILED"
    assert "secret" not in response.text


def test_run_role_sessions_carry_the_session_tags(runner_client, created_run, workspace, sts_requests):
    """The run role session is tagged with the phase, organization, project and workspace; the others are not."""
    runner_client.get(f"{BASE}/{created_run['run_id']}/bundle")
    vending_request, run_role_request, state_request = sts_requests
    assert run_role_request["Tags"] == [
        {"Key": "run_phase", "Value": "plan"},
        {"Key": "organization", "Value": "WebbPulse"},
        {"Key": "project", "Value": "prj-default"},
        {"Key": "workspace", "Value": workspace["workspace_id"]},
    ]
    assert "Tags" not in vending_request
    assert "Tags" not in state_request


class TagRefusingSTS(RecordingSTS):
    """Refuses any tagged request for one role, as a trust without `sts:TagSession` does."""

    def __init__(self, requests: list[dict[str, Any]], refuses_tags: str) -> None:
        super().__init__(requests)
        self.refuses_tags = refuses_tags

    def assume_role(self, **kwargs: Any) -> dict[str, Any]:
        """Refuse a tagged request for the role, answer everything else."""

        if kwargs["RoleArn"] == self.refuses_tags and "Tags" in kwargs:
            self.requests.append(kwargs)
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "not trusted"}}, "AssumeRole")
        return super().assume_role(**kwargs)


def test_a_trust_without_tag_session_is_refused_without_an_untagged_retry(
    runner_client, created_run, workspace, monkeypatch
):
    """A role whose trust refuses session tags fails the run role check rather than taking an untagged session."""
    requests: list[dict[str, Any]] = []
    refusing = TagRefusingSTS(requests, refuses_tags=workspace["run_role_arn"])
    monkeypatch.setattr(vending, "_sts", lambda *_args, **_kwargs: refusing)
    response = runner_client.get(f"{BASE}/{created_run['run_id']}/bundle")
    assert response.status_code == 409
    assert response.json()["error_code"] == "RUN_ROLE_ASSUME_FAILED"
    attempts = [request for request in requests if request["RoleArn"] == workspace["run_role_arn"]]
    assert len(attempts) == 1
    assert "Tags" in attempts[0]


def test_vending_without_a_vending_role_raises(created_run, settings, monkeypatch):
    """The service refuses outright, so no code path falls back to the runner's own role."""
    monkeypatch.setattr(settings, "RUN_CREDENTIALS_ROLE_ARN", "")
    with pytest.raises(vending.VendingUnavailableError):
        runs_service.run_bundle(created_run["run_id"], settings=settings)


def test_a_token_cannot_open_a_bundle_for_another_id(runner_client):
    """A token refuses an id that is not its own run, present or not.

    The binding check runs before the lookup, so an absent run is a 401 rather
    than a 404: the gate does not confirm which run ids exist.
    """
    assert runner_client.get(f"{BASE}/run-01JBQ0000000000000000000AA/bundle").status_code == 401


def test_the_phase_result_needs_a_token(client, created_run):
    """Reporting a phase without a run token is a 401."""
    response = client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 0, "changes": {"add": 0, "change": 0, "destroy": 0}, "error": ""},
    )
    assert response.status_code == 401


def test_a_human_scope_cannot_report_a_phase(auth_client, created_run):
    """A person cannot report a plan result and skip the runner.

    Otherwise a caller with `runs:write` could report a no-change plan and walk
    the run to a terminal status without anything having run.
    """
    response = auth_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 0, "changes": {"add": 0, "change": 0, "destroy": 0}, "error": ""},
    )
    assert response.status_code == 401


def _assert_opens_to_confirmation(run_id: str) -> None:
    """The run awaits its confirmation once the state machine's task token lands."""
    assert runs_service.store_confirm_task_token(run_id, TASK_TOKEN)["status"] == "awaiting_confirmation"


def test_the_runner_reports_a_plan_result(runner_client, created_run, stepfunctions):
    """The runner's own token advances the run, and the API completes the phase's task for it."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 0, "changes": {"add": 1, "change": 0, "destroy": 0}, "error": ""},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["run_id"] == created_run["run_id"]
    assert body["status"] == "planned"
    _assert_opens_to_confirmation(created_run["run_id"])
    assert stepfunctions.failures == []
    (success,) = stepfunctions.successes
    assert success["taskToken"] == TASK_TOKEN
    assert json.loads(success["output"]) == {
        "exit_code": 0,
        "changes": {"add": 1, "change": 0, "destroy": 0},
        "has_changes": True,
    }


def test_the_runner_reports_a_plan_changing_only_outputs(runner_client, created_run, stepfunctions):
    """An outputs only plan parks for its apply and tells the state machine it has changes."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={
            "run_id": created_run["run_id"],
            "phase": "plan",
            "exit_code": 0,
            "changes": {"add": 0, "change": 0, "destroy": 0},
            "has_changes": True,
            "error": None,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "planned"
    _assert_opens_to_confirmation(created_run["run_id"])
    (success,) = stepfunctions.successes
    assert json.loads(success["output"])["has_changes"] is True


@pytest.mark.usefixtures("stepfunctions")
def test_the_runner_reports_the_payload_it_actually_sends(runner_client, created_run):
    """The runner's literal payload is accepted, null error and extra fields and all.

    The runner posts its own `PhaseResult`, which carries `run_id` that the route
    ignores and, on a clean phase, `error` as null.
    A schema that rejected null ended every successful plan as a 422 and so as
    an errored run.
    """
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={
            "run_id": created_run["run_id"],
            "phase": "plan",
            "exit_code": 0,
            "changes": {"add": 1, "change": 0, "destroy": 0},
            "has_changes": True,
            "error": None,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "planned"
    _assert_opens_to_confirmation(created_run["run_id"])
    assert runs_service.get_run(created_run["run_id"]).get("error", "") == ""


@pytest.mark.usefixtures("stepfunctions")
def test_a_null_error_does_not_become_the_string_none(runner_client, created_run):
    """A failed phase reporting a null error errors on the exit code, not on "None"."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "changes": {}, "error": None},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "errored"
    assert "None" not in runs_service.get_run(created_run["run_id"])["error"]


def test_the_runner_reports_a_failure(runner_client, created_run, stepfunctions):
    """A reported failure errors the run and fails the phase's task."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "changes": {}, "error": "boom"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "errored"
    assert stepfunctions.successes == []
    assert [(entry["taskToken"], entry["error"]) for entry in stepfunctions.failures] == [(TASK_TOKEN, "PhaseFailed")]


def test_a_named_runner_failure_fails_the_task_with_that_name(runner_client, created_run, stepfunctions):
    """`error_name` is failed through as is, and the state machine's error path marks the run."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={
            "phase": "plan",
            "exit_code": 1,
            "changes": {},
            "error": "role refused",
            "error_name": "AssumeRoleFailed",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "planning"
    (failure,) = stepfunctions.failures
    assert failure == {"taskToken": TASK_TOKEN, "error": "AssumeRoleFailed", "cause": "role refused"}
    assert stepfunctions.successes == []


def test_an_unpack_failure_writes_its_cause_onto_the_run(runner_client, created_run, stepfunctions):
    """`ConfigUnpackFailed` keeps its name for the run role check and says why after it."""
    cause = "config archive (85.0 MB) carries a link member, which a run refuses: backend/.venv/bin/python"
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "changes": {}, "error": cause, "error_name": "ConfigUnpackFailed"},
    )
    assert response.status_code == 200, response.text
    (failure,) = stepfunctions.failures
    assert failure["error"] == "ConfigUnpackFailed"
    error = runs_service.get_run(created_run["run_id"])["error"]
    assert error == f"The run failed with ConfigUnpackFailed: {cause}"


@pytest.mark.parametrize("error_name", ["PolicyCheckFailed", "PolicyOverrideRequired"])
def test_a_policy_failure_names_the_policies_on_the_run(runner_client, created_run, stepfunctions, error_name):
    """The run's error says which mandatory policies stopped it, and the task fails under the same name."""
    cause = "guard/deny failed, guard/tags errored"
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "changes": {}, "error": cause, "error_name": error_name},
    )
    assert response.status_code == 200, response.text
    (failure,) = stepfunctions.failures
    assert failure["error"] == error_name
    error = runs_service.get_run(created_run["run_id"])["error"]
    assert error == f"The run failed with {error_name}: {cause}"


PASSED_PLAN = {"phase": "plan", "exit_code": 2, "changes": {"add": 1, "change": 0, "destroy": 0}, "error": ""}


def _guard(client, workspace, *levels: str, **attributes: Any) -> str:
    """An attached set named `guard` with one policy per level, named `rule-0` onwards."""
    policies = [
        {"name": f"rule-{index}", "query": "data.terraform.deny", "enforcement-level": level}
        for index, level in enumerate(levels)
    ]
    policy_set_id = _set(client, "guard", policies=policies, **attributes)
    _attach(client, policy_set_id, "workspaces", workspace["workspace_id"])
    return policy_set_id


def _results(run_id: str, policy_set_id: str, *statuses: str) -> dict[str, Any]:
    """The report a runner uploads, one result per status, each claiming to be advisory."""
    results = [
        {
            "policy_set_id": policy_set_id,
            "policy_set_name": "guard",
            "policy_name": f"rule-{index}",
            "enforcement_level": "advisory",
            "status": status,
            "messages": ["a violation message"],
        }
        for index, status in enumerate(statuses)
    ]
    return {"run_id": run_id, "outcome": "passed", "results": results}


def _put_results(run_id: str, body: bytes) -> None:
    """Land the policy results artifact where its presigned upload would."""
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET, Key=runs_service.policy_results_key(run_id), Body=body
    )


def _assert_refused(response, stepfunctions, run_id: str, error_name: str, cause: str) -> None:
    """The task failed under `error_name`, and the run never left planning by way of its plan."""
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "planning"
    assert stepfunctions.successes == []
    (failure,) = stepfunctions.failures
    assert failure == {"taskToken": TASK_TOKEN, "error": error_name, "cause": cause}
    run = runs_service.get_run(run_id)
    assert run["status"] == "planning"
    assert run["error"] == f"The run failed with {error_name}: {cause}"


def test_a_plan_that_skipped_its_policy_results_is_refused(
    auth_client, runner_client, created_run, workspace, stepfunctions
):
    """A run given a policy set cannot report success without uploading results."""
    _guard(auth_client, workspace, "mandatory")
    url = f"{BASE}/{created_run['run_id']}"
    assert runner_client.get(f"{url}/bundle").status_code == 200
    response = runner_client.post(f"{url}/phase-result", json=PASSED_PLAN)
    cause = "the runner uploaded no policy results"
    _assert_refused(response, stepfunctions, created_run["run_id"], "PolicyCheckFailed", cause)


def test_a_plan_that_never_fetched_its_bundle_is_still_held_to_its_sets(
    auth_client, runner_client, created_run, workspace, stepfunctions
):
    """Skipping the bundle does not skip the policies."""
    _guard(auth_client, workspace, "mandatory")
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/phase-result", json=PASSED_PLAN)
    cause = "the runner uploaded no policy results"
    _assert_refused(response, stepfunctions, created_run["run_id"], "PolicyCheckFailed", cause)


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'{"run_id": "x", "outcome": "passed"}'])
def test_malformed_policy_results_are_refused(  # noqa: PLR0913, PLR0917
    auth_client, runner_client, created_run, workspace, stepfunctions, body
):
    """Results that do not match their schema prove nothing."""
    _guard(auth_client, workspace, "mandatory")
    url = f"{BASE}/{created_run['run_id']}"
    runner_client.get(f"{url}/bundle")
    _put_results(created_run["run_id"], body)
    response = runner_client.post(f"{url}/phase-result", json=PASSED_PLAN)
    cause = "the policy results could not be read"
    _assert_refused(response, stepfunctions, created_run["run_id"], "PolicyCheckFailed", cause)


def test_oversized_policy_results_are_refused(  # noqa: PLR0913, PLR0917
    auth_client, runner_client, created_run, workspace, stepfunctions, monkeypatch
):
    """An object past the upload ceiling is cut short rather than read whole."""
    policy_set_id = _guard(auth_client, workspace, "mandatory")
    run_id = created_run["run_id"]
    runner_client.get(f"{BASE}/{run_id}/bundle")
    _put_results(run_id, json.dumps(_results(run_id, policy_set_id, "passed")).encode())
    monkeypatch.setattr(runs_service, "MAX_POLICY_RESULTS_BYTES", 32)
    response = runner_client.post(f"{BASE}/{run_id}/phase-result", json=PASSED_PLAN)
    _assert_refused(response, stepfunctions, run_id, "PolicyCheckFailed", "the policy results could not be read")


class FailingBody:
    """An object body whose stream breaks off."""

    def read(self, _amount: int | None = None) -> bytes:
        """Fail the way a stalled S3 connection does."""
        raise ReadTimeoutError(endpoint_url="https://s3.example.test")


class FailingS3:
    """An S3 client whose reads fail, on the request or, with no error given, part way through the body."""

    def __init__(self, error: Exception | None) -> None:
        self.error = error

    def get_object(self, **_kwargs: Any) -> dict[str, FailingBody]:
        """Raise the configured error, or hand back a body that cannot be read."""
        if self.error is not None:
            raise self.error
        return {"Body": FailingBody()}


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AccessDenied", "Message": "secret detail"}}, "GetObject"),
        ClientError({"Error": {"Code": "InternalError", "Message": "secret detail"}}, "GetObject"),
        ClientError({"Error": {"Code": "SlowDown", "Message": "secret detail"}}, "GetObject"),
        EndpointConnectionError(endpoint_url="https://s3.example.test"),
        None,
    ],
    ids=["access-denied", "internal-error", "slow-down", "unreachable", "broken-body"],
)
def test_policy_results_storage_will_not_hand_over_are_refused(  # noqa: PLR0913, PLR0917
    auth_client, runner_client, created_run, workspace, stepfunctions, monkeypatch, error
):
    """A failed read refuses the plan, even though the stored results would have cleared it."""
    policy_set_id = _guard(auth_client, workspace, "mandatory")
    run_id = created_run["run_id"]
    runner_client.get(f"{BASE}/{run_id}/bundle")
    _put_results(run_id, json.dumps(_results(run_id, policy_set_id, "passed")).encode())
    monkeypatch.setattr(runs_service, "_s3", lambda _settings: FailingS3(error))
    response = runner_client.post(f"{BASE}/{run_id}/phase-result", json=PASSED_PLAN)
    _assert_refused(response, stepfunctions, run_id, "PolicyCheckFailed", "the policy results could not be fetched")


@pytest.mark.parametrize(
    ("levels", "statuses", "fields", "error_name", "cause"),
    [
        (("mandatory",), (), {}, "PolicyCheckFailed", "the policy results leave out guard/rule-0"),
        (("mandatory", "advisory"), ("passed",), {}, "PolicyCheckFailed", "the policy results leave out guard/rule-1"),
        (("mandatory",), ("failed",), {}, "PolicyCheckFailed", "guard/rule-0 failed"),
        (("mandatory",), ("errored",), {}, "PolicyCheckFailed", "guard/rule-0 errored"),
        (("soft-mandatory",), ("failed",), {}, "PolicyOverrideRequired", "guard/rule-0 failed"),
        (
            ("mandatory",),
            ("passed",),
            {"run_id": "run-other"},
            "PolicyCheckFailed",
            "the policy results belong to another run",
        ),
        (
            ("mandatory",),
            ("passed",),
            {"outcome": "hard_failed"},
            "PolicyCheckFailed",
            "the policy results report hard_failed",
        ),
    ],
)
def test_policy_results_that_do_not_clear_the_plan_are_refused(  # noqa: PLR0913, PLR0917
    auth_client,
    runner_client,
    created_run,
    workspace,
    stepfunctions,
    levels,
    statuses,
    fields,
    error_name,
    cause,
):
    """Every recorded policy is judged at its own level, whatever level or outcome the report claims."""
    policy_set_id = _guard(auth_client, workspace, *levels, overridable="soft-mandatory" in levels)
    run_id = created_run["run_id"]
    runner_client.get(f"{BASE}/{run_id}/bundle")
    _put_results(run_id, json.dumps(_results(run_id, policy_set_id, *statuses) | fields).encode())
    response = runner_client.post(f"{BASE}/{run_id}/phase-result", json=PASSED_PLAN)
    _assert_refused(response, stepfunctions, run_id, error_name, cause)


def test_results_missing_one_of_two_sets_are_refused(auth_client, runner_client, created_run, workspace, stepfunctions):
    """Passing one set does not answer for the other."""
    policy_set_id = _guard(auth_client, workspace, "mandatory")
    policies = [{"name": "tags", "query": "data.terraform.tags", "enforcement-level": "mandatory"}]
    other = _set(auth_client, "other", policies=policies)
    _attach(auth_client, other, "workspaces", workspace["workspace_id"])
    run_id = created_run["run_id"]
    runner_client.get(f"{BASE}/{run_id}/bundle")
    _put_results(run_id, json.dumps(_results(run_id, policy_set_id, "passed")).encode())
    response = runner_client.post(f"{BASE}/{run_id}/phase-result", json=PASSED_PLAN)
    cause = "the policy results leave out other/tags"
    _assert_refused(response, stepfunctions, run_id, "PolicyCheckFailed", cause)


def test_a_failure_reported_beside_a_pass_still_counts(
    auth_client, runner_client, created_run, workspace, stepfunctions
):
    """A second result for the same policy cannot hide the first."""
    policy_set_id = _guard(auth_client, workspace, "mandatory")
    run_id = created_run["run_id"]
    runner_client.get(f"{BASE}/{run_id}/bundle")
    report = _results(run_id, policy_set_id, "failed")
    report["results"].append(report["results"][0] | {"status": "passed"})
    _put_results(run_id, json.dumps(report).encode())
    response = runner_client.post(f"{BASE}/{run_id}/phase-result", json=PASSED_PLAN)
    _assert_refused(response, stepfunctions, run_id, "PolicyCheckFailed", "guard/rule-0 failed")


def test_a_set_without_policies_never_clears_a_plan(auth_client, runner_client, created_run, workspace, stepfunctions):
    """A set declaring no policy is a misconfiguration, so an empty report does not satisfy it."""
    policy_set_id = _guard(auth_client, workspace)
    run_id = created_run["run_id"]
    runner_client.get(f"{BASE}/{run_id}/bundle")
    _put_results(run_id, json.dumps(_results(run_id, policy_set_id)).encode())
    response = runner_client.post(f"{BASE}/{run_id}/phase-result", json=PASSED_PLAN)
    cause = "the policy results leave out guard/(no policies)"
    _assert_refused(response, stepfunctions, run_id, "PolicyCheckFailed", cause)


@pytest.mark.parametrize(
    ("reported", "status"),
    [(PASSED_PLAN, "planned"), (PASSED_PLAN | {"exit_code": 0, "changes": {}}, "planned_and_finished")],
)
def test_passing_policy_results_let_the_plan_stand(  # noqa: PLR0913, PLR0917
    auth_client, runner_client, created_run, workspace, stepfunctions, reported, status
):
    """Mandatory policies that passed and an advisory one that failed leave the plan as it was."""
    policy_set_id = _guard(auth_client, workspace, "mandatory", "advisory")
    run_id = created_run["run_id"]
    runner_client.get(f"{BASE}/{run_id}/bundle")
    _put_results(run_id, json.dumps(_results(run_id, policy_set_id, "passed", "failed")).encode())
    response = runner_client.post(f"{BASE}/{run_id}/phase-result", json=reported)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == status
    assert stepfunctions.failures == []
    assert len(stepfunctions.successes) == 1
    if status == "planned":
        _assert_opens_to_confirmation(run_id)


def test_a_plan_is_judged_by_the_sets_its_bundle_carried(
    auth_client, runner_client, created_run, workspace, stepfunctions
):
    """A set attached once the plan has its bundle applies from the next run, and the record stays internal."""
    run_id = created_run["run_id"]
    assert runner_client.get(f"{BASE}/{run_id}/bundle").json()["policy_sets"] == []
    _guard(auth_client, workspace, "mandatory")
    response = runner_client.post(f"{BASE}/{run_id}/phase-result", json=PASSED_PLAN)
    assert response.json()["status"] == "planned"
    _assert_opens_to_confirmation(run_id)
    assert stepfunctions.failures == []
    assert runs_service.get_run(run_id)[policy_results.POLICY_SETS_ATTRIBUTE] == []
    assert policy_results.POLICY_SETS_ATTRIBUTE not in auth_client.get(f"{BASE}/{run_id}").json()


def test_a_failed_plan_keeps_its_own_error(auth_client, runner_client, created_run, workspace, stepfunctions):
    """A plan that failed before its policies ran is not blamed on them."""
    _guard(auth_client, workspace, "mandatory")
    run_id = created_run["run_id"]
    runner_client.get(f"{BASE}/{run_id}/bundle")
    reported = {"phase": "plan", "exit_code": 1, "changes": {}, "error": "plan exited 1"}
    assert runner_client.post(f"{BASE}/{run_id}/phase-result", json=reported).json()["status"] == "errored"
    (failure,) = stepfunctions.failures
    assert failure["error"] == phase_tasks.REPORTED_FAILURE_ERROR


def test_an_explained_cause_replaces_the_bare_error_the_state_machine_wrote(created_run):
    """A cause landing after the state machine's bare error still replaces it, and a different error stays."""
    run_id = created_run["run_id"]
    repositories.runs(settings_module.get_settings()).update(
        {"run_id": run_id},
        update_expression="SET #error = :error",
        expression_names={"#error": "error"},
        expression_values={":error": runs_service.bare_failure_error("ConfigUnpackFailed")},
    )
    assert runs_service.explain_runner_failure(run_id, "ConfigUnpackFailed", "too big")
    assert runs_service.get_run(run_id)["error"] == "The run failed with ConfigUnpackFailed: too big"
    assert not runs_service.explain_runner_failure(run_id, "ConfigUnpackFailed", "again")
    assert not runs_service.explain_runner_failure(run_id, "InitFailed", "init exited 1")
    assert runs_service.get_run(run_id)["error"] == "The run failed with ConfigUnpackFailed: too big"


def test_an_assume_role_failure_writes_the_refusal_onto_the_run(runner_client, created_run, stepfunctions):
    """`AssumeRoleFailed` carries the API's refusal, which names the role, so the run says which one."""
    cause = (
        "bundle fetch returned 409: assume role failed: AccessDenied: User is not authorized to perform: "
        "sts:AssumeRole on resource: arn:aws:iam::123456789012:role/run"
    )
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "changes": {}, "error": cause, "error_name": "AssumeRoleFailed"},
    )
    assert response.status_code == 200, response.text
    (failure,) = stepfunctions.failures
    assert failure["error"] == "AssumeRoleFailed"
    error = runs_service.get_run(created_run["run_id"])["error"]
    assert error == f"The run failed with AssumeRoleFailed: {cause}"


@pytest.mark.usefixtures("stepfunctions")
def test_other_named_failures_leave_the_run_error_to_the_state_machine(runner_client, created_run):
    """A name outside the explained set records nothing on the run."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "changes": {}, "error": "boom", "error_name": "ArtifactUploadFailed"},
    )
    assert response.status_code == 200, response.text
    assert not runs_service.get_run(created_run["run_id"]).get("error")


def test_an_error_name_is_a_bare_identifier(runner_client, created_run, stepfunctions):
    """A name that could smuggle text into the run's error message is refused."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "changes": {}, "error": "", "error_name": "Bad name."},
    )
    assert response.status_code == 422
    assert stepfunctions.failures == []


PRECONDITION = {
    "summary": "Resource precondition failed",
    "detail": "At least two replicas are required.",
    "address": "null_resource.gate",
    "filename": "main.tf",
    "line": 12,
    "log_line": 5,
}


def test_a_failed_phase_stores_its_diagnostics_on_the_run(runner_client, auth_client, created_run, stepfunctions):
    """Diagnostics land on the run with their phase before the task is failed, and the run renders them."""
    run_id = created_run["run_id"]
    response = runner_client.post(
        f"{BASE}/{run_id}/phase-result",
        json={
            "phase": "plan",
            "exit_code": 1,
            "error": "plan exited 1",
            "error_name": "PlanFailed",
            "diagnostics": [PRECONDITION, {"summary": "Bare", "log_line": 9}],
        },
    )
    assert response.status_code == 200, response.text
    assert stepfunctions.failures[0]["error"] == "PlanFailed"

    rendered = auth_client.get(f"{BASE}/{run_id}").json()["diagnostics"]
    assert rendered == [
        {**PRECONDITION, "phase": "plan"},
        {
            "phase": "plan",
            "summary": "Bare",
            "detail": "",
            "address": None,
            "filename": None,
            "line": None,
            "log_line": 9,
        },
    ]


def test_a_run_without_diagnostics_renders_an_empty_list(auth_client, created_run):
    """Every run carries the key, so a client reads it without a presence check."""
    assert auth_client.get(f"{BASE}/{created_run['run_id']}").json()["diagnostics"] == []


def test_a_phase_result_without_diagnostics_is_still_accepted(runner_client, created_run, stepfunctions):
    """A runner that predates diagnostics posts no key, which stores nothing."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "error": "plan exited 1", "error_name": "PlanFailed"},
    )
    assert response.status_code == 200, response.text
    assert "diagnostics" not in runs_service.get_run(created_run["run_id"])
    assert stepfunctions.failures


def test_a_phase_replaces_only_its_own_diagnostics(created_run):
    """A later report for one phase replaces that phase's diagnostics and keeps the other's."""
    run_id = created_run["run_id"]
    runs_service.record_diagnostics(runs_service.get_run(run_id), "plan", [{"summary": "old plan", "log_line": 1}])
    runs_service.record_diagnostics(runs_service.get_run(run_id), "apply", [{"summary": "apply", "log_line": 1}])
    runs_service.record_diagnostics(runs_service.get_run(run_id), "plan", [{"summary": "new plan", "log_line": 2}])

    stored = runs_service.get_run(run_id)["diagnostics"]
    assert sorted((entry["phase"], entry["summary"]) for entry in stored) == [("apply", "apply"), ("plan", "new plan")]


def test_stored_diagnostics_are_capped_by_size(created_run):
    """Diagnostics past the per-phase character budget are dropped, keeping the first ones."""
    run_id = created_run["run_id"]
    big = {"summary": "s" * 300, "detail": "d" * 2000, "address": "a" * 300, "filename": "f" * 300, "log_line": 1}
    kept = runs_service.record_diagnostics(runs_service.get_run(run_id), "plan", [big] * 20)

    per_diagnostic = 300 + 2000 + 300 + 300
    assert len(kept) == runs_service.DIAGNOSTICS_STORED_MAX_CHARACTERS // per_diagnostic
    assert len(runs_service.get_run(run_id)["diagnostics"]) == len(kept)


@pytest.mark.parametrize(
    "diagnostics",
    [
        [{**PRECONDITION, "summary": ""}],
        [{**PRECONDITION, "summary": "s" * 301}],
        [{**PRECONDITION, "detail": "d" * 2001}],
        [{**PRECONDITION, "address": "a" * 301}],
        [{**PRECONDITION, "filename": "f" * 301}],
        [{**PRECONDITION, "line": 0}],
        [{**PRECONDITION, "log_line": 0}],
        [PRECONDITION] * 21,
    ],
)
def test_diagnostics_out_of_bounds_are_refused(runner_client, created_run, stepfunctions, diagnostics):
    """Each bound the runner cuts to is enforced, and a refused result changes nothing."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "error_name": "PlanFailed", "diagnostics": diagnostics},
    )
    assert response.status_code == 422
    assert stepfunctions.failures == []
    assert "diagnostics" not in runs_service.get_run(created_run["run_id"])


def test_diagnostics_at_their_bounds_are_accepted(runner_client, created_run, stepfunctions):
    """The largest result the runner can send is accepted."""
    largest = {"summary": "s" * 300, "detail": "d" * 2000, "address": "a" * 300, "filename": "f" * 300, "log_line": 1}
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "error_name": "PlanFailed", "diagnostics": [largest] * 20},
    )
    assert response.status_code == 200, response.text
    assert stepfunctions.failures


def test_a_phase_result_whose_task_cannot_be_resolved_is_409(runner_client, created_run, monkeypatch):
    """With no live runner task behind the token, nothing is recorded and nothing is sent."""

    def unresolved(*_args, **_kwargs):
        msg = "no runner task"
        raise phase_tasks.PhaseTaskUnresolvedError(msg)

    monkeypatch.setattr(phase_tasks, "phase_token", unresolved)
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 0, "changes": {}, "error": ""},
    )
    assert response.status_code == 409
    assert response.json()["error_code"] == "PHASE_TASK_UNRESOLVED"
    assert runs_service.get_run(created_run["run_id"])["status"] == "planning"


@pytest.mark.usefixtures("stepfunctions")
def test_a_phase_result_for_the_wrong_phase_is_409(runner_client, created_run):
    """An apply result on a planning run is refused at the route."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "apply", "exit_code": 0, "changes": {}, "error": ""},
    )
    assert response.status_code == 409


def test_an_unknown_phase_is_422(runner_client, created_run):
    """Only the two contract phases are accepted."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "destroy", "exit_code": 0, "changes": {}, "error": ""},
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("GET", "bundle", None),
        ("POST", "artifact-uploads", {"artifact": "nonsense"}),
        ("POST", "phase-result", {"phase": 7}),
        ("POST", "heartbeat", {"phase": 7}),
        ("POST", "credentials", {"phase": 7}),
    ],
)
def test_a_malformed_request_without_a_token_is_a_401(client, method, suffix, body):
    """A stranger gets the 401, not a 422 describing the route's schema."""
    response = client.request(method, f"{BASE}/x/{suffix}", json=body)

    assert response.status_code == 401
    assert "loc" not in response.text


def test_a_malformed_request_with_the_run_token_is_still_a_422(runner_client, created_run):
    """The run's own runner sees the validation error it needs to diagnose itself."""
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/phase-result", json={"phase": 7})

    assert response.status_code == 422


def test_the_heartbeat_needs_a_token(client, auth_client, created_run, stepfunctions):
    """Neither a stranger nor a person can keep a phase alive; only the run's own token can."""
    for caller in (client, auth_client):
        response = caller.post(f"{BASE}/{created_run['run_id']}/heartbeat", json={"phase": "plan"})
        assert response.status_code == 401
    assert stepfunctions.heartbeats == []


def test_the_runner_heartbeat_reaches_the_phase_task(runner_client, created_run, stepfunctions):
    """A heartbeat becomes `SendTaskHeartbeat` on the phase's own task token and changes nothing else."""
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/heartbeat", json={"phase": "plan"})

    assert response.status_code == 204, response.text
    assert stepfunctions.heartbeats == [{"taskToken": TASK_TOKEN}]
    assert stepfunctions.successes == stepfunctions.failures == []
    assert runs_service.get_run(created_run["run_id"])["status"] == "planning"


def test_a_heartbeat_for_another_phase_is_409(runner_client, created_run, stepfunctions):
    """A plan runner cannot keep an apply alive, and a run that left the phase tells the runner to stop."""
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/heartbeat", json={"phase": "apply"})

    assert response.status_code == 409
    assert response.json()["error_code"] == "PHASE_MISMATCH"
    assert stepfunctions.heartbeats == []


@pytest.mark.parametrize("code", ["TaskTimedOut", "TaskDoesNotExist", "InvalidToken"])
def test_a_heartbeat_on_an_ended_task_is_409(runner_client, created_run, stepfunctions, code):
    """A token Step Functions stopped waiting on answers the code the runner stops its engine on."""
    stepfunctions.heartbeat_error = code
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/heartbeat", json={"phase": "plan"})

    assert response.status_code == 409
    assert response.json()["error_code"] == "PHASE_TASK_ENDED"


def test_a_heartbeat_whose_task_cannot_be_resolved_is_409(runner_client, created_run, monkeypatch):
    """With no live runner task behind the token there is nothing to keep alive."""

    def unresolved(*_args, **_kwargs):
        msg = "no runner task"
        raise phase_tasks.PhaseTaskUnresolvedError(msg)

    monkeypatch.setattr(phase_tasks, "phase_token", unresolved)
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/heartbeat", json={"phase": "plan"})

    assert response.status_code == 409
    assert response.json()["error_code"] == "PHASE_TASK_UNRESOLVED"


def test_a_heartbeat_after_the_run_ended_is_refused(runner_client, created_run, stepfunctions):
    """Ending a run revokes its token, so a runner still beating learns the run is over."""
    runs_service.finish_run(created_run["run_id"], "cancelled")
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/heartbeat", json={"phase": "plan"})

    assert response.status_code in (401, 409)
    assert stepfunctions.heartbeats == []


def test_a_heartbeat_takes_only_a_phase(runner_client, created_run, stepfunctions):
    """Anything beyond the phase is refused, so the route cannot grow a side channel by accident."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/heartbeat", json={"phase": "plan", "task_token": "forged"}
    )

    assert response.status_code == 422
    assert stepfunctions.heartbeats == []


@pytest.mark.usefixtures("stepfunctions")
def test_a_credential_refresh_needs_the_run_token(client, auth_client, created_run, sts_requests):
    """Neither a stranger nor a person can mint a phase's keys; only the run's own token can."""
    for caller in (client, auth_client):
        response = caller.post(f"{BASE}/{created_run['run_id']}/credentials", json={"phase": "plan"})
        assert response.status_code == 401
    assert sts_requests == []


def test_a_refresh_vends_the_phase_again(runner_client, created_run, workspace, stepfunctions, sts_requests, settings):  # noqa: PLR0917, PLR0913
    """A plan runner gets fresh run role and state keys under the plan's own session policies."""
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/credentials", json={"phase": "plan"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"aws_credentials", "backend_credentials", "workload_identity"}
    assert body["workload_identity"] is None
    vending_request, run_role_request, state_request = sts_requests
    assert vending_request["RoleArn"] == settings.RUN_CREDENTIALS_ROLE_ARN
    assert run_role_request["RoleArn"] == workspace["run_role_arn"]
    assert run_role_request["ExternalId"] == workspace["workspace_id"]
    assert run_role_request["PolicyArns"] == [{"arn": "arn:aws:iam::aws:policy/ReadOnlyAccess"}]
    sids = {statement["Sid"] for statement in json.loads(state_request["Policy"])["Statement"]}
    assert "WorkspaceStateWrites" not in sids
    role_name = workspace["run_role_arn"].rsplit("/", 1)[-1]
    assert body["aws_credentials"]["access_key_id"] == f"ASIA-{role_name}"
    state_name = settings.RUN_STATE_ROLE_ARN.rsplit("/", 1)[-1]
    assert body["backend_credentials"]["access_key_id"] == f"ASIA-{state_name}"
    assert stepfunctions.heartbeats == stepfunctions.successes == stepfunctions.failures == []


@pytest.mark.usefixtures("stepfunctions")
def test_an_apply_refresh_keeps_the_apply_session(auth_client, runner_client, awaiting_confirmation, sts_requests):
    """An applying run's refresh carries no session policy on the run role and may write state."""
    run_id = awaiting_confirmation["run_id"]
    auth_client.post(f"{BASE}/{run_id}/confirm")
    response = runner_client.post(f"{BASE}/{run_id}/credentials", json={"phase": "apply"})

    assert response.status_code == 200, response.text
    run_role_request, state_request = sts_requests[-2], sts_requests[-1]
    assert "PolicyArns" not in run_role_request
    assert "Policy" not in run_role_request
    sids = {statement["Sid"] for statement in json.loads(state_request["Policy"])["Statement"]}
    assert "WorkspaceStateWrites" in sids


@pytest.mark.usefixtures("stepfunctions")
def test_a_refresh_for_another_phase_is_409(runner_client, created_run, sts_requests):
    """A plan runner cannot ask for the apply phase's unrestricted keys."""
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/credentials", json={"phase": "apply"})

    assert response.status_code == 409
    assert response.json()["error_code"] == "PHASE_MISMATCH"
    assert sts_requests == []


@pytest.mark.usefixtures("stepfunctions")
def test_a_refresh_after_the_run_settled_is_refused(runner_client, created_run, sts_requests):
    """Settling revokes the token and leaves the phase, so nothing is vended afterwards."""
    runs_service.finish_run(created_run["run_id"], "cancelled")
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/credentials", json={"phase": "plan"})

    assert response.status_code in (401, 409)
    assert sts_requests == []


def test_a_refresh_whose_task_cannot_be_resolved_is_409(runner_client, created_run, sts_requests, monkeypatch):
    """A token outliving its runner task cannot keep drawing keys."""

    def unresolved(*_args, **_kwargs):
        msg = "no runner task"
        raise phase_tasks.PhaseTaskUnresolvedError(msg)

    monkeypatch.setattr(phase_tasks, "phase_token", unresolved)
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/credentials", json={"phase": "plan"})

    assert response.status_code == 409
    assert response.json()["error_code"] == "PHASE_TASK_UNRESOLVED"
    assert sts_requests == []


@pytest.mark.usefixtures("stepfunctions")
def test_a_refresh_the_run_role_refuses_is_409(runner_client, created_run, workspace, monkeypatch):
    """A run role that stopped trusting the vending role answers the bundle's own code, with no keys."""
    refusing = RecordingSTS([], refuse=workspace["run_role_arn"])
    monkeypatch.setattr(vending, "_sts", lambda *_args, **_kwargs: refusing)
    response = runner_client.post(f"{BASE}/{created_run['run_id']}/credentials", json={"phase": "plan"})

    assert response.status_code == 409
    assert response.json()["error_code"] == "RUN_ROLE_ASSUME_FAILED"
    assert "secret" not in response.text


@pytest.mark.usefixtures("stepfunctions")
def test_a_refresh_takes_only_a_phase(runner_client, created_run, sts_requests):
    """Anything beyond the phase is refused, so the caller cannot steer the session."""
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/credentials", json={"phase": "plan", "duration_seconds": 43200}
    )

    assert response.status_code == 422
    assert sts_requests == []


@pytest.mark.usefixtures("stepfunctions")
@pytest.mark.parametrize(("configured", "vended"), [(3600, 3600), (900, 900), (60, 900), (43200, 3600)])
def test_the_session_length_is_configurable_within_sts_limits(  # noqa: PLR0917, PLR0913
    runner_client, created_run, sts_requests, monkeypatch, configured, vended
):
    """Every vended session honours the setting, clamped to what a chained AssumeRole accepts."""
    monkeypatch.setenv("RUN_CREDENTIALS_DURATION_SECONDS", str(configured))
    settings_module.reset_settings_cache()
    runner_client.post(f"{BASE}/{created_run['run_id']}/credentials", json={"phase": "plan"})

    assert [request["DurationSeconds"] for request in sts_requests] == [vended, vended, vended]


def test_the_run_role_session_name_keeps_the_workspace_prefix_within_the_sts_limit():
    """A long workspace name is cut to STS's 64 characters from the end, so a name prefix trust still matches.

    The e2e run role trusts only sessions matching `run-*@e2e-*`, which is what keeps
    any other workspace from naming it.
    """
    run_id = "run-01K0000000000000000000000Z"
    session_name = vending.run_role_session_name(run_id, "apply", "e2e-123456789-" + "x" * 80)
    assert len(session_name) == 64
    assert session_name.startswith(f"{run_id}-apply@e2e-123456789-")
    assert fnmatch.fnmatchcase(session_name, "run-*@e2e-*")
    assert not fnmatch.fnmatchcase(vending.run_role_session_name(run_id, "plan", "prod-network"), "run-*@e2e-*")


def test_an_init_failure_writes_its_cause_onto_the_run(runner_client, created_run, stepfunctions):
    """`InitFailed` keeps its name and carries the runner's line naming the registry outage."""
    cause = "init exited 1 after 3 attempts: registry.terraform.io failed (502)."
    response = runner_client.post(
        f"{BASE}/{created_run['run_id']}/phase-result",
        json={"phase": "plan", "exit_code": 1, "changes": {}, "error": cause, "error_name": "InitFailed"},
    )
    assert response.status_code == 200, response.text
    (failure,) = stepfunctions.failures
    assert failure["error"] == "InitFailed"
    assert runs_service.get_run(created_run["run_id"])["error"] == f"The run failed with InitFailed: {cause}"
