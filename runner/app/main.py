"""Entrypoint: run one phase of one run, then report to the API.

The runner holds no Step Functions permission: the API resolves the phase's task
token when a heartbeat, the result or the failure is posted, and a runner that
stops without posting is failed by the task stop consumer.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import stat
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

import boto3

from app import (
    diagnostics,
    engine,
    engine_mirror,
    identity,
    install,
    isolation,
    provider_mirror,
    provider_release,
    workspace,
)
from app.api import ApiError, RunnerApi, build_client
from app.credential_files import CredentialFiles
from app.heartbeat import Heartbeat
from app.logs import CloudWatchLogSink, Redactor
from app.models import Bundle, Changes, Diagnostic, PhaseResult, RunnerEnv, RunnerEnvError
from app.refresher import CredentialRefresher
from app.workload_identity import WorkloadIdentityFiles

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx
    from mypy_boto3_logs.client import CloudWatchLogsClient
    from mypy_boto3_s3.client import S3Client
else:
    CloudWatchLogsClient = object
    S3Client = object


RUN_DIRECTORY = Path(tempfile.gettempdir()) / "webbpulse-run"
"""Where every phase runs. The path is fixed, so the apply restores the plan's
working directory where the plan left it and `path.cwd` reads the same in both."""

CONFIG_DIRECTORY = "config"
"""The configuration root under the run directory."""

WORKDIR_ARCHIVE = "workdir.tar.gz"
"""The planned working directory as the plan archives it and the apply restores it."""

RUN_ROLE_ASSUME_FAILED_CODE = "RUN_ROLE_ASSUME_FAILED"
"""The bundle's error code when the workspace's run role refused the control plane."""

WORKLOAD_IDENTITY_MISCONFIGURED_CODE = "WORKLOAD_IDENTITY_MISCONFIGURED"
"""The bundle's error code when the workspace asks for Google or Azure workload identity without its details."""


ENGINE_FAILURES = frozenset({"InitFailed", "PlanFailed", "ApplyFailed"})
"""The failures an engine subcommand exited with, whose transcript holds its error diagnostics."""


class PhaseFailureError(RuntimeError):
    """A phase could not be completed; carries the short error name the API fails the task with."""

    def __init__(self, error: str, cause: str, diagnostics: list[Diagnostic] | None = None) -> None:
        """Name the failure with `error` and keep its `cause` and the engine's `diagnostics` for the API."""
        super().__init__(cause)
        self.error = error
        self.cause = cause
        self.diagnostics: list[Diagnostic] = diagnostics or []


@dataclass
class Clients:
    """The AWS and HTTP clients the runner needs, injectable for tests."""

    logs: CloudWatchLogsClient
    http: httpx.Client
    identity: Callable[[str], dict[str, str]] | None = None
    s3: S3Client | None = None

    @classmethod
    def build(cls, region: str) -> Clients:
        """Real clients for the task's own execution role."""
        session = boto3.session.Session(region_name=region)
        return cls(
            logs=session.client("logs"),  # pyright: ignore[reportUnknownMemberType]
            http=build_client(),
            identity=identity.session_signer(session, region),
            s3=session.client("s3"),  # pyright: ignore[reportUnknownMemberType]
        )


def _initial_secrets(env: RunnerEnv) -> list[str]:
    """The secrets the runner holds before it has read anything from the API."""
    return [env.task_token.get_secret_value()]


def obtain_run_token(env: RunnerEnv, clients: Clients, api: RunnerApi) -> str:
    """Get the run token by trading the task's signed identity for it.

    The exchange is the only source. A token passed on the task overrides would be
    readable by anyone who can describe the task or read the execution history, so
    none is accepted, and a failed exchange fails the phase.
    """
    if clients.identity is None:
        msg = "RunTokenUnavailable"
        raise PhaseFailureError(msg, "the task has no identity to exchange for a run token")
    try:
        token = api.exchange_token(clients.identity(env.run_id))
    except (ApiError, identity.IdentityError) as error:
        msg = "RunTokenUnavailable"
        raise PhaseFailureError(msg, str(error)) from error
    print("run token obtained from the task identity", flush=True)  # noqa: T201
    return token


def seal_plan(source: Path, destination: Path, user: isolation.EngineUser | None) -> None:
    """Copy the engine's plan file to where only the runner can write, refusing anything but that file.

    The source sits in a directory the engine user owns, so it could be swapped for
    a link to a file only the runner may read. It is opened without following a
    link and must be a regular file, owned by the engine user when there is one.
    """
    try:
        descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        msg = "PlanUnavailable"
        raise PhaseFailureError(msg, f"the plan file could not be opened: {type(error).__name__}") from error
    with os.fdopen(descriptor, "rb") as handle:
        status = os.fstat(handle.fileno())
        if not stat.S_ISREG(status.st_mode) or (user is not None and status.st_uid != user.uid):
            msg = "PlanUnavailable"
            raise PhaseFailureError(msg, "the plan file is not a regular file the engine wrote")
        destination.write_bytes(handle.read())
    destination.chmod(0o644)


def plan_sha256(plan: Path) -> str:
    """The hex SHA-256 of a plan file's bytes.

    Args:
        plan: The plan file to hash.

    Returns:
        The lowercase hex digest.
    """
    digest = hashlib.sha256()
    with plan.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_plan(plan: Path, expected: str | None) -> None:
    """Refuse to apply a plan file that is not the one the run's plan phase sealed.

    The apply only ever runs the saved plan the reviewer saw. A bundle with no digest
    cannot prove that, so it is refused rather than applied on trust, and nothing
    ever falls back to planning again.

    Args:
        plan: The plan file the apply downloaded.
        expected: The digest the control plane bound to the run, `None` when it holds none.

    Raises:
        PhaseFailureError: `PlanUnverified` without a digest, `PlanChanged` when the
            downloaded file hashes to anything else.
    """
    if not expected:
        msg = "PlanUnverified"
        raise PhaseFailureError(msg, "the run holds no digest of its saved plan, so the apply cannot prove it")
    actual = plan_sha256(plan)
    if actual != expected.lower():
        msg = "PlanChanged"
        raise PhaseFailureError(
            msg, f"the downloaded plan hashes to {actual}, not the {expected.lower()} its plan phase sealed"
        )


def plan_document(plan_json: str) -> str:
    """The `show -json` output, refused unless it is one JSON object.

    Anything else would otherwise count as a plan with no changes.
    """
    try:
        document: object = json.loads(plan_json)
    except json.JSONDecodeError as error:
        msg = "PlanShowFailed"
        raise PhaseFailureError(msg, "show -json printed no plan document") from error
    if not isinstance(document, dict):
        msg = "PlanShowFailed"
        raise PhaseFailureError(msg, "show -json printed no plan document")
    return plan_json


def _plan_options(bundle: Bundle) -> list[str]:
    """The run's own plan flags, naming the run tfvars file only when `prepare` wrote one."""
    return engine.plan_options(
        target_addrs=bundle.target_addrs,
        replace_addrs=bundle.replace_addrs,
        refresh=bundle.refresh,
        refresh_only=bundle.refresh_only,
        var_file=workspace.RUN_TFVARS_FILENAME if bundle.run_variables else None,
    )


def _initialise(
    runner: engine.EngineRunner,
    init_environment: dict[str, str] | None,
    after_init: Callable[[], None] | None,
) -> None:
    """Run `init` through upstream registry failures, then `after_init`.

    Args:
        runner: The engine runner.
        init_environment: The variables `init` alone gets.
        after_init: What runs once `init` succeeded, if anything.

    Raises:
        PhaseFailureError: `InitFailed`, naming the upstream outage when `init` reported one.
    """
    outcome = runner.initialise(init_environment)
    if outcome.exit_code != 0:
        msg = "InitFailed"
        raise PhaseFailureError(msg, outcome.describe())
    if after_init is not None:
        after_init()


def _mirror(  # noqa: PLR0917, PLR0913
    env: RunnerEnv,
    clients: Clients,
    sink: CloudWatchLogSink,
    engine_directory: Path,
    directory: Path,
    environment: dict[str, str],
) -> tuple[dict[str, str], Callable[[], None] | None]:
    """Restore the locked providers the mirror holds or fetches, and say how to keep what `init` installs.

    The mirror is off without a bucket or an S3 client, and a workspace that names
    its own CLI configuration keeps it.

    Args:
        env: The runner environment naming the bucket.
        clients: The clients, whose S3 client reaches the bucket.
        sink: Where the mirror reports.
        engine_directory: The working directory holding the lock file.
        directory: The run directory, which only the runner writes.
        environment: The engine's environment, naming its plugin cache.

    Returns:
        The variables `init` adds for the mirror, and what to run once `init` succeeded.
    """
    if not env.provider_mirror_bucket or clients.s3 is None or provider_mirror.CLI_CONFIG_VARIABLE in environment:
        return {}, None
    try:
        mirror = provider_mirror.ProviderMirror(
            clients.s3, env.provider_mirror_bucket, sink.write, source=provider_release.ReleaseSource(clients.http)
        )
    except provider_mirror.MirrorError as error:
        sink.write(f"provider mirror off: {error}")
        return {}, None
    restored = mirror.restore(engine_directory, directory)
    cache = environment.get("TF_PLUGIN_CACHE_DIR", "")

    def capture() -> None:
        """Keep the locked providers `init` left in the plugin cache that the mirror lacks."""
        if cache:
            mirror.capture(engine_directory, Path(cache), directory)

    return restored, capture


def _engine_store(env: RunnerEnv, clients: Clients, sink: CloudWatchLogSink) -> install.ReleaseStore | None:
    """The engine release mirror, which shares the provider mirror's bucket, or None without one.

    Args:
        env: The runner environment naming the bucket.
        clients: The clients, whose S3 client reaches the bucket.
        sink: Where the mirror reports.

    Returns:
        The mirror, or None when there is no bucket or S3 client.
    """
    if not env.provider_mirror_bucket or clients.s3 is None:
        return None
    return engine_mirror.EngineMirror(clients.s3, env.provider_mirror_bucket, sink.write)


def _run_plan(  # noqa: PLR0913
    runner: engine.EngineRunner,
    sealed_plan: Path,
    *,
    destroy: bool = False,
    options: list[str] | None = None,
    lock: bool = True,
    init_environment: dict[str, str] | None = None,
    user: isolation.EngineUser | None = None,
    after_init: Callable[[], None] | None = None,
) -> tuple[int, Changes, bool, str]:
    """Init, plan, seal the plan file and render it as JSON, returning the exit code and change counts.

    `destroy` plans the removal of every managed resource, which the apply phase then
    applies from the saved plan like any other. `options` are the run's targeting,
    replacement, refresh and run variable flags. `lock` is off for a plan only run,
    which reads state without taking the lock.

    The plan runs under `-detailed-exitcode`, so it exits 0 with no changes and 2
    with changes. Both are successful plans, so both return 0 and the change
    counts alone say whether there were changes. Any other code is `PlanFailed`.
    `init_environment` is the registry credential and CLI config, given to `init` alone, and
    `after_init` runs once `init` succeeded. The plan file is copied to `sealed_plan` once the
    engine user has been swept, and that copy is the one rendered and uploaded, so the counts and the plan the apply
    runs are the same file.
    """
    _initialise(runner, init_environment, after_init)
    plan_code = runner.plan(destroy=destroy, options=options or [], lock=lock)
    if plan_code not in (engine.NO_CHANGES_EXIT, engine.CHANGES_EXIT):
        msg = "PlanFailed"
        raise PhaseFailureError(msg, f"plan exited {plan_code}")
    seal_plan(runner.directory / engine.PLAN_FILE, sealed_plan, user)
    show_code, plan_json = runner.show_plan_json(sealed_plan)
    if show_code != 0:
        msg = "PlanShowFailed"
        raise PhaseFailureError(msg, f"show -json exited {show_code}")
    changes, has_changes = engine.parse_changes(plan_document(plan_json))
    return 0, changes, has_changes, plan_json


def _run_apply(
    runner: engine.EngineRunner,
    sink: CloudWatchLogSink,
    sealed_plan: Path,
    *,
    init_environment: dict[str, str] | None = None,
    after_init: Callable[[], None] | None = None,
) -> tuple[int, Changes]:
    """Init and apply the saved plan, returning the counts the engine says it applied.

    `sealed_plan` is the verified plan file, kept where only the runner can write, and
    the engine applies that very file. `init_environment` is the registry credential
    and CLI config, given to `init` alone, and `after_init` runs once `init` succeeded.
    """
    _initialise(runner, init_environment, after_init)
    apply_code = runner.apply(sealed_plan)
    if apply_code != 0:
        msg = "ApplyFailed"
        raise PhaseFailureError(msg, f"apply exited {apply_code}")
    return apply_code, engine.parse_apply_changes(sink.lines) or Changes()


def redact_outputs(raw: str) -> str | None:
    """The `output -json` document with every sensitive value dropped, or None if unreadable.

    Only the name, type and sensitivity of a sensitive output leave the task, so the
    stored artifact never holds a value the plan itself would have masked.
    """
    try:
        document: object = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(document, dict):
        return None
    redacted: dict[str, object] = {}
    for name, entry in cast("dict[str, object]", document).items():
        if not isinstance(entry, dict):
            continue
        output = dict(cast("dict[str, object]", entry))
        if output.get("sensitive") is True:
            output["value"] = None
        redacted[name] = output
    return json.dumps(redacted)


def _upload_outputs(runner: engine.EngineRunner, api: RunnerApi, sink: CloudWatchLogSink) -> None:
    """Best effort upload of the applied outputs; a failure is logged, never raised."""
    exit_code, raw = runner.output_json()
    document = redact_outputs(raw) if exit_code == 0 else None
    if document is None:
        sink.write("applied outputs unavailable")
        return
    try:
        api.upload_text("outputs_json", document)
    except ApiError as error:
        sink.write(f"applied outputs not uploaded: {error}")


def execute(  # noqa: PLR0917, PLR0913
    env: RunnerEnv,
    clients: Clients,
    directory: Path,
    redactor: Redactor | None = None,
    api: RunnerApi | None = None,
    interrupt: engine.Interrupt | None = None,
) -> PhaseResult:
    """Fetch the bundle, run the phase, upload the artifacts and post the result.

    `redactor` and `api` are shared with the caller so a failure it reports is
    scrubbed of the run token this phase obtained and posted with that token.
    Once the token is held the phase beats its heartbeat, and a refused beat or
    `interrupt` stops the engine, failing the phase as `PhaseInterrupted`. Once the
    bundle is read the vended AWS sessions are refreshed before they expire.
    """
    redactor = redactor or Redactor(_initial_secrets(env))
    api = api or RunnerApi(env, clients.http)
    interrupt = interrupt or engine.Interrupt()
    sink = CloudWatchLogSink(clients.logs, env.log_group, f"{env.run_id}/{env.phase}", redactor)

    with sink:
        redactor.add(obtain_run_token(env, clients, api))
        refused = _refusal_handler(interrupt)
        with Heartbeat(api.heartbeat, env.heartbeat_interval_seconds, refused):
            try:
                return _run_phase(env, clients, directory, redactor, api, sink, interrupt)
            except PhaseFailureError as failure:
                if interrupt.requested:
                    msg = "PhaseInterrupted"
                    raise PhaseFailureError(msg, interrupt.reason) from failure
                raise


def _refusal_handler(interrupt: engine.Interrupt) -> Callable[[str], None]:
    """What a refused heartbeat does: stop the engine, naming the refusal."""

    def refused(detail: str) -> None:
        interrupt.trigger(f"the control plane no longer runs this phase: {detail}")

    return refused


def _run_phase(  # noqa: PLR0917, PLR0913
    env: RunnerEnv,
    clients: Clients,
    directory: Path,
    redactor: Redactor,
    api: RunnerApi,
    sink: CloudWatchLogSink,
    interrupt: engine.Interrupt,
) -> PhaseResult:
    """The phase itself, from the bundle fetch to the posted result."""
    try:
        user = isolation.engine_user()
    except isolation.IsolationError as error:
        msg = "EngineIsolationUnavailable"
        raise PhaseFailureError(msg, str(error)) from error
    if user is not None:
        directory.chmod(0o711)
    try:
        bundle: Bundle = api.fetch_bundle()
    except ApiError as error:
        if error.error_code == RUN_ROLE_ASSUME_FAILED_CODE:
            msg = "AssumeRoleFailed"
            raise PhaseFailureError(msg, str(error)) from error
        if error.error_code == WORKLOAD_IDENTITY_MISCONFIGURED_CODE:
            msg = "WorkloadIdentityMisconfigured"
            raise PhaseFailureError(msg, str(error)) from error
        msg = "BundleFetchFailed"
        raise PhaseFailureError(msg, str(error)) from error
    redactor.extend(bundle.sensitive_values())

    sink.write(f"run {bundle.run_id} workspace {bundle.workspace_id} phase {env.phase} engine {bundle.engine}")

    config_directory = directory / CONFIG_DIRECTORY
    archive = directory / "config.tar.gz"
    source_url, download_failure = bundle.config_url, "ConfigDownloadFailed"
    restoring = env.phase == "apply" and bool(bundle.artifacts.workdir_get_url)
    if restoring and bundle.artifacts.workdir_get_url:
        source_url, download_failure = bundle.artifacts.workdir_get_url, "WorkdirDownloadFailed"
        sink.write("restoring the working directory the plan left")
    try:
        api.download(source_url, archive)
    except ApiError as error:
        raise PhaseFailureError(download_failure, str(error)) from error
    try:
        engine_directory = workspace.prepare(config_directory, bundle, archive, allow_links=restoring)
    except workspace.ConfigError as error:
        sink.write(f"the configuration could not be unpacked: {error}")
        msg = "ConfigUnpackFailed"
        raise PhaseFailureError(msg, str(error)) from error
    isolation.hand_over(config_directory, user)

    group = user.gid if user else None
    credentials = CredentialFiles(directory / "aws", group=group)
    credentials.write(bundle.aws_credentials, bundle.backend.credentials)
    identity_files = WorkloadIdentityFiles(directory / "identity", group=group)
    identity_files.write(bundle.workload_identity)
    environment = engine.build_environment(
        dict(os.environ),
        bundle.environment_variables,
        bundle.backend.region,
        {
            **credentials.environment(),
            **identity_files.environment(),
            **(bundle.api.environment() if bundle.api else {}),
        },
        run_phase=env.phase,
    )
    refresher = CredentialRefresher(
        api.refresh_credentials,
        credentials,
        redactor,
        sink.write,
        env.heartbeat_interval_seconds,
        identity=identity_files,
    )
    with refresher:
        return _run_engine(
            env,
            clients,
            directory,
            api,
            sink,
            interrupt,
            bundle,
            engine_directory,
            environment,
            user,
            init_environment=bundle.init_environment(),
        )


def _pack_workdir(directory: Path, engine_directory: Path, artifacts: Path) -> Path:
    """Archive the planned working directory into `artifacts` for the apply to restore."""
    try:
        return workspace.pack_workdir(
            directory / CONFIG_DIRECTORY,
            engine_directory,
            artifacts / WORKDIR_ARCHIVE,
            engine.DATA_DIRECTORY,
            (engine.PLAN_FILE,),
        )
    except (OSError, tarfile.TarError, ValueError) as error:
        msg = "WorkdirArchiveFailed"
        raise PhaseFailureError(msg, f"{type(error).__name__}: {error}") from error


def _upload_workdir(api: RunnerApi, sink: CloudWatchLogSink, archive: Path) -> None:
    """Upload the planned working directory, leaving the plan standing if it is refused.

    A control plane that predates the archive refuses the kind, and its apply reads
    the configuration as it always has, so the refusal is reported rather than fatal.
    """
    try:
        api.upload_file("workdir", archive)
    except ApiError as error:
        sink.write(f"working directory not uploaded, the apply will read the configuration: {error}")


def _run_engine(  # noqa: PLR0917, PLR0913
    env: RunnerEnv,
    clients: Clients,
    directory: Path,
    api: RunnerApi,
    sink: CloudWatchLogSink,
    interrupt: engine.Interrupt,
    bundle: Bundle,
    engine_directory: Path,
    environment: dict[str, str],
    user: isolation.EngineUser | None = None,
    init_environment: dict[str, str] | None = None,
) -> PhaseResult:
    """Install the engine, run the phase's subcommands, upload the artifacts and post the result.

    It runs while the credential refresher keeps the engine's AWS sessions fresh.
    Every subcommand runs as `user` when there is one. The plan artifacts are kept
    in a directory only the runner can write, never in the engine's own.
    `init_environment` is the registry credential and CLI config, for `init` alone.
    """
    try:
        binary = install.ensure_engine(
            bundle.engine,
            bundle.engine_version,
            directory / "engines",
            clients.http,
            sink,
            _engine_store(env, clients, sink),
        )
    except install.InstallError as error:
        msg = "EngineInstallFailed"
        raise PhaseFailureError(msg, str(error)) from error
    runner = engine.EngineRunner(bundle.engine, engine_directory, environment, sink, binary, interrupt, user)
    mirror_environment, after_init = _mirror(env, clients, sink, engine_directory, directory, environment)
    init_environment = {**(init_environment or {}), **mirror_environment}

    try:
        exit_code, changes, has_changes, sealed_digest = _run_subcommands(
            env, api, sink, bundle, runner, directory, engine_directory, user, init_environment, after_init
        )
    except PhaseFailureError as failure:
        if failure.error not in ENGINE_FAILURES:
            raise
        raise PhaseFailureError(failure.error, failure.cause, diagnostics.parse_diagnostics(sink.lines)) from failure

    sink.flush()
    try:
        api.upload_text("log", sink.text())
    except ApiError as error:
        msg = "ArtifactUploadFailed"
        raise PhaseFailureError(msg, str(error)) from error

    result = PhaseResult(
        run_id=env.run_id,
        phase=env.phase,
        exit_code=exit_code,
        changes=changes,
        has_changes=has_changes,
        plan_sha256=sealed_digest,
    )
    try:
        api.post_phase_result(result)
    except ApiError as error:
        msg = "PhaseResultPostFailed"
        raise PhaseFailureError(msg, str(error)) from error
    return result


def _run_subcommands(  # noqa: PLR0917, PLR0913
    env: RunnerEnv,
    api: RunnerApi,
    sink: CloudWatchLogSink,
    bundle: Bundle,
    runner: engine.EngineRunner,
    directory: Path,
    engine_directory: Path,
    user: isolation.EngineUser | None,
    init_environment: dict[str, str],
    after_init: Callable[[], None] | None,
) -> tuple[int, Changes, bool, str | None]:
    """Run the phase's engine subcommands and upload what they produced.

    A plan hashes the sealed plan it uploads. An apply downloads the saved plan into
    the runner's own artifacts directory, checks it against the digest bound to the
    run and applies that file.

    Returns:
        The exit code, the change counts, whether the plan has changes and, from a
        plan, the SHA-256 of the plan file it uploaded.

    Raises:
        PhaseFailureError: A subcommand failed, an artifact could not be moved or the
            saved plan is not the one the plan phase sealed.
    """
    artifacts = directory / "artifacts"
    artifacts.mkdir(mode=0o755, exist_ok=True)
    sealed_plan = artifacts / engine.PLAN_FILE
    plan_json_path = artifacts / engine.PLAN_JSON_FILE
    changes = Changes()
    has_changes = False
    sealed_digest: str | None = None

    if env.phase == "plan":
        exit_code, changes, has_changes, plan_json = _run_plan(
            runner,
            sealed_plan,
            destroy=bundle.is_destroy,
            options=_plan_options(bundle),
            lock=not bundle.plan_only,
            init_environment=init_environment,
            user=user,
            after_init=after_init,
        )
        plan_json_path.write_text(plan_json)
        sealed_digest = plan_sha256(sealed_plan)
        try:
            api.upload_file("plan", sealed_plan)
            api.upload_file("plan_json", plan_json_path)
        except ApiError as error:
            msg = "ArtifactUploadFailed"
            raise PhaseFailureError(msg, str(error)) from error
        if has_changes and not bundle.plan_only:
            _upload_workdir(api, sink, _pack_workdir(directory, engine_directory, artifacts))
    else:
        if not bundle.artifacts.plan_get_url:
            msg = "PlanUnavailable"
            raise PhaseFailureError(msg, "the apply phase bundle carries no plan get url")
        try:
            api.download(bundle.artifacts.plan_get_url, sealed_plan)
        except ApiError as error:
            msg = "PlanDownloadFailed"
            raise PhaseFailureError(msg, str(error)) from error
        verify_plan(sealed_plan, bundle.artifacts.plan_sha256)
        sealed_plan.chmod(0o644)
        sink.write(f"applying the saved plan {bundle.artifacts.plan_sha256} from the plan phase")
        exit_code, changes = _run_apply(
            runner, sink, sealed_plan, init_environment=init_environment, after_init=after_init
        )
        _upload_outputs(runner, api, sink)
    return exit_code, changes, has_changes, sealed_digest


def report_failure(
    env: RunnerEnv,
    api: RunnerApi,
    error: str,
    cause: str,
    found: list[Diagnostic] | None = None,
) -> None:
    """Post a failed phase to the API, which fails the task with `error`.

    Without a run token there is nothing to post with, so the task's own stop is
    what fails the phase. A report carrying diagnostics the API refuses is posted
    again without them, so they can never cost the failure its name. A post the API
    refuses otherwise is left to that stop as well.
    """
    if not api.has_token:
        print("no run token, so the task stop reports this failure", file=sys.stderr, flush=True)  # noqa: T201
        return
    result = PhaseResult(
        run_id=env.run_id, phase=env.phase, exit_code=1, error=cause, error_name=error, diagnostics=found or []
    )
    try:
        api.post_phase_result(result)
    except ApiError as failure:
        if not result.diagnostics:
            print(f"failure report not accepted: {failure}", file=sys.stderr, flush=True)  # noqa: T201
            return
        report_failure(env, api, error, cause)


def run(env: RunnerEnv, clients: Clients, directory: Path, interrupt: engine.Interrupt | None = None) -> int:
    """Execute the phase and report a failure to the API, never raising."""
    redactor = Redactor(_initial_secrets(env))
    api = RunnerApi(env, clients.http)
    try:
        execute(env, clients, directory, redactor, api, interrupt)
    except PhaseFailureError as failure:
        print(redactor.scrub(f"{failure.error}: {failure.cause}"), file=sys.stderr, flush=True)  # noqa: T201
        report_failure(env, api, failure.error, redactor.scrub(failure.cause), failure.diagnostics)
        return 1
    except Exception as error:  # noqa: BLE001
        cause = redactor.scrub(f"{type(error).__name__}: {error}")
        print(f"unexpected failure: {cause}", file=sys.stderr, flush=True)  # noqa: T201
        report_failure(env, api, "RunnerFailed", cause)
        return 1
    return 0


def main() -> int:
    """Read the environment, build the clients and run one phase in the fixed run directory."""
    try:
        env = RunnerEnv.from_environ()
    except RunnerEnvError as error:
        print(str(error), file=sys.stderr, flush=True)  # noqa: T201
        return 2
    clients = Clients.build(env.region)
    interrupt = engine.Interrupt()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: interrupt.trigger("the task was asked to stop"))
    shutil.rmtree(RUN_DIRECTORY, ignore_errors=True)
    RUN_DIRECTORY.mkdir(mode=0o700, parents=True)
    try:
        return run(env, clients, RUN_DIRECTORY, interrupt)
    finally:
        shutil.rmtree(RUN_DIRECTORY, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
