"""Typed views of the runner's environment and of the bundle the runs domain serves."""

from __future__ import annotations

import contextlib
import json
import os
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

Phase = Literal["plan", "apply"]
Engine = Literal["terraform", "tofu"]

_QUOTED_LITERAL = re.compile(r'"((?:\\[^\r\n]|[^"\\\r\n])*)"')
_HEREDOC_BODY = re.compile(r"<<-?([^\W\d][\w-]*)\r?\n(.*?)^[ \t]*\1[ \t]*$", re.MULTILINE | re.DOTALL)
_NAME_SEPARATORS = re.compile(r"[^a-z0-9]")

CREDENTIAL_NAME_MARKERS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "passphrase",
    "credential",
    "private",
    "apikey",
    "accesskey",
    "signingkey",
    "sshkey",
    "auth",
    "cookie",
    "session",
    "dsn",
    "connectionstring",
    "webhook",
)
"""Fragments of a variable name that mark its value as a credential.

A variable whose name holds one is masked even when it is not flagged sensitive,
so a provider key stored as a plain environment variable stays out of the log."""


def looks_like_credential(name: str) -> bool:
    """Whether a variable's name says its value is a credential, whatever its flag.

    Case and separators are ignored, so `AWS_SECRET_ACCESS_KEY`, `apiKey` and
    `db-password` all match.

    Args:
        name: The variable's key.

    Returns:
        True when the normalised name contains any of `CREDENTIAL_NAME_MARKERS`.
    """
    normalised = _NAME_SEPARATORS.sub("", name.lower())
    return any(marker in normalised for marker in CREDENTIAL_NAME_MARKERS)


def hcl_literal_fragments(expression: str) -> list[str]:
    """The pieces of an HCL expression the engine may print on their own.

    The engine renders a list or map member by member, so the expression as typed
    rarely appears in its output. Each quoted string is registered both as typed
    and decoded, and each heredoc line on its own. This is best effort and never
    refuses a value: what it cannot recognise is still covered by the whole
    expression, which is registered beside it.
    """
    fragments = [expression]
    for match in _QUOTED_LITERAL.finditer(expression):
        raw = match.group(1)
        fragments.append(raw)
        with contextlib.suppress(ValueError):
            fragments.append(json.loads(f'"{raw}"'))
    for match in _HEREDOC_BODY.finditer(expression):
        body = match.group(2)
        fragments.append(body.rstrip("\r\n"))
        fragments.extend(line.strip() for line in body.splitlines())
    return [fragment for fragment in fragments if fragment]


class RunnerEnvError(RuntimeError):
    """A required runner environment variable is missing or empty."""


DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 60.0
"""How often the runner tells the control plane it is alive, well inside the state's heartbeat timeout."""


def _interval(raw: str) -> float:
    """The heartbeat interval a variable names, the default when unset, refused when not positive."""
    if not raw.strip():
        return DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    try:
        value = float(raw)
    except ValueError as error:
        msg = f"HEARTBEAT_INTERVAL_SECONDS must be a number, not {raw}"
        raise RunnerEnvError(msg) from error
    if value <= 0:
        msg = "HEARTBEAT_INTERVAL_SECONDS must be positive"
        raise RunnerEnvError(msg)
    return value


class RunnerEnv(BaseModel):
    """The task definition overrides the runner is started with."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    phase: Phase
    task_token: SecretStr
    api_base_url: str
    log_group: str
    region: str = "us-west-2"
    heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    provider_mirror_bucket: str = ""
    """The S3 bucket `init` restores providers from and keeps them in, none when empty."""

    @classmethod
    def from_environ(cls, environ: dict[str, str] | None = None) -> RunnerEnv:
        """Read the runner protocol variables, raising when one is absent."""
        source = dict(os.environ if environ is None else environ)

        def required(name: str) -> str:
            value = source.get(name, "").strip()
            if not value:
                msg = f"{name} is required but was not set"
                raise RunnerEnvError(msg)
            return value

        raw_phase = required("PHASE")
        phase: Phase
        if raw_phase == "plan":
            phase = "plan"
        elif raw_phase == "apply":
            phase = "apply"
        else:
            msg = f"PHASE must be plan or apply, not {raw_phase}"
            raise RunnerEnvError(msg)
        return cls(
            run_id=required("RUN_ID"),
            phase=phase,
            task_token=SecretStr(required("TASK_TOKEN")),
            api_base_url=required("API_BASE_URL").rstrip("/"),
            log_group=required("RUNNER_LOG_GROUP"),
            region=source.get("AWS_REGION", "").strip() or "us-west-2",
            heartbeat_interval_seconds=_interval(source.get("HEARTBEAT_INTERVAL_SECONDS", "")),
            provider_mirror_bucket=source.get("PROVIDER_MIRROR_BUCKET", "").strip(),
        )


class VendedCredentials(BaseModel):
    """One session's keys, vended by the control plane for this phase alone.

    The runner assumes no role. Its task role reaches nothing but its log stream,
    so whatever the engine runs cannot reach a workspace role through the task's
    credential endpoint; the keys arrive in the bundle instead.
    """

    model_config = ConfigDict(frozen=True)

    access_key_id: str
    secret_access_key: str
    session_token: str
    expiration: str = ""

    def secrets(self) -> list[str]:
        """The parts that must never reach a log line."""
        return [value for value in (self.secret_access_key, self.session_token) if value]


class GcpWorkloadIdentity(BaseModel):
    """A phase's Google identity token and what the Google provider needs to exchange it."""

    model_config = ConfigDict(frozen=True)

    token: str
    expiration: str = ""
    audience: str
    """The workload identity provider as Google STS names it, `//iam.googleapis.com/<provider>`."""
    service_account_email: str = ""
    """The service account to impersonate; empty uses the federated identity directly."""


class AzureWorkloadIdentity(BaseModel):
    """A phase's Azure identity token and the client id it federates with."""

    model_config = ConfigDict(frozen=True)

    token: str
    expiration: str = ""
    client_id: str


class WorkloadIdentity(BaseModel):
    """The identity tokens the workspace's `TFC_GCP_PROVIDER_AUTH` and `TFC_AZURE_PROVIDER_AUTH` ask for."""

    model_config = ConfigDict(frozen=True)

    gcp: GcpWorkloadIdentity | None = None
    azure: AzureWorkloadIdentity | None = None

    def secrets(self) -> list[str]:
        """The tokens, which must never reach a log line."""
        return [entry.token for entry in (self.gcp, self.azure) if entry and entry.token]


class RefreshedCredentials(BaseModel):
    """A fresh pair of sessions for the running phase, from `POST /runs/{id}/credentials`."""

    model_config = ConfigDict(frozen=True)

    aws_credentials: VendedCredentials
    backend_credentials: VendedCredentials
    workload_identity: WorkloadIdentity | None = None
    """Fresh Google and Azure identity tokens, absent unless the workspace asks for them."""

    def secrets(self) -> list[str]:
        """Both sessions' parts and any identity token, none of which may reach a log line."""
        identity = self.workload_identity.secrets() if self.workload_identity else []
        return [*self.aws_credentials.secrets(), *self.backend_credentials.secrets(), *identity]


def token_variable(host: str) -> str:
    """The `TF_TOKEN_<host>` name the engine reads a host's credential from.

    Dots become underscores and hyphens double underscores, the encoding
    Terraform and OpenTofu both use for hosts in variable names.
    """
    return "TF_TOKEN_" + host.replace("-", "__").replace(".", "_")


class RegistryCredentials(BaseModel):
    """The run's short lived, read only module registry credential.

    It reaches the engine only for `init`, the one subcommand that installs
    modules, so the plan and apply never hold it.
    """

    model_config = ConfigDict(frozen=True)

    hosts: list[str] = Field(default_factory=list[str])
    token: str
    expires_at: str = ""

    def environment(self) -> dict[str, str]:
        """One `TF_TOKEN_<host>` per registry host."""
        return {token_variable(host): self.token for host in self.hosts if host}


class ApiCredentials(BaseModel):
    """The run's own short lived key on this control plane, for the WebbPulse provider.

    Only a workspace an admin opted in gets one, and it reaches the engine for every
    subcommand as `WEBBPULSE_TF_TOKEN`, beside the API origin and the access gate's
    header value, after workspace variables so they cannot override it.
    """

    model_config = ConfigDict(frozen=True)

    host: str
    token: str
    expires_at: str = ""
    origin_verify: str | None = None

    def environment(self) -> dict[str, str]:
        """The provider's host, token and, behind the access gate, its header value."""
        values = {"WEBBPULSE_TF_HOST": self.host, "WEBBPULSE_TF_TOKEN": self.token}
        if self.origin_verify:
            values["WEBBPULSE_TF_ORIGIN_VERIFY"] = self.origin_verify
        return values

    def secrets(self) -> list[str]:
        """The values the redactor must hide."""
        return [value for value in (self.token, self.origin_verify) if value]


class BackendConfig(BaseModel):
    """S3 backend settings for the workspace's state, with keys scoped to its prefix."""

    model_config = ConfigDict(frozen=True)

    bucket: str
    key: str
    region: str
    kms_key_id: str
    credentials: VendedCredentials


ArtifactKind = Literal["plan", "plan_json", "log", "live_log", "outputs_json", "workdir", "policy_results"]
"""The objects a phase uploads, named as the artifact upload route names them."""


class Artifacts(BaseModel):
    """Presigned URLs the runner reads from.

    Uploads are not here. An upload's URL signs the exact `Content-Length` the
    runner will send, which the bundle cannot know, so each one is requested
    from `POST /runs/{id}/artifact-uploads` once the bytes exist.
    """

    model_config = ConfigDict(frozen=True)

    plan_get_url: str | None = None
    workdir_get_url: str | None = None
    """The planned working directory, in an apply phase bundle whose plan archived one."""


class ArtifactUpload(BaseModel):
    """Where one artifact goes, and the headers its signature requires.

    Every header is inside the signature, so S3 rejects a PUT that omits or
    changes one. The runner sends them verbatim and adds nothing.
    """

    model_config = ConfigDict(frozen=True)

    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    expires_in: int = 0


class SensitiveVariables(BaseModel):
    """The keys of the workspace variables flagged sensitive, by category.

    `terraform` covers both `terraform_variables` and `hcl_variables`, since an
    HCL variable is a terraform variable whose value is an expression.
    """

    model_config = ConfigDict(frozen=True)

    terraform: frozenset[str] = frozenset()
    env: frozenset[str] = frozenset()


EnforcementLevel = Literal["advisory", "soft-mandatory", "hard-mandatory"]
"""What a failing policy does to the run: nothing, wait for an override, or stop it."""


class BundlePolicy(BaseModel):
    """One policy of an attached set."""

    model_config = ConfigDict(frozen=True)

    name: str
    query: str
    enforcement_level: EnforcementLevel


class BundlePolicySet(BaseModel):
    """One policy set the plan is evaluated against."""

    model_config = ConfigDict(frozen=True)

    policy_set_id: str
    name: str
    overridable: bool = False
    policies: list[BundlePolicy] = Field(default_factory=list[BundlePolicy])
    policies_path: str = ""
    """The directory in the bundle holding the policies, empty for its root."""
    policy_tool_version: str = ""
    """The OPA version the set asks for. The runner evaluates with the one it ships."""
    source_url: str | None = None
    """A presigned GET of the bundle, pinned to one S3 version, or None when it has none."""
    unavailable_reason: str = ""
    """Why there is no `source_url`."""


class Bundle(BaseModel):
    """Everything the runs domain hands the runner for one phase."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    workspace_id: str
    engine: Engine = "terraform"
    engine_version: str | None = None
    config_url: str
    working_directory: str = ""
    """Directory within the unpacked configuration to run the engine from. Empty
    means the tarball root, which is the common case."""
    backend: BackendConfig
    run_role_arn: str = ""
    """The workspace run role the provider keys are a session of, for the transcript."""
    aws_credentials: VendedCredentials
    """The workspace run role's keys for this phase, read only for a plan."""
    plan_only: bool = False
    """The run ends after its plan, so the plan archives no working directory for an apply."""
    is_destroy: bool = False
    """Plan the destruction of every managed resource with `plan -destroy`. Only the
    plan phase reads it: the apply applies the saved plan, which already carries the
    destroy mode. A bundle from a control plane that predates destroy runs has none."""
    target_addrs: list[str] = Field(default_factory=list[str])
    """Resource addresses the plan is limited to, each passed as `-target`. Only the plan
    phase reads them, since the saved plan already carries the targeting."""
    replace_addrs: list[str] = Field(default_factory=list[str])
    """Resource addresses the plan must replace, each passed as `-replace`."""
    refresh: bool = True
    """False plans with `-refresh=false`, skipping the read of remote objects."""
    refresh_only: bool = False
    """Plan with `-refresh-only`, proposing only to update state to match remote objects."""
    run_variables: dict[str, str] = Field(default_factory=dict)
    """Variables set for this run alone, as `terraform plan -var` sends them through a cloud
    block: each value is an HCL expression. They go to a native tfvars file passed with
    `-var-file`, which the engine reads after every `.auto.tfvars` file, so they win over
    workspace variables and the configuration's own files as HCP's run variables do."""
    environment_variables: dict[str, str] = Field(default_factory=dict)
    terraform_variables: dict[str, object] = Field(default_factory=dict)
    """Literal values. They go to a JSON tfvars file, where a string is a string
    whatever it contains, so quotes and braces in a value cannot be reinterpreted."""
    hcl_variables: dict[str, str] = Field(default_factory=dict)
    """Values that are HCL expressions rather than literals, which is the only way
    a list or map typed input variable can be given one. They go to a native HCL
    tfvars file, where the engine parses each one. A bundle from a control plane
    that predates the flag carries none."""
    sensitive_variables: SensitiveVariables | None = None
    """Which workspace variables are flagged sensitive. Only their values, and those
    of variables named like credentials, are masked in the log. A bundle from a
    control plane that predates the field carries none, and then every variable
    value is masked as before, so the runner and the API can deploy in either order."""
    artifacts: Artifacts = Field(default_factory=Artifacts)
    registry: RegistryCredentials | None = None
    """The private registry credential for `init`. A bundle from a control plane with
    no registry host, or one that predates it, carries none."""

    workload_identity: WorkloadIdentity | None = None
    """Google and Azure identity tokens for this phase, absent unless the workspace asks for them."""
    api: ApiCredentials | None = None
    """The run's control plane API token, absent unless the workspace grants its runs scopes."""
    policy_sets: list[BundlePolicySet] = Field(default_factory=list[BundlePolicySet])
    """The policy sets the plan is evaluated against. Empty when none is attached, for an
    apply, and from a control plane that predates them, and then nothing is evaluated."""

    def init_environment(self) -> dict[str, str]:
        """The variables `init` alone adds to the engine's environment."""
        return self.registry.environment() if self.registry else {}

    def _masks(self, name: str, keys: frozenset[str] | None) -> bool:
        """Whether a variable's value is masked: flagged sensitive, named like a credential, or of unknown sensitivity.

        Args:
            name: The variable's key.
            keys: The sensitive keys of its category, or None when the bundle does not say.

        Returns:
            True when the value must be registered with the redactor.
        """
        return keys is None or name in keys or looks_like_credential(name)

    def sensitive_values(self) -> list[str]:  # noqa: C901
        """Every value that must never reach a log line.

        Workspace variables contribute only when `_masks` says so. Run variables carry
        no sensitivity flag, so their values are always masked. Credentials and tokens
        the bundle carries are always masked.

        Returns:
            The values, in no particular order, for `Redactor.extend`.
        """
        flags = self.sensitive_variables
        terraform_keys = flags.terraform if flags else None
        env_keys = flags.env if flags else None
        values: list[str] = []
        for name, value in self.environment_variables.items():
            if value and self._masks(name, env_keys):
                values.append(value)
        for name, variable in self.terraform_variables.items():
            if isinstance(variable, str) and variable and self._masks(name, terraform_keys):
                values.append(variable)
        for name, expression in self.hcl_variables.items():
            if self._masks(name, terraform_keys):
                values.extend(hcl_literal_fragments(expression))
        for expression in self.run_variables.values():
            values.extend(hcl_literal_fragments(expression))
        values.extend(self.aws_credentials.secrets())
        values.extend(self.backend.credentials.secrets())
        if self.registry and self.registry.token:
            values.append(self.registry.token)
        if self.workload_identity:
            values.extend(self.workload_identity.secrets())
        if self.api:
            values.extend(self.api.secrets())
        return values


class Changes(BaseModel):
    """Resource counts, from the plan JSON for a plan and the engine summary for an apply."""

    model_config = ConfigDict(frozen=True)

    add: int = 0
    change: int = 0
    destroy: int = 0


MAX_DIAGNOSTICS = 20
"""The most diagnostics one phase reports, the API's bound as well."""

DIAGNOSTIC_SUMMARY_MAX_LENGTH = 300
"""The longest summary a diagnostic carries."""

DIAGNOSTIC_DETAIL_MAX_LENGTH = 2000
"""The longest detail a diagnostic carries."""

DIAGNOSTIC_LOCATION_MAX_LENGTH = 300
"""The longest address or file name a diagnostic carries."""


class Diagnostic(BaseModel):
    """One error diagnostic the engine printed in a failed phase.

    The bounds are the API's, so a result the runner builds is never refused for them.
    """

    model_config = ConfigDict(frozen=True)

    summary: str = Field(min_length=1, max_length=DIAGNOSTIC_SUMMARY_MAX_LENGTH)
    detail: str = Field(default="", max_length=DIAGNOSTIC_DETAIL_MAX_LENGTH)
    """The prose under the summary, without the configuration snippet it quotes."""
    address: str | None = Field(default=None, max_length=DIAGNOSTIC_LOCATION_MAX_LENGTH)
    """The resource or module address of its `with` line."""
    filename: str | None = Field(default=None, max_length=DIAGNOSTIC_LOCATION_MAX_LENGTH)
    """The configuration file of its `on` line."""
    line: int | None = Field(default=None, ge=1)
    """The line in `filename` of its `on` line."""
    log_line: int = Field(ge=1)
    """The 1-based line of its `Error:` summary in the phase's log."""


class PhaseResult(BaseModel):
    """What the runner reports to the API, which resolves the phase's task token."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    phase: Phase
    exit_code: int
    changes: Changes = Field(default_factory=Changes)
    has_changes: bool = False
    error: str | None = None
    """The failure text, `None` when the phase succeeded. The API treats an
    absent and an empty error the same, so `None` is dropped rather than sent."""
    error_name: str | None = None
    """The short error name of a phase that failed before it had a result. The
    API fails the phase's task with it, so the run's error names it."""
    diagnostics: list[Diagnostic] = Field(default_factory=list[Diagnostic], max_length=MAX_DIAGNOSTICS)
    """The engine's error diagnostics when `init`, the plan or the apply failed,
    empty otherwise. An empty list is left out of the payload."""
