"""Evaluating the policy sets attached to a workspace against its plan with OPA.

Bundles are fetched and unpacked before the engine starts, while their URLs are fresh
and before any plan code has run, into a directory only the runner can write. After the
plan each policy's query is evaluated on its own by the `opa` binary the image pins.

Rego is somebody else's code, so OPA runs as the engine user with an empty environment
and without the builtins that reach the network or read the process environment.

A query answers with the list of its violations, as HCP Terraform expects: empty passes
and anything in it fails. Every other answer (undefined, not a list, an evaluation error,
a set that could not be fetched) is an error, which counts as a failure at the policy's
own enforcement level, so a policy that could not be judged never reads as passed.
"""

from __future__ import annotations

import gzip
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.api import ApiError
from app.isolation import sweep
from app.models import EnforcementLevel  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.api import RunnerApi
    from app.engine import Interrupt
    from app.isolation import EngineUser
    from app.models import Bundle, BundlePolicy, BundlePolicySet

OPA_BINARY: Final = "opa"

FORBIDDEN_BUILTINS: Final = frozenset({"http.send", "net.lookup_ip_addr", "opa.runtime"})
"""The builtins that reach the network or read the environment, which no policy may call."""

MAX_BUNDLE_BYTES: Final = 10_000_000
"""The largest bundle archive unpacked, the ceiling the API settles an upload under."""

MAX_UNPACKED_BYTES: Final = 50_000_000
"""The most a bundle may decompress to, which bounds what a small archive can expand into."""

MAX_MEMBERS: Final = 2_000
"""The most entries a bundle may hold."""

EVALUATION_TIMEOUT_SECONDS: Final = 60
"""How long OPA may spend evaluating one policy."""

PROCESS_TIMEOUT_SECONDS: Final = 120
"""How long one OPA process may live, which also covers loading a large plan."""

MAX_OUTPUT_BYTES: Final = 5_000_000
"""The most OPA output read for one policy."""

MAX_MESSAGES: Final = 50
"""The most violations kept for one policy."""

MESSAGE_MAX_LENGTH: Final = 1_000

SET_WITHOUT_POLICIES: Final = "(no policies)"
"""The name a set that declares no policy is reported under."""

type PolicyStatus = Literal["passed", "failed", "errored"]

type PolicyOutcome = Literal["passed", "soft_failed", "hard_failed"]
"""What the results mean for the run: carry on, wait for an override, or stop."""


class PolicyBundleError(RuntimeError):
    """A policy bundle was refused or could not be unpacked."""


class PolicyEvaluationError(RuntimeError):
    """OPA could not judge a policy."""


class PolicyResult(BaseModel):
    """What one policy made of the plan."""

    model_config = ConfigDict(frozen=True)

    policy_set_id: str
    policy_set_name: str
    policy_name: str
    enforcement_level: EnforcementLevel
    status: PolicyStatus
    messages: list[str] = Field(default_factory=list[str])
    """The violations of a failed policy, or why an errored one could not be judged."""


class PolicyReport(BaseModel):
    """Every policy's result and what they add up to, the uploaded `policy_results` artifact."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    outcome: PolicyOutcome
    results: list[PolicyResult]


class OpaExpression(BaseModel):
    """The value of one expression of a query."""

    value: object


class OpaResult(BaseModel):
    """One set of bindings a query holds for."""

    expressions: list[OpaExpression]


class OpaError(BaseModel):
    """One error OPA reports."""

    message: str = ""


class OpaOutput(BaseModel):
    """What `opa eval --format json` prints. An undefined query prints neither field."""

    result: list[OpaResult] = Field(default_factory=list[OpaResult])
    errors: list[OpaError] = Field(default_factory=list[OpaError])


@dataclass(frozen=True)
class PreparedPolicySet:
    """One policy set, unpacked and ready to evaluate, or the reason it is not."""

    policy_set: BundlePolicySet
    directory: Path | None
    problem: str = ""


def _member_target(name: str, directory: Path) -> Path:
    """Where an archive member lands, refusing any name that leaves `directory`.

    Raises:
        PolicyBundleError: The name is absolute, climbs with `..` or carries a
            backslash or NUL.
    """
    path = PurePosixPath(name)
    target = directory.joinpath(*path.parts)
    if path.is_absolute() or ".." in path.parts or "\\" in name or "\0" in name:
        msg = f"the policy bundle has a member that escapes its directory: {name!r}"
        raise PolicyBundleError(msg)
    if not target.resolve().is_relative_to(directory.resolve()):
        msg = f"the policy bundle has a member that escapes its directory: {name!r}"
        raise PolicyBundleError(msg)
    return target


def _decompressed(archive: Path) -> bytes:
    """The archive's tar stream, refusing one that expands past `MAX_UNPACKED_BYTES`."""
    if archive.stat().st_size > MAX_BUNDLE_BYTES:
        msg = f"the policy bundle is over {MAX_BUNDLE_BYTES} bytes"
        raise PolicyBundleError(msg)
    with gzip.open(archive, "rb") as stream:
        content = stream.read(MAX_UNPACKED_BYTES + 1)
    if len(content) > MAX_UNPACKED_BYTES:
        msg = f"the policy bundle unpacks to more than {MAX_UNPACKED_BYTES} bytes"
        raise PolicyBundleError(msg)
    return content


def _write_members(handle: tarfile.TarFile, directory: Path) -> None:
    """Write the archive's regular files and directories, refusing every other kind.

    Contents are copied into new files, so no link, device, owner or mode in the
    archive is ever applied.
    """
    unpacked = 0
    for count, member in enumerate(handle, start=1):
        unpacked += member.size
        if count > MAX_MEMBERS or unpacked > MAX_UNPACKED_BYTES:
            msg = f"the policy bundle holds more than {MAX_MEMBERS} members or {MAX_UNPACKED_BYTES} bytes"
            raise PolicyBundleError(msg)
        target = _member_target(member.name, directory)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        source = handle.extractfile(member) if member.isreg() else None
        if source is None:
            msg = f"the policy bundle has a member that is not a regular file: {member.name!r}"
            raise PolicyBundleError(msg)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as written:
            shutil.copyfileobj(source, written)


def unpack_bundle(archive: Path, directory: Path) -> None:
    """Unpack a gzipped policy bundle into a new `directory`.

    Args:
        archive: The downloaded archive.
        directory: Where its files go. It must not exist yet.

    Raises:
        PolicyBundleError: The archive is unreadable or over a limit, or a member leaves
            the directory, repeats a path, or is a link or device.
    """
    directory.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(_decompressed(archive)), mode="r:") as handle:
            _write_members(handle, directory)
    except (tarfile.TarError, OSError, EOFError, ValueError, zlib.error) as error:
        msg = f"the policy bundle could not be unpacked: {type(error).__name__}"
        raise PolicyBundleError(msg) from error


def _policies_directory(root: Path, policies_path: str) -> Path:
    """The directory in an unpacked bundle holding the policies.

    Raises:
        PolicyBundleError: The path leaves the bundle or names no directory in it.
    """
    target = _member_target(policies_path, root)
    if not target.is_dir():
        msg = f"the policy bundle has no directory {policies_path!r}"
        raise PolicyBundleError(msg)
    return target


def prepare(
    policy_sets: Sequence[BundlePolicySet], directory: Path, api: RunnerApi, log: Callable[[str], None]
) -> list[PreparedPolicySet]:
    """Fetch and unpack every set, keeping the reason for each one that cannot be.

    Args:
        policy_sets: The sets the run's bundle carries.
        directory: A runner owned directory to work in, created when there is a set.
        api: The client that downloads each bundle.
        log: Where notes for the run's log go.

    Returns:
        One entry per set, in order.
    """
    prepared: list[PreparedPolicySet] = []
    for index, policy_set in enumerate(policy_sets):
        if policy_set.source_url is None:
            reason = policy_set.unavailable_reason or "the set has no bundle to fetch"
            prepared.append(PreparedPolicySet(policy_set, None, reason))
            continue
        archive = directory / f"{index}.tar.gz"
        root = directory / str(index)
        try:
            api.download(policy_set.source_url, archive)
            unpack_bundle(archive, root)
            prepared.append(PreparedPolicySet(policy_set, _policies_directory(root, policy_set.policies_path)))
        except ApiError as error:
            prepared.append(PreparedPolicySet(policy_set, None, f"the policy bundle {error}"))
        except PolicyBundleError as error:
            prepared.append(PreparedPolicySet(policy_set, None, str(error)))
        if policy_set.policy_tool_version not in {"", "latest"}:
            log(
                f"policy set {policy_set.name} asks for OPA {policy_set.policy_tool_version}; "
                "the runner evaluates it with the version it ships"
            )
    return prepared


def policy_input(plan_json: str, bundle: Bundle) -> str:
    """The input document policies read.

    The plan's own fields sit at the top, where Rego written for `terraform show -json`
    looks, and again under `plan` beside `run`, where Rego written for HCP Terraform
    does. With one shape alone, a policy written for the other would find nothing and pass.

    Args:
        plan_json: The plan as `show -json` printed it.
        bundle: The run's bundle.

    Returns:
        The document as JSON.

    Raises:
        PolicyEvaluationError: The plan is not a JSON object.
    """
    try:
        plan: object = json.loads(plan_json)
    except ValueError as error:
        msg = "the plan JSON could not be read"
        raise PolicyEvaluationError(msg) from error
    if not isinstance(plan, dict):
        msg = "the plan JSON is not an object"
        raise PolicyEvaluationError(msg)
    fields = cast("dict[str, object]", plan)
    run = {
        "id": bundle.run_id,
        "is_destroy": bundle.is_destroy,
        "refresh_only": bundle.refresh_only,
        "speculative": bundle.plan_only,
        "workspace": {"id": bundle.workspace_id, "working_directory": bundle.working_directory},
    }
    return json.dumps({**fields, "plan": fields, "run": run})


class OpaEvaluator:
    """Runs the `opa` binary over one input document."""

    def __init__(self, directory: Path, interrupt: Interrupt, user: EngineUser | None) -> None:
        """Bind to a runner owned directory, the run's stop request and the user OPA runs as."""
        self._directory = directory
        self._interrupt = interrupt
        self._user = user
        self._input = directory / "input.json"
        self._capabilities = directory / "capabilities.json"

    def start(self, document: str) -> None:
        """Write the input document and the capabilities every evaluation is held to.

        Raises:
            PolicyEvaluationError: OPA is missing or would not list its capabilities.
        """
        self._input.write_text(document)
        listed: object = json.loads(self._run(["capabilities", "--current"], self._directory) or "null")
        if not isinstance(listed, dict):
            msg = "OPA did not list its capabilities"
            raise PolicyEvaluationError(msg)
        capabilities = cast("dict[str, object]", listed)
        builtins = cast("list[dict[str, object]]", capabilities.get("builtins", []))
        allowed = [builtin for builtin in builtins if builtin.get("name") not in FORBIDDEN_BUILTINS]
        self._capabilities.write_text(json.dumps({**capabilities, "builtins": allowed, "allow_net": []}))

    def _run(self, arguments: list[str], directory: Path) -> str:
        """Run OPA with an empty environment, returning what it printed.

        Raises:
            PolicyEvaluationError: It is missing, was stopped, ran too long or printed too much.
        """
        binary = shutil.which(OPA_BINARY)
        if binary is None:
            msg = "opa is not on PATH"
            raise PolicyEvaluationError(msg)
        if self._interrupt.requested:
            msg = f"the evaluation was stopped: {self._interrupt.reason}"
            raise PolicyEvaluationError(msg)
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(  # noqa: S603
                [binary, *arguments],
                cwd=directory,
                env={},
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                text=True,
                user=self._user.uid if self._user else None,
                group=self._user.gid if self._user else None,
                extra_groups=[] if self._user else None,
            )
            self._interrupt.attach(process)
            try:
                process.wait(PROCESS_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired as error:
                msg = f"OPA ran for more than {PROCESS_TIMEOUT_SECONDS} seconds"
                raise PolicyEvaluationError(msg) from error
            finally:
                self._interrupt.detach()
                process.kill()
                process.wait()
                sweep(self._user)
            output.seek(0)
            printed = output.read(MAX_OUTPUT_BYTES + 1)
        if len(printed) > MAX_OUTPUT_BYTES:
            msg = f"OPA printed more than {MAX_OUTPUT_BYTES} bytes"
            raise PolicyEvaluationError(msg)
        return printed.decode(errors="replace")

    def violations(self, query: str, policies: Path) -> list[object]:
        """Evaluate one query over the policies in a directory.

        Args:
            query: The Rego query, such as `data.terraform.deny`.
            policies: The directory whose Rego and data files are loaded.

        Returns:
            The violations, empty when the policy passes.

        Raises:
            PolicyEvaluationError: OPA reported an error, or the query was undefined or
                answered with anything but one list.
        """
        printed = self._run(
            [
                "eval",
                "--format=json",
                "--strict-builtin-errors",
                f"--timeout={EVALUATION_TIMEOUT_SECONDS}s",
                f"--capabilities={self._capabilities}",
                f"--input={self._input}",
                "--data=.",
                "--",
                query,
            ],
            policies,
        )
        try:
            output = OpaOutput.model_validate_json(printed)
        except ValidationError as error:
            msg = "OPA did not answer with a result"
            raise PolicyEvaluationError(msg) from error
        if output.errors:
            raise PolicyEvaluationError("; ".join(error.message for error in output.errors))
        values = [expression.value for result in output.result for expression in result.expressions]
        if not values:
            msg = f"the query {query} is undefined"
            raise PolicyEvaluationError(msg)
        if len(values) > 1 or not isinstance(values[0], list):
            msg = f"the query {query} must answer with one list of violations"
            raise PolicyEvaluationError(msg)
        return cast("list[object]", values[0])


def _messages(violations: Sequence[object], scrub: Callable[[str], str]) -> list[str]:
    """Violations as bounded, redacted text, saying how many were left out."""
    texts = [entry if isinstance(entry, str) else json.dumps(entry) for entry in violations[:MAX_MESSAGES]]
    messages = [scrub(text)[:MESSAGE_MAX_LENGTH] for text in texts]
    if len(violations) > MAX_MESSAGES:
        messages.append(f"and {len(violations) - MAX_MESSAGES} more")
    return messages


def _judge(
    policy: BundlePolicy,
    prepared: PreparedPolicySet,
    evaluator: OpaEvaluator,
    problem: str,
    scrub: Callable[[str], str],
) -> PolicyResult:
    """One policy's result, errored when its set or OPA is unusable."""
    status: PolicyStatus = "errored"
    if prepared.directory is None or problem:
        messages = _messages([prepared.problem or problem], scrub)
    else:
        try:
            violations = evaluator.violations(policy.query, prepared.directory)
            status = "failed" if violations else "passed"
            messages = _messages(violations, scrub)
        except PolicyEvaluationError as error:
            messages = _messages([str(error)], scrub)
    return PolicyResult(
        policy_set_id=prepared.policy_set.policy_set_id,
        policy_set_name=prepared.policy_set.name,
        policy_name=policy.name,
        enforcement_level=policy.enforcement_level,
        status=status,
        messages=messages,
    )


def _empty_set_result(policy_set: BundlePolicySet) -> PolicyResult:
    """The failure of a set that declares no policy, which enforces nothing while looking attached."""
    return PolicyResult(
        policy_set_id=policy_set.policy_set_id,
        policy_set_name=policy_set.name,
        policy_name=SET_WITHOUT_POLICIES,
        enforcement_level="soft-mandatory" if policy_set.overridable else "hard-mandatory",
        status="errored",
        messages=["the set declares no policies"],
    )


def outcome_of(results: Sequence[PolicyResult]) -> PolicyOutcome:
    """What the results mean for the run: the strictest level among the policies that did not pass."""
    levels = {result.enforcement_level for result in results if result.status != "passed"}
    if "hard-mandatory" in levels:
        return "hard_failed"
    return "soft_failed" if "soft-mandatory" in levels else "passed"


def evaluate(  # noqa: PLR0913
    prepared: Sequence[PreparedPolicySet],
    plan_json: str,
    bundle: Bundle,
    directory: Path,
    *,
    interrupt: Interrupt,
    user: EngineUser | None,
    scrub: Callable[[str], str],
) -> PolicyReport:
    """Judge the plan against every policy of every set.

    Args:
        prepared: The sets `prepare` returned.
        plan_json: The plan as `show -json` printed it.
        bundle: The run's bundle.
        directory: The runner owned directory the sets were unpacked under.
        interrupt: The run's stop request.
        user: The user OPA runs as, the runner's own when None.
        scrub: Masks sensitive values in a message.

    Returns:
        Every result and the outcome they add up to.
    """
    evaluator = OpaEvaluator(directory, interrupt, user)
    problem = ""
    try:
        evaluator.start(policy_input(plan_json, bundle))
    except (PolicyEvaluationError, ValueError) as error:
        problem = str(error) or "OPA could not be started"
    results: list[PolicyResult] = []
    for entry in prepared:
        if not entry.policy_set.policies:
            results.append(_empty_set_result(entry.policy_set))
        results.extend(_judge(policy, entry, evaluator, problem, scrub) for policy in entry.policy_set.policies)
    return PolicyReport(run_id=bundle.run_id, outcome=outcome_of(results), results=results)


def describe(report: PolicyReport) -> list[str]:
    """The report as log lines, one per policy followed by its messages."""
    lines: list[str] = []
    for result in report.results:
        lines.append(
            f"policy {result.policy_set_name}/{result.policy_name} ({result.enforcement_level}): {result.status}"
        )
        lines.extend(f"  - {message}" for message in result.messages)
    return lines


def blocking_summary(report: PolicyReport) -> str:
    """The mandatory policies that did not pass, for the run's error."""
    names = [
        f"{result.policy_set_name}/{result.policy_name} {result.status}"
        for result in report.results
        if result.status != "passed" and result.enforcement_level != "advisory"
    ]
    return ", ".join(names)
