"""Running the Terraform or OpenTofu binary and streaming its combined output."""

from __future__ import annotations

import json
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Any, cast

from app.isolation import EngineUser, sweep
from app.models import Changes, Engine, Phase

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from app.logs import LogSink

PLAN_FILE = "plan.tfplan"
PLAN_JSON_FILE = "plan.json"
NO_CHANGES_EXIT = 0
CHANGES_EXIT = 2

APPLY_SUMMARY = re.compile(
    r"^(?:Apply|Destroy) complete! Resources:"
    r"(?:\s*(?P<imported>\d+) imported,)?"
    r"(?:\s*(?P<add>\d+) added,)?"
    r"(?:\s*(?P<change>\d+) changed,)?"
    r"\s*(?P<destroy>\d+) destroyed\."
)

BASE_ENVIRONMENT = {
    "TF_IN_AUTOMATION": "1",
    "TF_INPUT": "0",
    "TF_CLI_ARGS": "-no-color",
    "CHECKPOINT_DISABLE": "1",
    "TF_PLUGIN_CACHE_DIR": "/opt/terraform-plugin-cache",
    "TF_REGISTRY_DISCOVERY_RETRY": "4",
}


RUN_PHASE_VARIABLE = "TF_VAR_webbpulse_run_phase"
"""The phase a configuration can read as `var.webbpulse_run_phase` to pick a reader or writer role.

Set after the workspace's own variables so none can override it. It is only a
selector: the plan session's policy is what keeps a plan off a writer role. A
configuration declares it `ephemeral` so a saved plan does not carry `plan` into
the apply, and defaults it to `apply` so HCP Terraform, which never sets it,
keeps using the writers. An engine ignores it where it is undeclared.
"""

INTERRUPTED_EXIT = 130
"""The exit code a subcommand reports when an interrupt kept it from running."""

INIT_RETRY_DELAYS: tuple[float, ...] = (30.0, 90.0)
"""How long `initialise` waits before each further `init` when an upstream registry failed.

The engine already retries each registry request with backoff, as many times as
`TF_REGISTRY_DISCOVERY_RETRY` allows, so these cover a failure that outlasts it.
"""

REGISTRY_FAILURES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?P<status>5\d\d(?: [A-Za-z][A-Za-z ]*[A-Za-z])?) returned from (?P<host>[A-Za-z0-9.-]+)"),
    re.compile(
        r"unsuccessful request to https?://(?P<host>[A-Za-z0-9.-]+)\S*: "
        r"(?P<status>5\d\d(?: [A-Za-z][A-Za-z ]*[A-Za-z])?)"
    ),
    re.compile(
        r"https?://(?P<host>[A-Za-z0-9.-]+)[^\s\"]*\"?: "
        r"(?P<status>context deadline exceeded|[^:]*Client\.Timeout exceeded)"
    ),
    re.compile(r"could not connect to (?P<host>[A-Za-z0-9.-]+?): (?P<status>failed to request discovery document)"),
)
"""How Terraform and OpenTofu report a registry or release host that answered 5xx or not at all."""


class EngineError(RuntimeError):
    """The engine binary is not on PATH."""


class Interrupt:
    """A stop request shared by the heartbeat, the signal handler and the engine.

    Triggering it sends SIGINT to the running subcommand, which the engine treats
    as a graceful stop that releases the state lock, and keeps any later
    subcommand from starting.
    """

    def __init__(self) -> None:
        """Start with no stop requested and no subcommand tracked."""
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._stopped = threading.Event()
        self.reason = ""

    @property
    def requested(self) -> bool:
        """Whether a stop has been asked for."""
        return bool(self.reason)

    def trigger(self, reason: str) -> None:
        """Ask the engine to stop, keeping the first reason given."""
        with self._lock:
            if not self.reason:
                self.reason = reason
            process = self._process
        self._stopped.set()
        if process is not None and process.poll() is None:
            process.send_signal(signal.SIGINT)

    def wait(self, seconds: float) -> bool:
        """Sleep for `seconds` unless a stop comes first.

        Args:
            seconds: How long to wait.

        Returns:
            Whether a stop was requested before or during the wait.
        """
        return self._stopped.wait(seconds)

    def attach(self, process: subprocess.Popen[str]) -> None:
        """Track the running subcommand, stopping it at once if a stop came first."""
        with self._lock:
            self._process = process
            requested = bool(self.reason)
        if requested and process.poll() is None:
            process.send_signal(signal.SIGINT)

    def detach(self) -> None:
        """Forget the subcommand once it has exited."""
        with self._lock:
            self._process = None


def registry_outage(lines: Sequence[str]) -> str | None:
    """Name the upstream registry failure an `init`'s output reports, if it reports one.

    The engine wraps its diagnostics, so the lines are read as one text.

    Args:
        lines: The output of one `init`.

    Returns:
        `<host> failed (<status>)` for the last registry or release host failure
        printed, or None when the output names none and the failure is the
        configuration's own.
    """
    text = " ".join(line.strip() for line in lines)
    matches = [match for pattern in REGISTRY_FAILURES for match in pattern.finditer(text)]
    if not matches:
        return None
    last = max(matches, key=lambda match: match.start())
    return f"{last.group('host').rstrip('.')} failed ({last.group('status')})"


@dataclass(frozen=True)
class InitOutcome:
    """How `initialise` ended.

    Attributes:
        exit_code: The last `init`'s exit code.
        attempts: How many times `init` ran.
        outage: The upstream registry failure the last `init` reported, None when it named none.
    """

    exit_code: int
    attempts: int
    outage: str | None = None

    def describe(self) -> str:
        """The failure cause the phase reports, naming an upstream outage when there was one.

        Returns:
            A one line cause for a failed `init`.
        """
        if self.outage is None:
            return f"init exited {self.exit_code}"
        return (
            f"init exited {self.exit_code} after {self.attempts} attempts: {self.outage}. "
            "The upstream provider registry is failing, not this workspace's configuration; "
            "run the plan again once it recovers."
        )


def resolve_binary(engine: Engine) -> str:
    """Find the engine on PATH, failing loudly rather than at the first invocation."""
    path = shutil.which(engine)
    if path is None:
        msg = f"{engine} is not on PATH"
        raise EngineError(msg)
    return path


class EngineRunner:
    """Invokes engine subcommands in one working directory with one credential set.

    With a `user` every subcommand runs as that user, and every process of the user
    is killed once the subcommand exits, before its output is read to the end.
    """

    def __init__(  # noqa: PLR0917, PLR0913
        self,
        engine: Engine,
        directory: Path,
        environment: dict[str, str],
        sink: LogSink,
        binary: str | None = None,
        interrupt: Interrupt | None = None,
        user: EngineUser | None = None,
    ) -> None:
        """Bind the runner to its working directory, environment, log sink and engine user."""
        self._binary = binary or resolve_binary(engine)
        self._interrupt = interrupt or Interrupt()
        self._engine = engine
        self._directory = directory
        self._environment = environment
        self._sink = sink
        self._user = user
        self._output: list[str] = []

    @property
    def directory(self) -> Path:
        """The working directory every subcommand runs in."""
        return self._directory

    def _identity(self) -> dict[str, Any]:
        """The Popen arguments that drop a subcommand to the engine user, empty without one."""
        if self._user is None:
            return {}
        return {"user": self._user.uid, "group": self._user.gid, "extra_groups": []}

    def _stream(self, stream: IO[str]) -> None:
        """Copy a subcommand's combined output to the sink until every writer has closed it."""
        for line in stream:
            self._output.append(line)
            self._sink.write(line)
        stream.close()

    def run(
        self,
        arguments: Sequence[str],
        *,
        capture: bool = False,
        extra_environment: Mapping[str, str] | None = None,
    ) -> tuple[int, str]:
        """Run one subcommand, streaming combined output to the sink line by line.

        `capture` returns stdout instead of streaming it, for the JSON producing
        subcommands whose output is a document rather than progress.
        `extra_environment` is added for this subcommand alone. Once an interrupt
        is requested no subcommand starts and each reports `INTERRUPTED_EXIT`.
        The exit code is the one the runner saw the engine exit with, and the
        engine user is swept before the output is read to its end, so nothing the
        engine left running can add to it.
        """
        if self._interrupt.requested:
            self._sink.write(f"skipped {self._engine} {' '.join(arguments)}: {self._interrupt.reason}")
            return INTERRUPTED_EXIT, ""
        command = [self._binary, *arguments]
        self._output = []
        environment = {
            **self._environment,
            **(extra_environment or {}),
            **(self._user.environment() if self._user else {}),
        }
        self._sink.write(f"$ {self._engine} {' '.join(arguments)}")
        if capture:
            return self._run_captured(command, environment)
        process = subprocess.Popen(  # noqa: S603
            command,
            cwd=self._directory,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            **self._identity(),
        )
        if process.stdout is None:
            msg = "the engine process has no output pipe"
            raise EngineError(msg)
        reader = threading.Thread(target=self._stream, args=(process.stdout,), daemon=True)
        reader.start()
        self._interrupt.attach(process)
        try:
            exit_code = process.wait()
        finally:
            self._interrupt.detach()
            sweep(self._user)
        reader.join()
        return exit_code, ""

    def _run_captured(self, command: list[str], environment: dict[str, str]) -> tuple[int, str]:
        """Run one subcommand into runner owned files, returning its exit code and stdout.

        The files are read only after the engine user is swept, so the document is
        what the engine printed before it exited and nothing written after.
        """
        with tempfile.TemporaryFile("w+") as stdout, tempfile.TemporaryFile("w+") as stderr:
            process = subprocess.Popen(  # noqa: S603
                command,
                cwd=self._directory,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                text=True,
                **self._identity(),
            )
            self._interrupt.attach(process)
            try:
                exit_code = process.wait()
            finally:
                self._interrupt.detach()
                sweep(self._user)
            stderr.seek(0)
            for line in stderr.read().splitlines():
                self._sink.write(line)
            stdout.seek(0)
            return exit_code, stdout.read()

    def init(self, extra_environment: Mapping[str, str] | None = None) -> int:
        """Initialise the working directory against the S3 backend.

        `extra_environment` carries the registry credential, which only `init`
        needs, since it is the one subcommand that downloads modules.
        """
        exit_code, _ = self.run(["init", "-input=false"], extra_environment=extra_environment)
        return exit_code

    def initialise(
        self,
        extra_environment: Mapping[str, str] | None = None,
        retry_delays: Sequence[float] | None = None,
    ) -> InitOutcome:
        """Run `init`, running it again after each delay while an upstream registry is failing.

        An `init` that fails without naming a registry failure is the
        configuration's own and is not retried, and neither is one an interrupt
        stopped or that an interrupt arrives after.

        Args:
            extra_environment: The variables only `init` gets, as for `init`.
            retry_delays: The seconds to wait before each further attempt, `INIT_RETRY_DELAYS` when None.

        Returns:
            The last attempt's exit code, the number of attempts and the upstream
            failure it reported, if any.
        """
        attempts = 0
        delays = list(INIT_RETRY_DELAYS if retry_delays is None else retry_delays)
        while True:
            exit_code = self.init(extra_environment)
            attempts += 1
            if exit_code == 0:
                return InitOutcome(exit_code, attempts)
            outage = registry_outage(self._output)
            if outage is None or not delays or self._interrupt.requested:
                return InitOutcome(exit_code, attempts, outage)
            delay = delays.pop(0)
            self._sink.write(f"{outage}; running init again in {delay:g}s")
            if self._interrupt.wait(delay):
                return InitOutcome(exit_code, attempts, outage)

    def plan(self, *, destroy: bool = False, options: Sequence[str] = (), lock: bool = True) -> int:
        """Produce a plan file, a destroy plan when `destroy`, returning the detailed exit code.

        `options` are the run's own plan flags, from `plan_options`. Without `lock` the
        plan reads state under `-lock=false`, which is how a plan only run stays out of
        an apply's way.
        """
        locking = "-lock-timeout=120s" if lock else "-lock=false"
        arguments = ["plan", "-input=false", locking, f"-out={PLAN_FILE}", "-detailed-exitcode"]
        if destroy:
            arguments.append("-destroy")
        arguments.extend(options)
        exit_code, _ = self.run(arguments)
        return exit_code

    def show_plan_json(self, plan: Path | None = None) -> tuple[int, str]:
        """Render a plan file as JSON, the working directory's own unless `plan` names another."""
        return self.run(["show", "-json", str(plan) if plan else PLAN_FILE], capture=True)

    def apply(self, plan: Path | None = None) -> int:
        """Apply a saved plan file, the working directory's own unless `plan` names another.

        Args:
            plan: The saved plan file to apply, `PLAN_FILE` in the working directory when `None`.

        Returns:
            The engine's exit code.
        """
        exit_code, _ = self.run(["apply", "-input=false", "-lock-timeout=120s", str(plan) if plan else PLAN_FILE])
        return exit_code

    def output_json(self) -> tuple[int, str]:
        """Read the root module outputs as JSON, captured rather than logged."""
        return self.run(["output", "-json"], capture=True)


def plan_options(
    *,
    target_addrs: Sequence[str] = (),
    replace_addrs: Sequence[str] = (),
    refresh: bool = True,
    refresh_only: bool = False,
    var_file: str | None = None,
) -> list[str]:
    """The plan flags a run asked for, as the cloud backend passes them to an HCP run.

    Each address is one argument, so nothing in it is ever split or read by a shell.
    """
    options: list[str] = []
    if refresh_only:
        options.append("-refresh-only")
    if not refresh:
        options.append("-refresh=false")
    options.extend(f"-target={address}" for address in target_addrs)
    options.extend(f"-replace={address}" for address in replace_addrs)
    if var_file:
        options.append(f"-var-file={var_file}")
    return options


TASK_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
        "ECS_CONTAINER_METADATA_URI",
        "ECS_CONTAINER_METADATA_URI_V4",
    }
)
"""What the ECS agent gives the task to reach its role's credentials and metadata."""

VENDED_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SECURITY_TOKEN",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_ROLE_ARN",
        "AWS_ROLE_SESSION_NAME",
    }
)
"""Variables that would take the engine's AWS credentials from somewhere other than the vended profiles."""

DATA_DIRECTORY = ".terraform"
"""The engine's data directory, relative to the working directory every subcommand runs in."""

RUNNER_ONLY_KEYS: frozenset[str] = TASK_CREDENTIAL_KEYS | VENDED_CREDENTIAL_KEYS | {"TASK_TOKEN", "RUN_TOKEN"}
"""The runner's own variables, none of which the engine may inherit."""


def build_environment(
    base: dict[str, str],
    bundle_environment: dict[str, str],
    region: str,
    credential_environment: dict[str, str] | None = None,
    *,
    run_phase: Phase,
) -> dict[str, str]:
    """Assemble the engine's environment without letting the runner's own tokens through.

    `credential_environment` points the SDK at the vended run and state profiles,
    which the runner rotates in place. Static keys from anywhere would win over a
    profile and never rotate, so neither the task nor a workspace variable may set
    them, and no path to the task role's credentials survives either, though that
    role reaches nothing but the runner's log stream. `run_phase` is exported as
    `RUN_PHASE_VARIABLE`. `TF_DATA_DIR` is the relative `DATA_DIRECTORY`, so module
    paths, and every `path.module` built from them, match HCP's and stay the same
    from one run directory to the next.
    """
    blocked = TASK_CREDENTIAL_KEYS | VENDED_CREDENTIAL_KEYS
    environment = {key: value for key, value in base.items() if key not in RUNNER_ONLY_KEYS}
    environment.update(BASE_ENVIRONMENT)
    environment["AWS_REGION"] = region
    environment["AWS_DEFAULT_REGION"] = region
    environment["TF_DATA_DIR"] = DATA_DIRECTORY
    environment.update({key: value for key, value in bundle_environment.items() if key not in blocked})
    environment.update(credential_environment or {})
    environment[RUN_PHASE_VARIABLE] = run_phase
    return environment


def _actions(change_block: object) -> list[object] | None:
    """The `actions` list of one plan JSON change object, or `None` when it has none."""
    if not isinstance(change_block, dict):
        return None
    raw_actions: object = cast("dict[str, object]", change_block).get("actions")
    if not isinstance(raw_actions, list):
        return None
    return cast("list[object]", raw_actions)


def _resource_actions(entry: object) -> list[object] | None:
    """The actions of one `resource_changes` entry, which nests its change object under `change`."""
    if not isinstance(entry, dict):
        return None
    return _actions(cast("dict[str, object]", entry).get("change"))


def _count_resources(entries: object) -> Changes:
    """Count adds, changes and destroys across the plan JSON's `resource_changes` entries."""
    if not isinstance(entries, list):
        return Changes()
    add = change = destroy = 0
    for entry in cast("list[object]", entries):
        actions = _resource_actions(entry)
        if actions is None or actions in (["no-op"], ["read"]):
            continue
        if actions == ["create"]:
            add += 1
        elif actions == ["delete"]:
            destroy += 1
        elif actions == ["update"]:
            change += 1
        elif "create" in actions and "delete" in actions:
            add += 1
            destroy += 1
    return Changes(add=add, change=change, destroy=destroy)


def _moves_state(entry: object) -> bool:
    """Whether one `resource_changes` entry changes what state tracks without changing the resource.

    An import and a move arrive with only a `no-op` action, and a `removed` block
    that keeps the object arrives as `forget`. None of them counts as an add,
    change or destroy, yet each still needs an apply to write state.
    """
    if not isinstance(entry, dict):
        return False
    fields = cast("dict[str, object]", entry)
    actions = _resource_actions(fields)
    if actions is not None and "forget" in actions:
        return True
    change = fields.get("change")
    if isinstance(change, dict) and cast("dict[str, object]", change).get("importing") is not None:
        return True
    previous = fields.get("previous_address")
    return isinstance(previous, str) and bool(previous) and previous != fields.get("address")


def _state_moves(entries: object) -> bool:
    """Whether any of the plan JSON's `resource_changes` entries imports, moves or forgets a resource."""
    if not isinstance(entries, list):
        return False
    return any(_moves_state(entry) for entry in cast("list[object]", entries))


def _outputs_change(entries: object) -> bool:
    """Whether any change object of the plan JSON's `output_changes` map does something other than `no-op`."""
    if not isinstance(entries, dict):
        return False
    for entry in cast("dict[str, object]", entries).values():
        actions = _actions(entry)
        if actions is not None and actions != ["no-op"]:
            return True
    return False


def parse_changes(plan_json: str) -> tuple[Changes, bool]:
    """Count resource changes from a plan's JSON and say whether the plan changes anything.

    Terraform omits `resource_changes` from a plan that changes no resource, and a
    plan that changes only root module outputs still has changes: applying it is
    what writes those outputs to state. So does a plan that only imports, moves or
    forgets resources, which counts no add, change or destroy.

    Args:
        plan_json: The engine's `show -json` rendering of the saved plan.

    Returns:
        The add, change and destroy counts from `resource_changes`, and whether a
        resource, its place in state, or an output changes. Unparseable JSON counts as no changes.
    """
    try:
        document: object = json.loads(plan_json)
    except json.JSONDecodeError:
        return Changes(), False
    if not isinstance(document, dict):
        return Changes(), False
    plan = cast("dict[str, object]", document)
    counts = _count_resources(plan.get("resource_changes"))
    resources_change = bool(counts.add or counts.change or counts.destroy)
    state_moves = _state_moves(plan.get("resource_changes"))
    return counts, resources_change or state_moves or _outputs_change(plan.get("output_changes"))


def parse_apply_changes(lines: Sequence[str]) -> Changes | None:
    """Counts from the engine's closing `Apply complete!` or `Destroy complete!` line.

    The last matching line wins, and None means the engine printed no summary.
    """
    for line in reversed(lines):
        match = APPLY_SUMMARY.match(line.strip())
        if match is not None:
            return Changes(
                add=int(match.group("add") or 0),
                change=int(match.group("change") or 0),
                destroy=int(match.group("destroy")),
            )
    return None
