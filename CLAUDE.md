# CLAUDE.md

The self-hosted Terraform control plane, API-compatible with HCP Terraform
(go-tfe, registry, `terraform login`). S3 state uses native locking
(`use_lockfile = true`); one Step Functions execution per run, one Fargate
runner task per plan and per apply. `terraform/` is applied by the plane itself.

| Branch | AWS account (us-west-2) | SPA / API |
|---|---|---|
| `staging` | 870550636948 | `staging.terraform.webbpulse.com` / `api.staging.terraform.webbpulse.com` |
| `main` | 897427573432 | `terraform.webbpulse.com` / `api.terraform.webbpulse.com` |

Design, runbooks and gotchas beyond this file live in the Standupless document
"Terraform plane agent notes" (`01M4MERJW1XV5D79VDF213GY5V`); read it with
`get_document`. Work is tracked on Standupless team TF, project "Terraform plane".

## Standards

Python is checked at pyright `standard`, the intended level; don't raise it,
write precisely typed code per the global typing standard. TypeScript targets
`strict` plus `noUncheckedIndexedAccess`. Docstrings: Python Google style, TypeScript TSDoc,
Terraform a `description` and explicit `type` on every variable and output.

| Slice | Lint / format | Typecheck | Targeted tests |
|---|---|---|---|
| `backend/` | `uv run ruff format . && uv run ruff check .`, `uv run bandit -r app -ll` | `uv run pyright` (`typeCheckingMode: standard`) | `uv run pytest tests/domains/<domain>` or one file |
| `runner/` | `uv run ruff check app tests && uv run ruff format app tests` | `uv run pyright` (strict, tests included) | `uv run pytest tests/<file>` |
| `frontend/` | `npm run lint && npm run format:check` | `npm run build` (`tsc -b` then Vite; there is no `type-check` script) | `npm run test:run -- <path>` |
| `terraform/` | `terraform fmt -recursive` | `terraform init -backend=false && terraform validate` | none |

Ruff selects only `E`, `F`, `I` in both Python projects. Frontend strictness
comes from `@webbpulse/tsconfig/vite-app.json` (strict, `noUncheckedIndexedAccess`,
`exactOptionalPropertyTypes`); lint from `@webbpulse/eslint-config/react`.
Backend tests run on moto in memory and CI shards them by `tests/domains/<name>`.

## Toolchain setup

CodeArtifact access comes from the Artifacts profile, not staging. Never fetch
a CodeArtifact token on the command line, never `export` one, and never hold one
in a shell variable: it can leak into a transcript.

uv authenticates to CodeArtifact through the `keyrings.codeartifact` keyring backend, so no token ever appears on a command line. Once per machine: `uv tool install keyring --with keyrings.codeartifact`, and in `~/.config/python_keyring/keyringrc.cfg` set `default-keyring=keyrings.codeartifact.CodeArtifactBackend` under `[backend]` and `profile_name=WebbPulse-Artifacts/AgentToolkit` under `[codeartifact]`. The index URL in `pyproject.toml` already carries the `aws` username, so every uv command only needs `UV_KEYRING_PROVIDER=subprocess`. For example `UV_KEYRING_PROVIDER=subprocess uv --directory backend sync`.

npm logs in once per twelve hours; the login writes only the `@webbpulse` scope
to `~/.npmrc` and prints nothing:

```bash
aws codeartifact login --tool npm --domain webbpulse --domain-owner 432410731887 \
  --repository npm --namespace webbpulse --region us-west-2 \
  --profile WebbPulse-Artifacts/AgentToolkit >/dev/null 2>&1
```

`frontend/.npmrc` deliberately carries no token. The runner has no `webbpulse`
dependency and needs no token.

Local app: `docker compose up -d dynamodb-local`,
`uv run python scripts/create_local_tables.py`,
`uv run uvicorn app.common.composition.app:app --reload --port 8000`; frontend
`npm run dev:local` (:5173, proxies `/api`) or `npm run dev:remote-api`
(staging API). There is no `npm run dev`.

One `backend/Dockerfile` builds one image per domain via the `DOMAIN` build arg
(`workspaces`, `runs`, `github`, `registry`). Its base image is in the Artifacts
account ECR (`432410731887.dkr.ecr.us-west-2.amazonaws.com`), and it reads the
CodeArtifact token as the BuildKit secret `codeartifact_token`.
`backend/scripts/compose_domains.sh` fetches that token itself (keyring backend
first, then the AgentToolkit profile) and runs
`docker compose --profile domains up --build`; never call compose with a token
you fetched yourself. The runner image is
`linux/arm64`; pinned Terraform and OpenTofu versions and SHA256 sums are in
`runner/versions.env`.

Terraform is never applied locally. The plane applies itself
(`WebbPulse-Terraform-staging` on `staging`, `WebbPulse-Terraform` on `main`).
If the plane cannot apply its own fix, `ops/break-glass/break_glass.py` plans
and applies against the same S3 state; see `terraform/README.md`.

## Architecture invariants

**Composition.** Root A (`app/common/composition/app.py`) builds every domain in
one process for local and tests; Root B (`app/domains/<name>/entrypoint.py`) is
one app per deployed function. Both go through `build_domain_app` in
`app/common/composition/wiring.py`, whose `DOMAINS` registry is the only place a
domain is declared. Composition is `include_router`, never `mount`, all under
`/api/v1`. Loaders are lazy so each image carries only its own code.
`tests/entrypoints/test_entrypoints.py` enforces that Root A is exactly the
union of the Root B apps. Adding a domain: package under `app/domains/`, a
`DOMAINS` row, a `domain_entrypoint`, and the Terraform entry.

**Routes and auth.** Every product route in `terraform/apigateway.tf` carries
`require_identity_jwt`, except the runner routes, `POST /github/webhooks`,
`/v1/modules`, `/v1/providers`, `/api/v2` (`wpk_` key only), `POST
/v1/oauth/token` and the anonymous identity documents. A JWT and a `wpk_` key
render as the same claims object. A key's scopes are intersected per request
with its owner's current scopes (`key_owner_scopes`), so every domain function
reads the `users` table. Raw state downloads need `state:download`, never given
to ordinary read sessions; URLs live 60 seconds, pin one S3 version, and are
`no-store`. State history clients must follow `next_page_token` even on an empty
page (delete markers).

**Runner tokens.** A run token is a `wpk_` key scoped `runner`, bound to one
run, four hours, the only reader of the bundle (which carries decrypted
sensitive variables). The runner obtains it from `POST /runs/{id}/runner-token`
by sending a signed STS `GetCallerIdentity` with `x-webbpulse-run-id`; the route
replays it to STS and checks `ecs:DescribeTasks` for a running task with this
`RUN_ID` and matching `PHASE`. So the token never travels in Step Functions
input. Every refusal is the same 401 (`runs.runner_token.refused`), and
`RunnerRoute` turns schema 422s into that 401. Every run key revoke goes through
`revoke_run_key`, which stamps the `purge_at` TTL; agent keys never get it.

**Run roles and credentials.** A run role trusts only the vending role
`<prefix>-run-credentials` with the workspace id as external id; runner task
roles hold no `sts:AssumeRole` and only their log stream, so the container
credential endpoint gives the engine nothing. Credentials are vended per phase
by the runs function (`app/domains/runs/vending.py`): a plan gets
`ReadOnlyAccess` plus an inline session policy
(`app/common/runs/session_policy.py`), an apply none. The run role check reads
the vending outcome of the newest run, never a separate STS call, so an untried
role is `unverified`. Every assume carries session tags `run_phase`,
`organization`, `project`, `workspace`; a trust without TagSession is refused,
never retried untagged (`aws_connect.TRUST_VERSION` "3").

- `plan_secret_arns`: with none listed, a confirmable plan reads any secret and
  a speculative plan (`plan_only`, `vcs_pr`) reads none, so every prod workspace
  with PR plans lists its secrets through the factory.
- When a refresh fails with "no session policy allows", add the read to
  `PLAN_EXTRA_READ_ACTIONS`. Readers plus secrets must fit STS's 2,048-char
  inline policy limit (422 `PLAN_SESSION_POLICY_TOO_LARGE`).
- `plan_assume_role_arns` grants `sts:AssumeRole` to exact reader ARNs in plan.
  `arn:aws:iam::*:role/<exact name>` is also accepted (account wildcard only) and
  renders in its own statement conditioned on `aws:ResourceOrgID` =
  `ORGANIZATION_ID` (`var.organization_id`); unset, it is a 422
  `ORGANIZATION_ID_UNSET`.
  Configs pick reader or writer with this, and `ephemeral = true` is required
  because a saved plan stores every other variable, so the apply would keep
  `plan` (needs Terraform 1.10 / OpenTofu 1.11):

```hcl
variable "webbpulse_run_phase" {
  type      = string
  default   = "apply"
  ephemeral = true
}
```

- Quick setup's plan role lives at path `role/<run role prefix>plan/plan-<ulid>`
  because the run role name is already 64 characters. A staged role is only
  switched to once its verification run finished its plan.
- Sessions last `run_credentials_duration_seconds` (cap 3600, chained-role
  limit). The runner's `credential_process` files expire five minutes early and
  `app/refresher.py` rewrites them ten minutes before expiry, so phases outlive
  the hour; static `AWS_*` keys are stripped because they would win and never
  rotate.

**Runs.** Runs are serial per workspace (`queued_behind`) because concurrent
executions would contend on the S3 lock. The state machine writes `errored`,
`applied` and `planned_and_finished` directly, so `consumers/endings.py` settles
any terminal row lacking `finished_at` from the stream. A run's phase comes from
its stored status, never the caller. A parked saved plan releases the queue but
still holds a semaphore slot; a run reaching apply discards stale saved plans
(409 `SAVED_PLAN_STALE`). A Step Functions DynamoDB integration cannot carry a
task token, so confirmations go through the `run-confirmations` SQS queue to a
route at the root that the HTTP API never lists (Lambda Web Adapter
pass-through only). In Root A the registry consumer route is shadowed by the runs
consumer at the same path, so tests call `route_record` directly.

**Runner.** Config unpacks to the fixed `<tmp>/webbpulse-run/config` with
`TF_DATA_DIR=.terraform` so `path.module` never changes between runs. A plan with
changes uploads its working directory as `workdir` (no provider binaries,
backend record, plan or runner tfvars), restored for the apply so plan-time
generated files exist. The runner holds no Step Functions permission;
`phase_tasks.report` resolves the task token from the task's ECS overrides.
`TF_VAR_webbpulse_run_phase`, `WEBBPULSE_TF_HOST`, `WEBBPULSE_TF_TOKEN` and
`WEBBPULSE_TF_ORIGIN_VERIFY` are exported after workspace variables so they
cannot be overridden; the WebbPulse provider block must leave `host`, `token`,
`origin_verify` unset since config beats environment. All output passes through
`app.logs.Redactor`.

**Run API tokens.** `run_api_token_scopes` gives a run a `wpk_` key of kind
`run_api`; the plan's key drops write scopes and speculative runs always get the
read-only key. `run_api_workspace_binding` (`app/common/core/auth.py`) binds it to
its own workspace and it never passes step-up; `workspaces:factory`, for the
WebbPulse-Platform factory workspace, lifts the binding. Behind the access gate
the runs function reads `x-origin-verify` from SSM into the bundle; the runner
task role never holds that read.

**Workload identity.** The plane is an OIDC issuer (`terraform/oidc_issuer.tf`).
JWKS is served from public keys baked into `SIGNING_KEYS` at deploy time, with no
AWS call, because Entra abandons a JWKS fetch after about five seconds
(AADSTS50166) and a cold boto3 plus `kms:GetPublicKey` took six (TF-75).

**HCL variables.** `hcl` variables go to `zz_webbpulse.auto.tfvars` as
`key = (<value>)`, the only way to set list or map inputs. `app/common/workspaces/hcl.py`
is the injection boundary: its scanner mirrors the engine's string, heredoc,
comment and interpolation rules without an HCL parser dependency. Sensitive
values are AES-256-GCM sealed under HKDF of `variables_master_key`, with an
encryption context binding them to one workspace and key.

**Cloud block (`tfe.v2`).** `/api/v2` speaks go-tfe's JSON:API. Workspaces are
never created from the CLI and carry no tags, so only `workspaces { name }`
selects one. CLI locks and engine locks are the same S3 `terraform.tfstate.tflock`
(`If-None-Match: *`). State version and output ids encode the S3 version, so no
lookup table exists. The configuration upload URL signs only the host because
go-tfe uploads without auth or content type; the 250 MB ceiling is enforced when
the CLI polls. Log URLs carry a 12 hour HMAC because go-tfe fetches them without
a bearer; apply logs start with three filler lines because the CLI skips three.
A plan reads `running` until the run holds its confirmation token, or the CLI
finds nothing to confirm. `wp-tf login` is the agent path (device grant, OS
keyring, no long-lived key).

**Registry.** Tag pushes go to `registry-ingest`, never `github-webhooks`. A
published version is immutable, so redeliveries and retags are skipped. GitHub
sends no push event when more than three tags are pushed at once, which is why
connect imports tags and `resync` exists. Provider uploads need no GitHub App:
the provider repo's release workflow writes to
`registry/provider-uploads/<ns>/<type>/<version>/<run>/` with `upload.json` last,
and signatures are verified against SSM `/<prefix>/provider-signing/public-key`.
Terraform prints the module location it was given when a download fails, so the
download route hands out a relative URL with a single-use ticket and serves the
archive itself; only an archive too big for a function response gets a presigned URL.

**VCS.** GitHub signs no timestamp, so deliveries older than `MAX_DELIVERY_AGE`
(three days) are dropped and the delivery-keyed dedupe handles replays. Ingest
reads the `vcs-uploads` record by upload id, never S3 object metadata; config
version and run ids derive from upload and workspace so duplicate events create
nothing. A pull request waits for GitHub's merge commit and reports on the head.
GitHub never reopens a completed check, so a confirmation creates new checks of
the same names. Reporting never raises. GitHub has no API for an App's Active
flag or event subscriptions; those are set on the App settings page.

## Conventions

- Fill gaps in the shared packages upstream (`webbpulse-python`,
  `webbpulse-typescript`, `terraform-aws-platform-modules`), never with a
  product-local workaround. Shared packages float to the newest release at build
  time; an exact pin is the exception and says why.
- User-facing copy says "software engineer", never "developer". No em dashes, no
  tagline language.
- Route guards: spinner only while `isLoading`, redirect on `!isAuthenticated`,
  guest guard redirects only once `!isBusy`. Never unmount a form on `isBusy`: it
  drops the MFA ticket the password leg returns.
- Management addresses use `tyler@webbpulse.com`.
- Nothing is clicked in the console; infrastructure changes go through Terraform.

## Pipeline deviations

Deploys are path scoped: `backend/` rebuilds the `-api` and `-worker` zip (CI
shards tests by domain), `runner/` rebuilds the arm64 runner image. Both plane
workspaces auto-apply. The prod plane manages the staging plane through its
`WebbPulse-Terraform-staging` workspace; staging never manages itself.

A fresh environment takes two applies: the first leaves `lambda_api_enabled`
false (no functions), the backend deploy's zip job seeds the bootstrap object,
and the second turns on `lambda_api_enabled`, `lambda_api_consumers_enabled`
and `lambda_api_routes_enabled`. After that the zip job owns the code.
Sequence in `terraform/README.md`.

## End-to-end

`backend/e2e/` extends the shared `webbpulse.e2e` plugin and is never forked.
The `e2e-local` job in `ci.yml` runs the suite on a stack built from source
whenever backend or frontend changes, and `all-checks-passed` requires it. `E2E_*` variables live on the `staging` GitHub Environment
(`gh variable set --env staging`). Login users come from `/api/auth/e2e/users`,
gated by `ephemeral_users_enabled`, so non-production only.

`WebbPulse/webbpulse-terraform-staging-e2e` (id 1389889459, public) is load
bearing for staging e2e. It is declared in the WebbPulse-Platform factory, and
its ruleset requires the `webbpulse-terraform` check pinned to the staging App
(5090187, installation 165274032), which is installed there and not on this
repo. The staging `first-run` workspace is bound to it. Keep its fixtures where
they are: branch `registry-proof` with tag `v0.1.0` (`test_registry.py`), and
branch `registry-backfill-fixture` with tags `v0.2.0` and
`registry-backfill-fixture` (`test_registry_backfill.py`).

There is no e2e AWS account; AWS e2e runs in the staging account. Every role the plane can vend in its own account
carries `<prefix>-workspace-boundary` (`terraform/run_role_boundary.tf`), which
denies the plane's own resources by name and by `Project`/`Environment` tags and
denies creating unbounded principals. The staging e2e run role
(`terraform/e2e_run_role.tf`) trusts only sessions named `run-*@e2e-*` tagged
with the `e2e` project (`prj-01M4MMMBY4YNCV5C3WNBEBQJQD`) plus the ids in
`e2e_run_role_workspace_ids`. `test_aws_connect.py` creates
`<prefix>-e2e-quick-setup` (`terraform/e2e_quick_setup.tf`), proves the deny with
IAM simulations, always deletes the stack, and skips in `e2e-local`.
