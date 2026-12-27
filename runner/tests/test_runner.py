"""End to end phase behaviour: plan, no changes, apply, failures and redaction."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

import boto3
import pytest

from app import workspace
from app.main import Clients, run
from app.models import Bundle, RunnerEnvError
from tests.conftest import (
    API_BASE_URL,
    FAKE_PLAN_SHA256,
    LOG_GROUP,
    PLAN_JSON_NO_CHANGES,
    PROVIDER_SECRET_ACCESS_KEY,
    PROVIDER_SESSION_TOKEN,
    REGISTRY_HOST,
    REGISTRY_TOKEN,
    RUN_ID,
    RUN_TOKEN,
    SECRET_ENVVAR,
    SECRET_HCL_TFVAR,
    SECRET_OUTPUT,
    SECRET_TFVAR,
    STATE_SECRET_ACCESS_KEY,
    STATE_SESSION_TOKEN,
    TASK_TOKEN,
    ApiRecorder,
    ReleaseSigner,
    bundle_payload,
    engine_release,
    make_clients,
    make_env,
    make_signer,
    make_transport,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def log_stream_messages(stream: str) -> list[str]:
    """Every message the runner delivered to one CloudWatch Logs stream."""
    client = boto3.client("logs", region_name="us-west-2")  # pyright: ignore[reportUnknownMemberType]
    streams = client.describe_log_streams(logGroupName=LOG_GROUP)["logStreams"]
    if not any(entry.get("logStreamName") == stream for entry in streams):
        return []
    events = client.get_log_events(logGroupName=LOG_GROUP, logStreamName=stream, startFromHead=True)["events"]
    return [event.get("message", "") for event in events]


@pytest.mark.usefixtures("aws")
def test_plan_with_changes_reports_counts(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A plan with changes uploads both artifacts and posts the change counts.

    The engine exits 2 under `-detailed-exitcode`, which is a successful plan
    with changes, so the posted exit code is 0 and `has_changes` carries it.
    """
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 0

    assert len(recorder.phase_results) == 1
    result = recorder.phase_results[0]
    assert result["run_id"] == RUN_ID
    assert result["phase"] == "plan"
    assert result["exit_code"] == 0
    assert result["has_changes"] is True
    assert result["changes"] == {"add": 2, "change": 1, "destroy": 2}

    assert "/runs/plan.tfplan" in recorder.uploads
    assert "/runs/plan.json" in recorder.uploads
    assert "/runs/plan.log" in recorder.uploads
    assert json.loads(recorder.uploads["/runs/plan.json"])["format_version"] == "1.2"
    assert result["plan_sha256"] == hashlib.sha256(recorder.uploads["/runs/plan.tfplan"]).hexdigest()


@pytest.mark.usefixtures("aws")
def test_plan_runs_in_the_bundles_working_directory(
    run_role_arn: str,
    nested_config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A working directory runs the engine there, with the override written beside it.

    The backend override and the tfvars file are only loaded from the directory
    the engine runs in, so writing them at the tarball root would silently drop
    the backend and every variable.
    """
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn) | {"working_directory": "infra"}
    transport = make_transport(bundle, nested_config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 0
    assert recorder.phase_results[0]["exit_code"] == 0
    log = recorder.uploads["/runs/plan.log"].decode()
    assert "tfvars file zz_webbpulse.auto.tfvars.json" in log


@pytest.mark.usefixtures("aws")
def test_a_working_directory_the_config_lacks_fails_the_task(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A working directory that is not in the tarball fails before the engine runs."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn) | {"working_directory": "infra"}
    transport = make_transport(bundle, config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 1
    assert recorder.failure_names() == ["ConfigUnpackFailed"]
    assert "working directory is not in the configuration: infra" in recorder.phase_results[0]["error"]


@pytest.mark.usefixtures("aws")
def test_plan_with_no_changes_reports_zero(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A plan with nothing to do exits 0 and reports no changes."""
    fake_engine(plan_exit=0, plan_json=PLAN_JSON_NO_CHANGES)
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 0

    result = recorder.phase_results[0]
    assert result["exit_code"] == 0
    assert result["has_changes"] is False
    assert result["changes"] == {"add": 0, "change": 0, "destroy": 0}


@pytest.mark.usefixtures("aws")
def test_apply_downloads_the_plan_and_succeeds(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """The apply phase fetches the saved plan and applies it."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(
        run_role_arn,
        plan_get_url="https://artifacts.example.invalid/runs/plan.tfplan?sig=5",
    )
    transport = make_transport(bundle, config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("apply"), clients, tmp_path) == 0

    result = recorder.phase_results[0]
    assert result["phase"] == "apply"
    assert result["exit_code"] == 0
    assert result["changes"] == {"add": 1, "change": 0, "destroy": 0}
    messages = log_stream_messages(f"{RUN_ID}/apply")
    assert any("Apply complete" in message for message in messages)


@pytest.mark.usefixtures("aws")
def test_apply_uploads_outputs_without_sensitive_values(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """The applied outputs are uploaded with each sensitive value dropped before it leaves."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn, plan_get_url="https://artifacts.example.invalid/runs/plan.tfplan?sig=5")
    clients = make_clients(make_transport(bundle, config_tarball, recorder))

    assert run(make_env("apply"), clients, tmp_path) == 0

    body = recorder.uploads["/runs/outputs.json"]
    assert SECRET_OUTPUT.encode() not in body
    outputs = json.loads(body)
    assert outputs["pet_name"]["value"] == "lucky-horse"
    assert outputs["secret"] == {"sensitive": True, "type": "string", "value": None}
    assert all(SECRET_OUTPUT not in message for message in log_stream_messages(f"{RUN_ID}/apply"))


@pytest.mark.usefixtures("aws")
def test_a_refused_outputs_upload_does_not_fail_the_apply(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """The outputs artifact is best effort, so an API that refuses it still applies."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn, plan_get_url="https://artifacts.example.invalid/runs/plan.tfplan?sig=5")
    transport = make_transport(bundle, config_tarball, recorder, refused_uploads=frozenset({"outputs_json"}))

    assert run(make_env("apply"), make_clients(transport), tmp_path) == 0
    assert recorder.phase_results[0]["changes"] == {"add": 1, "change": 0, "destroy": 0}
    assert "/runs/outputs.json" not in recorder.uploads
    assert any("applied outputs not uploaded" in message for message in log_stream_messages(f"{RUN_ID}/apply"))


@pytest.mark.usefixtures("aws")
def test_the_plan_log_carries_no_runner_summary_line(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """The engine prints its own plan summary, so the runner adds no second one."""
    fake_engine()
    recorder = ApiRecorder()
    clients = make_clients(make_transport(bundle_payload(run_role_arn), config_tarball, recorder))

    assert run(make_env("plan"), clients, tmp_path) == 0
    messages = log_stream_messages(f"{RUN_ID}/plan")
    assert not any(message.startswith("Plan: ") for message in messages)
    assert b"Plan: " not in recorder.uploads["/runs/plan.log"]


@pytest.mark.usefixtures("aws")
def test_the_baked_engine_runs_when_it_matches_the_pin(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A pin equal to the baked release downloads nothing."""
    bin_directory = fake_engine()
    recorder = ApiRecorder()
    clients = make_clients(make_transport(bundle_payload(run_role_arn), config_tarball, recorder))

    assert run(make_env("plan"), clients, tmp_path) == 0
    messages = log_stream_messages(f"{RUN_ID}/plan")
    assert "using terraform 1.16.4" in messages
    assert not any(message.startswith("installing") for message in messages)
    assert not (tmp_path / "engines").exists()
    assert bin_directory.exists()


@pytest.mark.usefixtures("aws")
@pytest.mark.parametrize("engine", ["terraform", "tofu"])
def test_a_pinned_version_is_installed_and_used(  # noqa: PLR0917, PLR0913
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    engine: str,
    release_signer: ReleaseSigner,
) -> None:
    """A pin the image does not bake is downloaded, verified and run in place of the baked one."""
    fake_engine()
    release_directory = fake_engine(version="1.11.0", directory=tmp_path / "release")
    releases = engine_release(engine, "1.11.0", (release_directory / engine).read_bytes(), release_signer)
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn, engine=engine, engine_version="1.11.0")
    clients = make_clients(make_transport(bundle, config_tarball, recorder, releases=releases))

    assert run(make_env("plan"), clients, tmp_path / "work") == 0
    messages = log_stream_messages(f"{RUN_ID}/plan")
    assert f"installing {engine} 1.11.0" in messages
    assert f"using {engine} 1.11.0" in messages
    assert (tmp_path / "work" / "engines" / engine / "1.11.0" / engine).exists()


@pytest.mark.usefixtures("aws")
def test_a_release_that_fails_its_checksum_is_refused(  # noqa: PLR0917, PLR0913
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    release_signer: ReleaseSigner,
) -> None:
    """An archive whose digest differs from the published SUMS never runs."""
    fake_engine()
    releases = engine_release("terraform", "1.11.0", b"tampered", release_signer, checksum="f" * 64)
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn, engine_version="1.11.0")
    clients = make_clients(make_transport(bundle, config_tarball, recorder, releases=releases))

    assert run(make_env("plan"), clients, tmp_path) == 1
    assert recorder.failure_names() == ["EngineInstallFailed"]
    assert "EngineInstallFailed" in capsys.readouterr().err


@pytest.mark.usefixtures("aws")
@pytest.mark.parametrize("engine", ["terraform", "tofu"])
def test_a_release_whose_sums_are_not_signed_by_the_pinned_key_is_refused(  # noqa: PLR0917, PLR0913
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    engine: str,
) -> None:
    """SUMS and archive that agree still never run when another key signed the SUMS."""
    fake_engine()
    release_directory = fake_engine(version="1.11.0", directory=tmp_path / "release")
    impostor = make_signer(tmp_path / "impostor")
    releases = engine_release(engine, "1.11.0", (release_directory / engine).read_bytes(), impostor)
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn, engine=engine, engine_version="1.11.0")
    clients = make_clients(make_transport(bundle, config_tarball, recorder, releases=releases))

    assert run(make_env("plan"), clients, tmp_path / "work") == 1
    assert recorder.failure_names() == ["EngineInstallFailed"]
    assert "not signed by the pinned release key" in capsys.readouterr().err
    assert not (tmp_path / "work" / "engines" / engine / "1.11.0" / engine).exists()


@pytest.mark.usefixtures("aws")
def test_a_release_without_a_sums_signature_is_refused(  # noqa: PLR0917, PLR0913
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    release_signer: ReleaseSigner,
) -> None:
    """A release whose signature file is missing is not installed."""
    fake_engine()
    release_directory = fake_engine(version="1.11.0", directory=tmp_path / "release")
    releases = engine_release("terraform", "1.11.0", (release_directory / "terraform").read_bytes(), release_signer)
    del releases[next(url for url in releases if url.endswith(".sig"))]
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn, engine_version="1.11.0")
    clients = make_clients(make_transport(bundle, config_tarball, recorder, releases=releases))

    assert run(make_env("plan"), clients, tmp_path / "work") == 1
    assert recorder.failure_names() == ["EngineInstallFailed"]
    assert "returned 404" in capsys.readouterr().err


@pytest.mark.usefixtures("aws")
@pytest.mark.parametrize("pin", ["~> 1.11", "latest", "1.11"])
def test_a_pin_that_is_not_an_exact_version_is_refused(  # noqa: PLR0917, PLR0913
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    pin: str,
) -> None:
    """A constraint has nothing to resolve it here, so it fails rather than guessing."""
    fake_engine()
    recorder = ApiRecorder()
    clients = make_clients(make_transport(bundle_payload(run_role_arn, engine_version=pin), config_tarball, recorder))

    assert run(make_env("plan"), clients, tmp_path) == 1
    assert "is not an exact release version" in capsys.readouterr().err


def plan_arguments(stream: str) -> list[str]:
    """The argument lines the fake engine printed for each plan or apply in one stream."""
    return [message for message in log_stream_messages(stream) if " arguments " in message]


@pytest.mark.usefixtures("aws")
def test_an_ordinary_plan_is_not_a_destroy(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A bundle without `is_destroy` plans without `-destroy`."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0

    lines = plan_arguments(f"{RUN_ID}/plan")
    assert len(lines) == 1
    assert "-destroy" not in lines[0].split()


@pytest.mark.usefixtures("aws")
def test_an_ordinary_plan_takes_the_state_lock(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A run that may apply plans under the lock, waiting on it rather than skipping it."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0

    [line] = plan_arguments(f"{RUN_ID}/plan")
    assert "-lock-timeout=120s" in line.split()
    assert "-lock=false" not in line.split()


@pytest.mark.usefixtures("aws")
def test_a_plan_only_run_plans_without_the_state_lock(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A speculative plan reads state under `-lock=false`, so it can never hold up an apply."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = {**bundle_payload(run_role_arn), "plan_only": True}
    transport = make_transport(bundle, config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0

    [line] = plan_arguments(f"{RUN_ID}/plan")
    assert "-lock=false" in line.split()
    assert "-lock-timeout=120s" not in line.split()


@pytest.mark.usefixtures("aws")
def test_a_destroy_bundle_plans_with_destroy(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A destroy run's plan passes `-destroy` alongside the saved plan flags."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = {**bundle_payload(run_role_arn), "is_destroy": True}
    transport = make_transport(bundle, config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0

    lines = plan_arguments(f"{RUN_ID}/plan")
    assert len(lines) == 1
    arguments = lines[0].split()
    assert "-destroy" in arguments
    assert "-out=plan.tfplan" in arguments
    assert "-detailed-exitcode" in arguments
    assert recorder.phase_results[0]["has_changes"] is True


@pytest.mark.usefixtures("aws")
def test_a_bundle_with_run_options_plans_with_their_flags(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """Targets, replacements, refresh and run variables reach the plan as the engine's flags."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = {
        **bundle_payload(run_role_arn),
        "target_addrs": ["null_resource.a"],
        "replace_addrs": ["terraform_data.b"],
        "refresh": False,
        "run_variables": {"size": "3"},
    }
    transport = make_transport(bundle, config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0

    lines = plan_arguments(f"{RUN_ID}/plan")
    assert len(lines) == 1
    arguments = lines[0].split()
    assert "-target=null_resource.a" in arguments
    assert "-replace=terraform_data.b" in arguments
    assert "-refresh=false" in arguments
    assert f"-var-file={workspace.RUN_TFVARS_FILENAME}" in arguments
    assert "-refresh-only" not in arguments


@pytest.mark.usefixtures("aws")
def test_a_destroy_apply_applies_the_saved_plan(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A destroy run's apply applies the saved plan with no extra flags."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = {
        **bundle_payload(run_role_arn, plan_get_url="https://artifacts.example.invalid/runs/plan.tfplan?sig=5"),
        "is_destroy": True,
    }
    transport = make_transport(bundle, config_tarball, recorder)

    assert run(make_env("apply"), make_clients(transport), tmp_path) == 0

    [arguments] = plan_arguments(f"{RUN_ID}/apply")
    assert arguments == f"apply arguments -input=false -lock-timeout=120s {tmp_path / 'artifacts' / 'plan.tfplan'}"


@pytest.mark.usefixtures("aws")
def test_apply_without_a_plan_url_fails(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """An apply bundle with no plan get url is a failure, not an unplanned apply."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("apply"), clients, tmp_path) == 1
    assert recorder.failure_names() == ["PlanUnavailable"]


@pytest.mark.usefixtures("aws")
def test_apply_applies_the_saved_plan_it_verified(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """The apply logs the digest it checked and hands the engine that very file, never planning again."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn, plan_get_url="https://artifacts.example.invalid/runs/plan.tfplan?sig=5")

    assert run(make_env("apply"), make_clients(make_transport(bundle, config_tarball, recorder)), tmp_path) == 0

    messages = log_stream_messages(f"{RUN_ID}/apply")
    assert any(f"applying the saved plan {FAKE_PLAN_SHA256}" in message for message in messages)
    assert not any(message.startswith("plan arguments") for message in messages)
    assert "plan_sha256" not in recorder.phase_results[0]


@pytest.mark.usefixtures("aws")
def test_apply_refuses_a_plan_that_changed_since_its_plan_phase(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A downloaded plan whose bytes do not hash to the run's digest fails before the engine applies anything."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn, plan_get_url="https://artifacts.example.invalid/runs/plan.tfplan?sig=5")
    transport = make_transport(bundle, config_tarball, recorder, plan_bytes=b"another-plan")

    assert run(make_env("apply"), make_clients(transport), tmp_path) == 1

    assert recorder.failure_names() == ["PlanChanged"]
    assert plan_arguments(f"{RUN_ID}/apply") == []


@pytest.mark.usefixtures("aws")
def test_apply_refuses_a_run_with_no_plan_digest(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A bundle carrying no digest of the saved plan cannot prove it, so the apply refuses to run."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(
        run_role_arn, plan_get_url="https://artifacts.example.invalid/runs/plan.tfplan?sig=5", plan_sha256=None
    )

    assert run(make_env("apply"), make_clients(make_transport(bundle, config_tarball, recorder)), tmp_path) == 1

    assert recorder.failure_names() == ["PlanUnverified"]
    assert plan_arguments(f"{RUN_ID}/apply") == []


@pytest.mark.usefixtures("aws")
def test_engine_failure_is_reported_as_failure(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A non zero plan exit that is not the detailed changes code fails the phase.

    Exit 1 is a real terraform failure, so it is posted as `PlanFailed`, unlike
    the 2 that `-detailed-exitcode` uses for changes.
    """
    fake_engine(plan_exit=1)
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 1
    assert recorder.failure_names() == ["PlanFailed"]
    assert recorder.phase_results[0]["exit_code"] == 1


@pytest.mark.usefixtures("aws")
def test_init_failure_stops_before_the_plan(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A failed init is reported without attempting a plan."""
    fake_engine(init_exit=3)
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 1
    assert recorder.failure_names() == ["InitFailed"]


@pytest.mark.usefixtures("aws")
def test_bundle_fetch_failure_fails_the_task(
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A rejected bundle fetch fails the task and never starts the engine."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(None, config_tarball, recorder, bundle_status=403)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 1
    assert recorder.bundle_requests == 1
    assert recorder.failure_names() == ["BundleFetchFailed"]
    assert log_stream_messages(f"{RUN_ID}/plan") == []


@pytest.mark.usefixtures("aws")
def test_tofu_engine_is_selected_from_the_bundle(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """The bundle's engine field picks the binary and is named in the log."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn, engine="tofu"), config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 0
    messages = log_stream_messages(f"{RUN_ID}/plan")
    assert any("engine tofu" in message for message in messages)
    assert any(message.startswith("$ tofu ") for message in messages)


@pytest.mark.usefixtures("aws")
def test_sensitive_values_never_reach_any_log(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Variable values, tokens and credentials appear in no log sink and no upload."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 0

    forbidden = [
        SECRET_TFVAR,
        SECRET_ENVVAR,
        RUN_TOKEN,
        TASK_TOKEN,
        PROVIDER_SECRET_ACCESS_KEY,
        PROVIDER_SESSION_TOKEN,
        STATE_SECRET_ACCESS_KEY,
        STATE_SESSION_TOKEN,
    ]
    haystacks: list[str] = list(log_stream_messages(f"{RUN_ID}/plan"))
    captured = capsys.readouterr()
    haystacks.append(captured.out)
    haystacks.append(captured.err)
    haystacks.append(recorder.uploads["/runs/plan.log"].decode())

    assert any("env PROVIDER_TOKEN=" in message for message in log_stream_messages(f"{RUN_ID}/plan"))
    for secret in forbidden:
        for haystack in haystacks:
            assert secret not in haystack, f"{secret[:8]}... leaked into a log"


@pytest.mark.usefixtures("aws")
def test_only_sensitive_variable_values_are_masked_in_the_plan_log(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A bundle that flags its sensitive variables shows the others, such as `staging`, in the log."""
    fake_engine()
    payload = bundle_payload(run_role_arn) | {
        "environment_variables": {"PROVIDER_VALUE": SECRET_ENVVAR, "PROVIDER_STAGE": "staging"},
        "sensitive_variables": {"terraform": ["db_password"], "env": ["PROVIDER_VALUE"]},
    }
    recorder = ApiRecorder()
    clients = make_clients(make_transport(payload, config_tarball, recorder))

    assert run(make_env("plan"), clients, tmp_path) == 0

    messages = log_stream_messages(f"{RUN_ID}/plan")
    uploaded = recorder.uploads["/runs/plan.log"].decode()
    assert "env PROVIDER_STAGE=staging" in messages
    assert "env PROVIDER_STAGE=staging" in uploaded
    for haystack in [*messages, uploaded]:
        assert SECRET_ENVVAR not in haystack
        assert SECRET_TFVAR not in haystack


def test_missing_environment_is_rejected() -> None:
    """A missing runner protocol variable is a hard failure before any AWS call."""
    with pytest.raises(RunnerEnvError):
        make_env("plan").__class__.from_environ({"RUN_ID": RUN_ID})


def test_bad_phase_is_rejected() -> None:
    """Only plan and apply are phases."""
    environment: dict[str, Any] = {
        "RUN_ID": RUN_ID,
        "PHASE": "destroy",
        "TASK_TOKEN": TASK_TOKEN,
        "API_BASE_URL": API_BASE_URL,
        "RUN_TOKEN": RUN_TOKEN,
        "RUNNER_LOG_GROUP": LOG_GROUP,
    }
    with pytest.raises(RunnerEnvError):
        make_env("plan").__class__.from_environ(environment)


@pytest.mark.usefixtures("aws")
def test_assume_role_failure_fails_the_task(
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A run role that refused the control plane fails the phase as `AssumeRoleFailed`.

    The API assumes the role when it serves the bundle, so the refusal arrives as
    the bundle's 409, and the name is what the run role check reads back.
    """
    fake_engine()
    recorder = ApiRecorder()
    envelope = {"message": "assume role failed: AccessDenied", "error_code": "RUN_ROLE_ASSUME_FAILED"}
    transport = make_transport(None, config_tarball, recorder, bundle_status=409, bundle_body=envelope)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 1
    assert recorder.failure_names() == ["AssumeRoleFailed"]
    assert recorder.phase_results[-1]["error"] == "bundle fetch returned 409: assume role failed: AccessDenied"
    assert log_stream_messages(f"{RUN_ID}/plan") == []


@pytest.mark.usefixtures("aws")
def test_a_bundle_refusal_without_a_message_names_only_its_status(
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A refusal whose body carries no message still fails with its status as the cause."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(None, config_tarball, recorder, bundle_status=503, bundle_body={"detail": "down"})
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 1
    assert recorder.failure_names() == ["BundleFetchFailed"]
    assert recorder.phase_results[-1]["error"] == "bundle fetch returned 503"


@pytest.mark.usefixtures("aws")
def test_a_refused_artifact_upload_names_itself(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An upload the API refuses fails the phase as `ArtifactUploadFailed`.

    Before this it escaped `execute` as a bare `ApiError`, which the generic
    handler reported as the type name alone, so a run that could not store its
    plan failed with `RunnerFailed "ApiError"` and no way to tell why.
    """
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder, upload_request_status=500)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 1
    assert recorder.failure_names() == ["ArtifactUploadFailed"]
    assert "ArtifactUploadFailed: plan upload request returned 500" in capsys.readouterr().err


@pytest.mark.usefixtures("aws")
def test_an_unknown_failure_keeps_its_message(
    config_tarball: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An exception no phase raised is reported with its message, scrubbed.

    Printing only the type name is what hid the artifact upload failure, so the
    generic handler carries the message and the redactor keeps the tokens out.
    """
    recorder = ApiRecorder()
    clients = make_clients(make_transport(None, config_tarball, recorder))

    def explode(*_: object, **__: object) -> None:
        msg = f"boom with {TASK_TOKEN} in it"
        raise RuntimeError(msg)

    monkeypatch.setattr("app.main.execute", explode)

    assert run(make_env("plan"), clients, tmp_path) == 1
    captured = capsys.readouterr().err
    assert "RuntimeError: boom with" in captured
    assert TASK_TOKEN not in captured


@pytest.mark.usefixtures("aws")
def test_the_plan_artifacts_are_uploaded_at_their_real_size(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """Each artifact's URL is minted for the bytes that phase actually produced."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 0

    requested = {entry["artifact"]: entry["size_bytes"] for entry in recorder.upload_requests}
    assert requested["plan"] == len(recorder.uploads["/runs/plan.tfplan"])
    assert requested["plan_json"] == len(recorder.uploads["/runs/plan.json"])
    assert requested["log"] == len(recorder.uploads["/runs/plan.log"])
    assert recorder.upload_headers["/runs/plan.tfplan"]["content-type"] == "application/octet-stream"


@pytest.mark.usefixtures("aws")
def test_clients_build_uses_the_region() -> None:
    """The real client factory honours the runner's region."""
    clients = Clients.build("us-west-2")
    assert clients.logs.meta.region_name == "us-west-2"
    assert clients.identity is not None
    clients.http.close()


@pytest.mark.usefixtures("aws")
def test_an_hcl_variable_reaches_the_engine_as_an_expression(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """The engine finds the native tfvars file, and the assignment in it is unquoted.

    The whole point of the flag: the engine has to see `["a", "b"]` as a list,
    which it does only from a file it parses as HCL. The echoed line comes back
    with the value masked, because the redactor holds every variable value
    whether or not the control plane marked it sensitive, so the assertion on the
    unquoted form reads the file the engine read rather than the log.
    """
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn) | {"hcl_variables": {"subnets": '["a", "b"]'}}
    transport = make_transport(bundle, config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 0
    log = recorder.uploads["/runs/plan.log"].decode()
    assert "tfvars file zz_webbpulse.auto.tfvars" in log
    assert "tfvars file zz_webbpulse.auto.tfvars.json" in log
    assert "tfvars line subnets = " in log

    written = Bundle.model_validate(bundle)
    directory = tmp_path / "written"
    directory.mkdir()
    path = workspace.write_hcl_tfvars(directory, written.hcl_variables)
    assert path is not None
    assert path.read_text() == 'subnets = (\n["a", "b"]\n)\n'


@pytest.mark.usefixtures("aws")
def test_a_sensitive_hcl_variable_never_reaches_any_log(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sensitive HCL expression is masked everywhere a literal one would be.

    The engine reads it from a file the runner never echoes, and the redactor
    holds the expression, so the line the fake engine does echo comes back masked
    rather than carrying the members of the list.
    """
    fake_engine()
    recorder = ApiRecorder()
    bundle = bundle_payload(run_role_arn) | {"hcl_variables": {"secrets": SECRET_HCL_TFVAR}}
    transport = make_transport(bundle, config_tarball, recorder)
    clients = make_clients(transport)

    assert run(make_env("plan"), clients, tmp_path) == 0

    captured = capsys.readouterr()
    haystacks = [
        *log_stream_messages(f"{RUN_ID}/plan"),
        captured.out,
        captured.err,
        recorder.uploads["/runs/plan.log"].decode(),
    ]
    for haystack in haystacks:
        assert SECRET_HCL_TFVAR not in haystack
        assert "secret-list-member-abcdefghij" not in haystack


def _registry_bundle(run_role_arn: str, **kwargs: Any) -> dict[str, Any]:
    """A bundle carrying a registry credential for one module source host."""
    return bundle_payload(run_role_arn, **kwargs) | {
        "registry": {"hosts": [REGISTRY_HOST], "token": REGISTRY_TOKEN, "expires_at": "2026-09-27T13:00:00+00:00"}
    }


TOKEN_VARIABLE = "TF_TOKEN_staging_terraform__e2e_webbpulse_com"  # noqa: S105
"""The variable the engine reads `REGISTRY_HOST`'s credential from."""


@pytest.mark.usefixtures("aws")
def test_the_registry_credential_reaches_init_alone(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`init` sees `TF_TOKEN_<host>`; the plan does not, and the token never reaches a log."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(_registry_bundle(run_role_arn), config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0

    log = recorder.uploads["/runs/plan.log"].decode()
    assert f"init holds {TOKEN_VARIABLE}=" in log
    assert "plan holds" not in log
    assert "show holds" not in log
    captured = capsys.readouterr()
    for haystack in (log, captured.out, captured.err, *log_stream_messages(f"{RUN_ID}/plan")):
        assert REGISTRY_TOKEN not in haystack


@pytest.mark.usefixtures("aws")
def test_the_registry_credential_reaches_the_apply_init_alone(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """The apply phase re-initialises with the credential and applies without it."""
    fake_engine()
    recorder = ApiRecorder()
    bundle = _registry_bundle(run_role_arn, plan_get_url="https://artifacts.example.invalid/runs/plan.tfplan?sig=1")
    transport = make_transport(bundle, config_tarball, recorder)

    assert run(make_env("apply"), make_clients(transport), tmp_path) == 0

    log = recorder.uploads["/runs/plan.log"].decode() if "/runs/plan.log" in recorder.uploads else ""
    messages = "\n".join([log, *log_stream_messages(f"{RUN_ID}/apply")])
    assert f"init holds {TOKEN_VARIABLE}=" in messages
    assert "apply holds" not in messages
    assert "output holds" not in messages
    assert REGISTRY_TOKEN not in messages


@pytest.mark.usefixtures("aws")
def test_a_bundle_without_a_registry_credential_sets_no_token(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """An older control plane's bundle runs as before, with no `TF_TOKEN_` at all."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0
    assert "holds TF_TOKEN_" not in recorder.uploads["/runs/plan.log"].decode()
    assert "holds TF_CLI_CONFIG_FILE" not in recorder.uploads["/runs/plan.log"].decode()


API_TOKEN = "wpk_runapitokenabcdefghij"  # noqa: S105
API_HOST = "https://api.staging.terraform-e2e.webbpulse.com"
GATE_VALUE = "gate-value-abcdefghijkl"


def _api_bundle(run_role_arn: str, **kwargs: Any) -> dict[str, Any]:
    """A bundle carrying the run's control plane API token, behind the access gate."""
    bundle = bundle_payload(run_role_arn, **kwargs)
    bundle["environment_variables"] = {**bundle["environment_variables"], "WEBBPULSE_TF_TOKEN": "wpk_stale"}
    bundle["api"] = {
        "host": API_HOST,
        "token": API_TOKEN,
        "expires_at": "2026-10-05T13:00:00+00:00",
        "scopes": ["workspaces:read"],
        "origin_verify": GATE_VALUE,
    }
    return bundle


@pytest.mark.usefixtures("aws")
@pytest.mark.parametrize("phase", ["plan", "apply"])
def test_the_api_token_reaches_the_provider_in_every_phase(  # noqa: PLR0917, PLR0913
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    phase: str,
) -> None:
    """Plan and apply see the host, the token and the gate value, over any workspace variable, all redacted."""
    fake_engine()
    recorder = ApiRecorder()
    extra = {"plan_get_url": "https://artifacts.example.invalid/runs/plan.tfplan?sig=1"} if phase == "apply" else {}
    transport = make_transport(_api_bundle(run_role_arn, **extra), config_tarball, recorder)

    assert run(make_env(phase), make_clients(transport), tmp_path) == 0, recorder.failure_names()

    log = recorder.uploads.get("/runs/plan.log", b"").decode()
    messages = "\n".join([log, *log_stream_messages(f"{RUN_ID}/{phase}")])
    assert f"{phase} holds WEBBPULSE_TF_HOST={API_HOST}" in messages
    assert f"{phase} holds WEBBPULSE_TF_TOKEN=" in messages
    assert f"{phase} holds WEBBPULSE_TF_ORIGIN_VERIFY=" in messages
    assert "wpk_stale" not in messages
    captured = capsys.readouterr()
    for haystack in (messages, captured.out, captured.err):
        assert API_TOKEN not in haystack
        assert GATE_VALUE not in haystack


@pytest.mark.usefixtures("aws")
def test_a_bundle_without_an_api_token_sets_none(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A workspace that grants its runs nothing runs as before."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0
    assert "holds WEBBPULSE_TF_" not in recorder.uploads["/runs/plan.log"].decode()
