"""Request and response models for runs, logs and the runner bundle."""

from __future__ import annotations

from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.common.runs.workspace_runs import RunStatus

MAX_HEADER_NAME_LENGTH: Final = 64
"""The longest header name a signed STS request may carry."""

MAX_HEADER_VALUE_LENGTH: Final = 4096
"""The longest header value a signed STS request may carry."""

Phase = Literal["plan", "apply"]
"""Which half of a run a task, a log stream or a phase result belongs to."""

ActorKind = Literal["user", "agent", "vcs", "system"]
"""How a run was triggered: `user` is a person's JWT, `agent` a `wpk_` API key
acting for the person who minted it, `vcs` a GitHub App delivery, named by the
sender of the push or pull request, and `system` the control plane itself, such as the verification
run a Quick setup stack starts when it reports back."""

RunSource = Literal["api", "vcs_push", "vcs_pr", "aws_connect", "run_trigger"]
"""Where a run came from: the API, a push to a tracked branch, a pull request, a
Quick setup stack reporting back, or another workspace's apply through a run trigger."""


class RunTriggeredBy(BaseModel):
    """One upstream apply that queued, or folded into, a triggered run."""

    workspace_id: str
    """The upstream workspace."""
    run_id: str
    """The upstream run whose apply changed a watched output."""
    trigger_id: str
    """The trigger that fired."""
    outputs: list[str] = Field(default_factory=list[str])
    """The watched outputs whose values the apply changed."""


class RunPullRequest(BaseModel):
    """The pull request a push run's commit was merged from."""

    number: int
    url: str


class RunVcs(BaseModel):
    """The commit a VCS run was started from.

    Everything comes from the signed GitHub App delivery. For a pull request the
    commit is GitHub's merge commit, and `head_sha` and `base_sha` are recorded
    alongside it.
    """

    repo: str
    repository_id: str
    sha: str
    """The commit the delivery names. For a pull request, GitHub's merge commit."""
    ref: str
    branch: str | None = None
    """The pushed branch. `None` on a pull request."""
    pr_number: int | None = None
    head_sha: str | None = None
    base_sha: str | None = None
    commit_message: str | None = None
    """The reported commit's message, read through the GitHub App when the run is
    first reported. `None` until then, and when no App is configured."""
    pull_request: RunPullRequest | None = None
    """For a push run, the pull request its commit came from, found through the
    GitHub App when the run is first reported. `None` for a direct push."""


class RunSupersededBy(BaseModel):
    """The newer run on the same pull request and workspace that replaced a plan only run."""

    run_id: str
    sha: str
    """The head commit of the newer run."""


class RunActor(BaseModel):
    """Who triggered a run, snapshotted from the creating request's claims."""

    kind: ActorKind
    id: str
    """The principal's `sub`: the user for `user`, the minting user for `agent`."""
    display_name: str | None = None
    """What to render, absent when the credential carried no name."""


DecisionAction = Literal["confirmed", "discarded"]
"""What a person decided about a plan awaiting confirmation."""


class RunDecisionRequest(BaseModel):
    """The optional body of a confirm or a discard: a comment kept on the run."""

    comment: str = Field(default="", max_length=2000)


class RunDecision(BaseModel):
    """Who confirmed or discarded a run's plan, when, and the comment they left.

    An auto-applied run's confirmation names the `system` actor `auto-apply`.
    """

    action: DecisionAction
    at: str
    actor: RunActor | None = None
    comment: str | None = None


class RunCreate(BaseModel):
    """A new run against one workspace and one config version."""

    workspace_id: str = Field(min_length=4, max_length=64)
    config_version_id: str = Field(min_length=4, max_length=64)
    plan_only: bool = False
    is_destroy: bool = False
    """Plan the destruction of every resource the workspace manages, as
    `terraform plan -destroy` does. Applying it removes them from the state."""
    message: str = Field(default="", max_length=1024)
    run_role_check: bool = False
    """Verify the workspace's staged `pending_run_role_arn`: the run is plan only and
    assumes the staged role instead of the current one, and the run role check
    switches the workspace over once it connects."""

    @model_validator(mode="after")
    def _a_role_check_only_plans(self) -> RunCreate:
        """Refuse a destroy plan as a role check, which is plan only by definition."""
        if self.run_role_check and self.is_destroy:
            msg = "a run role check cannot be a destroy run"
            raise ValueError(msg)
        return self


MAX_DIAGNOSTICS: Final = 20
"""The most error diagnostics one phase result carries."""

DIAGNOSTIC_SUMMARY_MAX_LENGTH: Final = 300
"""The longest summary a diagnostic carries."""

DIAGNOSTIC_DETAIL_MAX_LENGTH: Final = 2000
"""The longest detail a diagnostic carries."""

DIAGNOSTIC_LOCATION_MAX_LENGTH: Final = 300
"""The longest address or file name a diagnostic carries."""


class PhaseDiagnostic(BaseModel):
    """One error diagnostic the engine printed in a failed phase, as the runner reports it.

    The runner parses it from the phase's redacted log and leaves out the
    configuration snippet the engine quotes, so the detail is the engine's prose.
    """

    summary: str = Field(min_length=1, max_length=DIAGNOSTIC_SUMMARY_MAX_LENGTH)
    detail: str = Field(default="", max_length=DIAGNOSTIC_DETAIL_MAX_LENGTH)
    address: str | None = Field(default=None, max_length=DIAGNOSTIC_LOCATION_MAX_LENGTH)
    """The resource or module address the diagnostic is about."""
    filename: str | None = Field(default=None, max_length=DIAGNOSTIC_LOCATION_MAX_LENGTH)
    """The configuration file it points at."""
    line: int | None = Field(default=None, ge=1)
    """The line in `filename` it points at."""
    log_line: int = Field(ge=1)
    """The 1-based line of its `Error:` summary in the phase's log."""


class RunDiagnostic(PhaseDiagnostic):
    """A stored diagnostic, naming the phase whose log it came from."""

    phase: Phase


class RunChanges(BaseModel):
    """What a plan found: resources to add, change and destroy."""

    add: int = 0
    change: int = 0
    destroy: int = 0


WaitingKind = Literal["run", "speculative_slots", "dispatch", "start"]
"""What a pending run is waiting on: `run` another run ahead of it in its workspace's
queue, `speculative_slots` a free plan slot on a workspace that caps its speculative
plans, `dispatch` a start the control plane has not made, which holds the run pending
until something starts it, and `start` an execution that has been started and has not
picked the run up yet."""


class RunWaitingOn(BaseModel):
    """Why a pending run has not started, worked out when the run is read."""

    kind: WaitingKind
    run_id: str | None = None
    """For `run`, the run this one is queued behind."""
    run_status: RunStatus | None = None
    """For `run`, that run's status when this one was read, `None` when the row is gone."""
    reason: str
    """One sentence saying what the run is waiting on, for a person or an agent to print."""


class Run(BaseModel):
    """A stored run as the API renders it.

    The task tokens and the run token hash are stored on the row and never in
    this model: a caller who could read a confirm task token could confirm a run
    it was not allowed to confirm.
    """

    run_id: str
    workspace_id: str
    config_version_id: str
    status: RunStatus
    plan_only: bool
    is_destroy: bool = False
    """Whether the plan destroys every managed resource. `False` on a run created
    before destroy runs shipped, which is what those runs were."""
    message: str = ""
    run_role_check: bool = False
    """Whether this run verifies a staged role rather than running as the current one."""
    auto_apply: bool = False
    """Whether a plan with changes is confirmed by the control plane rather than a person,
    taken from the workspace's `auto_apply` at create. Never set on a plan only, pull
    request or role check run."""
    run_role_arn: str | None = None
    """The role this run was created with, and for a role check the role it assumes."""
    plan_role_arn: str | None = None
    """The separate read only role its plan assumes, when the workspace has one."""
    created_at: str
    updated_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    queued_behind: str | None = None
    """The run this one waits on, when it was queued rather than started."""
    waiting_on: RunWaitingOn | None = None
    """What this run is waiting on while it is `pending`, filled in on a read of one run.
    `None` once the run has started, and on every run in a list."""
    changes: RunChanges | None = None
    """What the plan found. An apply never overwrites it."""
    apply_changes: RunChanges | None = None
    """What the apply reported doing, from the engine's closing summary. `None`
    until an apply succeeds, and on runs applied before this was recorded."""
    apply_matches_plan: bool | None = None
    """Whether the applied counts equal the planned ones. `False` flags an apply
    that did something other than the plan it confirmed; `None` until an apply
    succeeds, and on runs applied before this was recorded."""
    plan_sha256: str | None = None
    """The SHA-256 of the saved plan file its plan phase sealed, which the apply
    must download byte for byte or refuse to run. `None` before a plan with
    changes, and on runs planned before the digest was recorded."""
    error: str | None = None
    execution_arn: str | None = None
    actor: RunActor | None = None
    """Who triggered this run. `None` on a run created before attribution shipped,
    since that was never recorded and cannot be recovered."""
    source: RunSource = "api"
    """What started the run. A run created before VCS ingest reads as `api`."""
    vcs: RunVcs | None = None
    """The commit a VCS run came from. `None` on an API run."""
    decision: RunDecision | None = None
    """The confirmation or discard of the plan, `None` until someone decides."""
    triggered_by: dict[str, RunTriggeredBy] | None = None
    """For a `run_trigger` run, every upstream apply that queued it or folded into it
    while it waited, keyed by upstream run id. `None` on every other run."""
    superseded_by: RunSupersededBy | None = None
    """For a pull request plan, the newer run a later commit of the same pull request
    started on this workspace. `None` while this run is the newest."""
    diagnostics: list[RunDiagnostic] = Field(default_factory=list[RunDiagnostic])
    """The engine's error diagnostics from a failed plan or apply, in the order printed.
    Empty for a run that did not fail in the engine, or whose runner predates them."""

    model_config = ConfigDict(from_attributes=True)


class RunList(BaseModel):
    """A list of runs, newest first.

    One workspace's runs in full when the request named a workspace, otherwise a
    page of every workspace's runs continued through `next_cursor`.
    """

    items: list[Run]
    next_cursor: str | None = None
    """Pass back as `cursor` to read the next page. `None` on the last page and
    always on a single workspace's list."""


class RunCreated(Run):
    """A newly created run.

    It carries no run token: only the runner task holds one, obtained by
    trading its signed task identity, so no caller ever sees the plaintext.
    """


class LogEvent(BaseModel):
    """One line from the runner's log stream."""

    timestamp: int
    message: str


class LogPage(BaseModel):
    """A page of one run phase's logs, and the token that continues it."""

    run_id: str
    phase: Phase
    events: list[LogEvent]
    next_after: str | None = None
    """Pass back as `after` to read what arrives next. `None` when the stream
    does not exist yet, which is not the same as an empty page."""


PlanAction = Literal["create", "update", "delete", "replace", "read", "forget", "no-op"]
"""One resource or output's change, flattened from Terraform's action list.

Terraform reports a replacement as the two element list `["delete", "create"]`
or `["create", "delete"]`, depending on whether the provider replaces before or
after destroying. Both collapse to `replace` here, because the ordering is a
provider detail the viewer has no use for. `forget` is a `removed` block that
drops the resource from state without destroying it.
"""

PlanMode = Literal["managed", "data"]
"""Whether a change is to a managed resource or to a data source read."""


class PlanResourceChange(BaseModel):
    """One resource's entry in a plan, as the viewer renders it.

    `before` and `after` are the planned state on either side, with every value
    the plan marked sensitive already replaced by a redaction string, so no
    sealed variable or sensitive attribute reaches the browser. They carry
    whatever shape the plan put there rather than an object, because the plan
    format allows a scalar or a list and a run view that 500s on an unusual
    plan is a worse failure than a loose type.
    """

    address: str
    module_address: str = ""
    mode: PlanMode
    type: str
    name: str
    provider_name: str = ""
    action: PlanAction
    action_reason: str = ""
    before: Any = None
    after: Any = None
    after_unknown: dict[str, Any] | None = None
    replace_paths: list[list[str | int]] = Field(default_factory=list)
    """The attribute paths that forced a replacement, each a list of steps."""
    before_sensitive: dict[str, Any] | bool | None = None
    after_sensitive: dict[str, Any] | bool | None = None
    """Terraform's own sensitivity map, kept so the viewer can mark a field even
    where the value itself was redacted away."""
    importing: bool = False
    """Whether an `import` block brings this resource under management in this plan."""
    previous_address: str = ""
    """The address a `moved` block moves this resource from, empty when it stays put."""


class PlanOutputChange(BaseModel):
    """One root output's change in a plan.

    A sensitive output carries the redaction string rather than its value, the
    same way a sensitive resource attribute does.
    """

    name: str
    action: PlanAction
    before: Any = None
    after: Any = None
    after_unknown: bool = False
    sensitive: bool = False


class AppliedOutput(BaseModel):
    """One root output's value after a successful apply.

    A sensitive output carries the redaction string rather than its value.
    """

    name: str
    value: Any = None
    sensitive: bool = False


class RunPlan(BaseModel):
    """A run's plan as structured data, derived from `terraform show -json`.

    The raw plan document is never returned: it can reach hundreds of megabytes
    and it carries sensitive values verbatim. This is the summarised, redacted
    projection the run view renders.
    """

    run_id: str
    terraform_version: str = ""
    changes: RunChanges
    resource_changes: list[PlanResourceChange] = Field(default_factory=list)
    output_changes: list[PlanOutputChange] = Field(default_factory=list)
    has_changes: bool = False
    unchanged_omitted: int = 0
    """How many unchanged resources a large plan left out of `resource_changes`."""
    drifted_addresses: list[str] = Field(default_factory=list)
    """The resources the plan's refresh found changed outside Terraform, empty for a
    plan run with `-refresh=false`."""
    applied_outputs: list[AppliedOutput] | None = None
    """The outputs as the apply left them, `None` until the run is applied and
    on an apply that uploaded none."""


class BackendConfig(BaseModel):
    """The S3 backend the runner initialises against.

    `kms_key_id` carries the key ARN. The name is the backend block's own
    argument name, so the runner writes it into the override verbatim.
    """

    bucket: str
    key: str
    region: str
    kms_key_id: str = ""
    credentials: VendedCredentials
    """The state role's keys, narrowed to this workspace's state prefix. The only
    credentials the backend sees."""


class VendedCredentials(BaseModel):
    """At most an hour of AWS keys the control plane assumed for a phase."""

    access_key_id: str
    secret_access_key: str
    session_token: str
    expiration: str = ""


class Artifacts(BaseModel):
    """Presigned URLs the runner reads from, for one run.

    Only the read direction is minted here. An upload's URL signs the exact
    `Content-Length` the client will send, which is not known when the bundle is
    built, so the runner asks for one per artifact through
    `POST /runs/{id}/artifact-uploads` once it knows the byte count.
    """

    plan_get_url: str
    plan_sha256: str | None = None
    """The digest the apply checks its downloaded plan against, in an apply phase
    bundle only. `None` there means the run cannot prove its plan, and the runner
    refuses to apply it."""
    workdir_get_url: str | None = None
    """The working directory the plan archived, in an apply phase bundle only."""


class RegistryCredentials(BaseModel):
    """The run's module registry key, which the runner sets as `TF_TOKEN_<host>` for init only."""

    hosts: list[str]
    """The hosts module sources name, each getting the same token."""
    token: str
    """A `wpk_` key scoped `runner:registry`, for this run, for one hour."""
    expires_at: str


class ApiCredentials(BaseModel):
    """The run's control plane API key, which the runner sets as `WEBBPULSE_TF_TOKEN` for the provider."""

    host: str
    """The API origin, for `WEBBPULSE_TF_HOST`."""
    token: str
    """A `wpk_` key whose scopes are the workspace's live grant, for this run's current phase."""
    expires_at: str
    scopes: list[str]
    """The grant it was minted under, which later narrowing can only reduce."""
    origin_verify: str | None = None
    """The access gate's header value, for `WEBBPULSE_TF_ORIGIN_VERIFY`, where there is a gate."""


class GcpWorkloadIdentity(BaseModel):
    """A phase's Google identity token and what the runner needs to hand it to the provider."""

    token: str
    """An RS256 JWT from the control plane's OIDC issuer, valid for an hour."""
    expiration: str
    audience: str
    """The workload identity provider as Google STS names it, `//iam.googleapis.com/<provider>`."""
    service_account_email: str = ""
    """The service account to impersonate; empty uses the federated identity directly."""


class AzureWorkloadIdentity(BaseModel):
    """A phase's Azure identity token and the client id it federates with."""

    token: str
    """An RS256 JWT from the control plane's OIDC issuer, valid for an hour."""
    expiration: str
    client_id: str


class WorkloadIdentity(BaseModel):
    """The identity tokens a workspace's `TFC_GCP_PROVIDER_AUTH` and `TFC_AZURE_PROVIDER_AUTH` ask for."""

    gcp: GcpWorkloadIdentity | None = None
    azure: AzureWorkloadIdentity | None = None


ArtifactKind = Literal["plan", "plan_json", "log", "outputs_json", "workdir"]
"""The objects a phase uploads: the binary plan, its JSON rendering, the
redacted transcript and, after an apply, the outputs with sensitive values
dropped."""


class ArtifactUploadCreate(BaseModel):
    """A request for somewhere to upload one of a run's artifacts."""

    artifact: ArtifactKind
    size_bytes: int = Field(gt=0)
    """The exact byte count the presigned PUT signs, which the client has to
    declare as `Content-Length` and S3 enforces at the header."""


class ArtifactUpload(BaseModel):
    """The presigned PUT one artifact goes to.

    `headers` is not advisory: every one is inside the signature, so a request
    that omits or changes one is rejected by S3.
    """

    url: str
    headers: dict[str, str]
    expires_in: int


class SensitiveVariables(BaseModel):
    """The keys of the workspace variables whose values the runner masks in its logs.

    `terraform` covers both `terraform_variables` and `hcl_variables`. A key in
    neither list is shown unless its name looks like a credential.
    """

    terraform: list[str]
    env: list[str]


class RunBundle(BaseModel):
    """Everything the runner needs for one phase of one run.

    The shape is the runner's `Bundle`: the nested `backend`, `aws_credentials` and
    `artifacts` objects are what `runner/app/models.py` validates, as is
    `is_destroy`, which selects `plan -destroy`. The other extra top level fields
    are what the runner ignores for now but the API states about the phase it is
    serving. Uploads are not here: the runner asks
    for each one's presigned PUT by size once it has the bytes.

    The only response in the API that carries decrypted variable values, which is
    why it is gated on a run token bound to this run rather than on scopes.
    """

    run_id: str
    workspace_id: str
    phase: Phase
    plan_only: bool
    is_destroy: bool = False
    """Whether the plan phase runs `plan -destroy`. The apply phase applies the
    saved plan either way."""
    engine: Literal["terraform", "tofu"]
    engine_version: str
    working_directory: str
    config_url: str
    backend: BackendConfig
    run_role_arn: str
    aws_credentials: VendedCredentials
    """The workspace run role's keys for this phase, read only for a plan. The
    runner hands them to the providers and never assumes a role itself."""
    terraform_variables: dict[str, str]
    hcl_variables: dict[str, str] = {}
    """Terraform variables whose values are HCL expressions, which the runner
    writes to a native tfvars file for the engine to parse."""
    environment_variables: dict[str, str]
    sensitive_variables: SensitiveVariables
    """Which workspace variables are sensitive, read from the same rows as their
    values. A runner given a bundle without it masks every variable value."""
    artifacts: Artifacts
    registry: RegistryCredentials | None = None
    """The private registry credential for `terraform init`, absent where no registry
    host is configured."""
    workload_identity: WorkloadIdentity | None = None
    """Google and Azure identity tokens for this phase, absent unless the workspace asks for them."""
    api: ApiCredentials | None = None
    """The run's control plane API token, absent unless an admin granted the workspace's runs scopes."""
    target_addrs: list[str] = []
    """`-target` addresses the plan is limited to."""
    replace_addrs: list[str] = []
    """`-replace` addresses the plan replaces."""
    refresh: bool = True
    """False for `-refresh=false`."""
    refresh_only: bool = False
    """True for `-refresh-only`."""
    run_variables: dict[str, str] = {}
    """`-var` values set on this run, HCL expressions the runner writes to a tfvars file."""


class PhaseResult(BaseModel):
    """What the runner reports when a phase ends.

    Extra top level fields the runner sends, such as `run_id`, are ignored: the id
    comes from the path.
    """

    phase: Phase
    exit_code: int
    changes: RunChanges = RunChanges()
    has_changes: bool | None = None
    """Whether the plan changes anything, outputs included. A plan changing only
    root module outputs counts no resources and still has changes. Absent from an
    older runner, in which case the resource counts decide."""
    plan_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    """The SHA-256 of the plan file a plan phase uploaded, which the run keeps so
    its apply applies that file or nothing. Absent from an apply and from an older
    runner, whose apply the new runner then refuses."""
    error: str | None = Field(default="", max_length=32768)
    """The failure text, empty when the phase succeeded. Absent, null and empty
    all mean the same thing and all normalise to the empty string, so the
    service always reads a str."""

    diagnostics: list[PhaseDiagnostic] = Field(default_factory=list[PhaseDiagnostic], max_length=MAX_DIAGNOSTICS)
    """The engine's error diagnostics when `init`, the plan or the apply failed. Absent
    from a runner that predates them, and from one that parsed none."""

    error_name: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9]{0,63}$")
    """The runner's short error name when the phase failed before it had a result,
    such as `AssumeRoleFailed`. Set, it fails the phase's task with that name and
    `error` as the cause, and records nothing on the run itself."""

    @field_validator("error", mode="before")
    @classmethod
    def _error_is_never_null(cls, value: object) -> object:
        """Turn a null error into the empty string the service expects."""
        return "" if value is None else value


class PhaseResultAccepted(BaseModel):
    """The run as it stands after a phase result was recorded."""

    run_id: str
    status: RunStatus


class RunnerHeartbeat(BaseModel):
    """A runner's liveness report for the phase it is running."""

    model_config = ConfigDict(extra="forbid")

    phase: Phase


class RunnerCredentialsRequest(BaseModel):
    """A runner's request for a fresh pair of keys for the phase it is running."""

    model_config = ConfigDict(extra="forbid")

    phase: Phase


class RunnerCredentials(BaseModel):
    """A fresh pair of keys for the phase, vended exactly as the bundle's were.

    `aws_credentials` replaces the bundle's run role keys and `backend_credentials`
    its `backend.credentials`, so the runner rotates both before either expires.
    """

    aws_credentials: VendedCredentials
    backend_credentials: VendedCredentials
    workload_identity: WorkloadIdentity | None = None
    """Fresh Google and Azure identity tokens, absent unless the workspace asks for them."""


class RunnerTokenRequest(BaseModel):
    """A runner task's signed STS `GetCallerIdentity` headers, traded for its run token."""

    model_config = ConfigDict(extra="forbid")

    headers: dict[str, str] = Field(max_length=16)

    @field_validator("headers")
    @classmethod
    def _headers_are_bounded(cls, value: dict[str, str]) -> dict[str, str]:
        """Refuse oversized names or values before anything is sent to STS."""
        if any(
            len(name) > MAX_HEADER_NAME_LENGTH or len(item) > MAX_HEADER_VALUE_LENGTH for name, item in value.items()
        ):
            msg = "a header name or value is too long"
            raise ValueError(msg)
        return value


class RunnerToken(BaseModel):
    """The run token a runner task holds for its phase."""

    run_token: str
