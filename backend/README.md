# WebbPulse Terraform backend

The control plane's API: workspaces, variables, configuration versions, runs, the
module and provider registry, policy sets and the GitHub App. FastAPI on Lambda, with
DynamoDB for records and Step Functions for each run. It deploys as one zip with two
functions: `-api` serves every domain's routes behind the Lambda Web Adapter, and
`-worker` consumes the queues and streams.

## Layout

```
app/
  common/
    composition/   settings, the domain map and the composition roots
    core/          auth, middleware, logging, the variable cipher
    db/            table names and repositories
    github/        App credentials, repositories, webhook parsing
    identity/      the glue to the shared identity package
    tfe/           what the HCP Terraform API routes share
    notifications/, policies/, runs/, workspaces/   logic more than one domain uses
  domains/
    workspaces/    workspaces, projects, variables, config versions
    runs/          runs, the runner's routes, credential vending
      consumers/   the queue and stream consumers
    registry/      the module and provider registry, tag publishing and tag import
    github/        the GitHub App's setup and its webhook route
    policies/      OPA policy sets
  worker/          the `-worker` function's handler
e2e/               the deployed-stage suite, extending webbpulse.e2e
scripts/           local setup, account creation, backfills and the OpenAPI export
tests/             laid out like app/, one directory per domain, which is how CI shards
```

`wiring.DOMAINS` is the map every composition is built from, so they cannot drift.
`app/common/composition/app.py` mounts every domain in one process for local work
and the suite, and `api.py` beside it does the same for the `-api` function.
`app/domains/<name>/entrypoint.py` serves one domain's routes alone.

## Commands

`webbpulse` is served from CodeArtifact, so `uv sync` and `uv lock` need
credentials for its index. uv gets them from the `keyrings.codeartifact` keyring
backend, so no token ever appears on a command line. Once per machine, run
`uv tool install keyring --with keyrings.codeartifact`, then in
`~/.config/python_keyring/keyringrc.cfg` set
`default-keyring=keyrings.codeartifact.CodeArtifactBackend` under `[backend]` and
`profile_name=WebbPulse-Artifacts/AgentToolkit` under `[codeartifact]`. The index
URL in `pyproject.toml` already carries the `aws` username, so every uv command
only needs `UV_KEYRING_PROVIDER=subprocess`.

```bash
UV_KEYRING_PROVIDER=subprocess uv sync
```

Never fetch a CodeArtifact token on the command line, `export` it or hold it in a shell variable: it can leak into a transcript.

```bash
uv sync                      # install, including dev dependencies
uv run ruff check            # lint
uv run ruff format           # format
uv run pyright               # type check app and tests
uv run pytest                # the whole suite, moto backed
uv run pytest tests/domains/runs   # one domain
```

To run the app outside the suite, start DynamoDB Local, export the settings, then
create the tables and an admin to sign in as:

```bash
docker compose up -d dynamodb-local

export ENVIRONMENT=local DYNAMODB_ENDPOINT_URL=http://localhost:8002
export AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_DEFAULT_REGION=us-west-2
export IDENTITY_TABLE_PREFIX=webbpulse-terraform-local IDENTITY_ENVIRONMENT=local
export IDENTITY_SIGNER=local IDENTITY_LOCAL_SIGNER_SEED=local-dev
export IDENTITY_SIGNING_KEY_ARNS='["arn:aws:kms:us-west-2:000000000000:key/local"]'
export IDENTITY_ISSUER=http://localhost:8000/api/auth
export IDENTITY_AUDIENCE=webbpulse-terraform-local-api
export CONTROL_PLANE_USER_PASSWORD='choose-a-local-password'

uv run python scripts/create_local_tables.py
uv run python scripts/seed_local_user.py you@example.com
uv run uvicorn app.common.composition.app:app --reload --port 8000
```

Without `DYNAMODB_ENDPOINT_URL` the app talks to real AWS, and without
`IDENTITY_ISSUER` it mounts no sign-in routes.

The workspaces and runs domains can also run as a container each:

```bash
scripts/compose_domains.sh
```

The script fetches the CodeArtifact token the image build needs and passes it
as a BuildKit secret; it is never printed or put on a command line.

## End-to-end

`e2e/` extends the shared `webbpulse.e2e` plugin rather than forking it:
`test_shared.py` collects the seven shared groups, `conftest.py` supplies the
product hooks, and `test_product_flows.py` carries the run lifecycle.

```bash
uv sync --group e2e
uv run pytest e2e --no-cov -n auto --dist loadgroup
```

The suite reads the `E2E_*` variables, which the reusable workflows set from the
`staging` Environment. `e2e.yml` runs the full suite after every deploy, and the
`e2e-local` job in `ci.yml` runs it on a stack built from source when a pull request
changes the backend or frontend.

Two product facts the shared plugin cannot know:

- Write scopes come from `is_admin`, so the `ephemeral_user` fixture is
  overridden to create its user with that attribute.
- The SPA carries no `data-testid` attributes, so the login form hook supplies
  CSS locators.

## Auth

A person arrives with a JWT the API Gateway authorizer has already verified. An
agent arrives with a `wpk_` API key. Both render as the same claims object, so a
route guarded by `require_scopes` cannot tell them apart. The scopes are
`workspaces:{read,write}`, `variables:{read,write}`, `configs:{read,write}`,
`runs:{read,write,apply}`, `state:{download,write,read-outputs}`,
`registry:{read,write}` and `admin`. A key's stored scopes are intersected on every request
with what its owner holds now, and a new key expires in 90 days by default, 365
at most for a dated expiry, or never when minted with `no_expiry: true`.

The runner is separate. `POST /runs/{id}/runner-token` mints a `wpk_` key scoped
`runner` for a runner task that proves its identity, bound to that run and
expiring after four hours, and only that token opens `GET /runs/{id}/bundle` and the
`credentials`, `heartbeat`, `artifact-uploads` and `phase-result` routes beside it. The
bundle carries decrypted sensitive
variables, so no human scope reaches it, and every terminal transition revokes
the token.

The bundle mints only the plan's read URL. An upload's presigned PUT signs the
exact `Content-Length` it will receive, which is unknown when the bundle is
built, so the runner posts each artifact's byte count to
`POST /runs/{id}/artifact-uploads` as `{artifact, size_bytes}` and gets back
`{url, headers, expires_in}` to send verbatim. A size above that artifact's
ceiling is a 413, and the log's key comes from the run's stored phase, so a
plan-phase runner cannot target the apply transcript.

## Identity

The JWTs above are issued by this same backend. The `-api` function mounts
the `webbpulse.identity` router, which carries its own `/api/auth` prefix, so the
issuer and the product API are one deployment. The router mounts only when
`IDENTITY_ISSUER` is set, and `app/common/identity/package_glue.py` imports the
package inside function bodies, so a process without an issuer never loads it.

Accounts live in the `users` table, which is this repository's own. The identity
module's tables are named from `IDENTITY_TABLE_PREFIX`, which Terraform sets
to `local.prefix`. That variable is read rather than derived because the stack
slugs production to `prod` while `ENVIRONMENT` is the word `production`.

`ControlPlaneIdentityHooks` refuses a disabled or unverified account with one
message for both, so a caller cannot use the refusal to tell which addresses
exist, and maps `is_admin` onto an `admin` entry in the token's `roles` claim.

It also stamps the token's `scope` claim, space joined, which is what
`require_scopes` reads once `coerce_claims` splits it. An admin holds every scope
in `ALL_SCOPES`; anyone else holds the read scopes only, so a signed-in non-admin
can see the control plane without changing it. `runner` is in neither, because it
is not in `ALL_SCOPES`. The refresh flow re-derives claims through the same hook,
so a rotated token carries the scopes a fresh sign-in does.

### Creating the first account

`IDENTITY_REGISTRATION_ENABLED` is `false` in every deployed environment, so
there is no self-service sign-up. `scripts/create_user.py` creates or updates one
verified admin and its password credential. It is re-runnable, which is also how
a password is rotated, and it prints nothing secret.

The password comes from `CONTROL_PLANE_USER_PASSWORD`, never from an argument,
so it stays out of the shell history and the process list. The `--environment`
flag must match `ENVIRONMENT`, which is what stops a staging shell writing into
production.

```bash
AWS_PROFILE=WebbPulse-Terraform-Staging/AgentToolkit \
AWS_REGION=us-west-2 \
ENVIRONMENT=staging \
IDENTITY_TABLE_PREFIX=webbpulse-terraform-staging \
USERS_TABLE=webbpulse-terraform-staging-users \
CONTROL_PLANE_USER_PASSWORD='...' \
  uv run python scripts/create_user.py --environment staging tyler@webbpulse.com
```

`IDENTITY_TABLE_PREFIX` is passed explicitly here because a shell is not the
Lambda and carries none of the function's environment. It is `local.prefix`:
`webbpulse-terraform-staging` in staging and `webbpulse-terraform-prod` in
production.

## HCL variables

A terraform variable can set `hcl`, which makes the runner write its value into a
native `zz_webbpulse.auto.tfvars` as `key = (<value>)` rather than into the JSON
tfvars file, so the engine parses it. That is the only way a `list` or `map`
typed input variable can be given a value. It is refused on an `env` variable,
whose value is a string to the process with nothing to parse it. The value is
checked at write time by `app/common/workspaces/hcl.py` without an HCL
parser. The check is also the injection boundary: its scanner mirrors
the engine's string, heredoc, comment and interpolation rules, so a value whose
brackets balance outside them cannot close the wrapping parenthesis and add an
attribute. The engine stays the authority on meaning, so a function call passes
the check and fails the run. A sensitive variable can still be HCL: it is sealed
like any other value, the check runs before sealing and never echoes the value,
and the runner registers the expression and its string and heredoc literals with
the redactor.

## Sensitive variables

A variable marked sensitive is sealed app side with AES-256-GCM under a key
derived by HKDF from the app secret's `variables_master_key`, following the same
envelope pattern as TOTP. The encryption context binds the ciphertext to one
workspace and key, so a row copied to another key will not decrypt. The API never
returns a sensitive value; the run bundle is the only reader.

## The run role

A workspace's run role is optional at create and attached afterwards, because the
role cannot exist first: its trust policy names the workspace id as the external
id, so the id has to be handed out before the role can be written. Every workspace
response carries `run_role_setup` with the principal to trust (`principal_arn`, and the
same role in `principal_arns`), the external id and the role name, which is
`<prefix>-workspace-<ulid>`. The principal is the control plane's credential vending
role, `<prefix>-run-credentials`, which may assume roles of that name and the ones
listed in `external_run_role_arns`. Runner tasks cannot assume a run role.

When the runner fetches its bundle, `app/domains/runs/vending.py` assumes the vending
role and from there the run role, with the phase's session policy and the `run_phase`,
`organization`, `project` and `workspace` session tags. A workspace can name a separate
plan role, which a plan uses instead. Sessions last at most an hour, and the runner asks
for fresh ones through `POST /runs/{id}/credentials`.

`GET /workspaces/{id}/run-role/check` answers whether the role can be
assumed, from what past runs recorded rather than an STS call: every run stores the
role ARN it was created with, and the newest run on the current ARN that got past
AssumeRole, or failed on it, is the answer. It is `{connected, status,
account_id, error, run_id, checked_at}` with `status` one of `connected`, `failed`
or `unverified`, and a role no run has tried yet is `unverified`, so a plan only
run is the check. The GET writes nothing and needs `workspaces:read`. The POST
gives the same answer and stamps `run_role_checked_at` and `run_role_account_id`
on `connected`, clearing both otherwise and on any PATCH that changes the ARN. A
workspace with no ARN is a 400 carrying
`RUN_ROLE_MISSING`; creating a run against one is a 409 with the same code.

## Runs

Runs that can apply are serial per workspace: one created while another is
active is stored `pending` with `queued_behind` set, and the previous run's
terminal transition promotes the next one. Two concurrent applying executions
would otherwise contend on the S3 state lock. A plan only run, which every pull
request plan is, never blocks an apply and starts at once, limited only by the
semaphore and the workspace's `max_concurrent_speculative_plans` if it sets one, and plans under `-lock=false`, as speculative plans do on HCP
Terraform.

A run's phase comes from its stored status, never from the caller, because the
plan phase gets a read-only IAM session policy and the apply phase an
unrestricted one.

Cancelling a run releases the concurrency semaphore itself, because
`StopExecution` skips the state machine's own release states, and creating a run
prunes holders whose runs are finished or gone, so a stuck semaphore is fixed by
starting any run.

A phase task that never starts fails its run promptly rather than waiting out the
Plan or Apply state's heartbeat allowance. An EventBridge rule on the
runner cluster's ECS `Task State Change` events with `stopCode` `TaskFailedToStart`
feeds `webbpulse-terraform-<env>-run-task-failures`, and
`app/domains/runs/consumers/task_failures.py` reads the run id and task token back
out of the task's own container environment overrides and sends `SendTaskFailure`,
so the execution takes its existing `MarkErrored` and `ReleaseSemaphoreAfterFailure`
path within seconds.

## VCS ingest

The VCS bridge's ingest half. A workspace binds itself to a repository with
`vcs_repo`; there are no per repository roles and no repository map. Connecting a
repository (create or PATCH) resolves it through the GitHub App from the `app`
secret the workspaces function already reads: the App JWT finds the installation
and its token lists the repositories, which records `vcs_repository_id`,
`vcs_installation_id` and the canonical name and defaults `tracked_branch` to the
default branch. A repository the App cannot see is 422 `VCS_REPO_NOT_INSTALLED`,
and a GitHub failure is 502/503 `GITHUB_UNAVAILABLE`. A rename keeps the binding
and a new repository under the old name does not inherit it. `working_directory`
is normalized to a clean relative path, `tracked_branch` must be a valid git branch
name, and trigger patterns are trimmed.

The GitHub App webhook consumer
(`app/domains/runs/consumers/webhooks.py`) writes an ingest record to `vcs-uploads` (three day
TTL) and the tarball to `ingest/<upload_id>.tar.gz`. S3 Object Created on `ingest/`
goes through EventBridge to the
`vcs-ingest` queue as `config_ingested`, and `app/domains/runs/consumers/ingest.py`
reads the record by the upload id in the key, never the object's metadata. For
each bound workspace it applies the branch filter (a push needs `tracked_branch`),
`speculative_plans` (for pull requests), and `trigger_patterns` as recursive globs
against `.webbpulse/changed-paths.txt` (empty patterns mean
`<working_directory>/**`, and a missing list or `*` matches everything).
`file_triggers_enabled: false` is HCP's "Always trigger runs" and skips the path
filter. It copies the tarball to a config version and creates a run sourced `vcs_push` (normal) or
`vcs_pr` (plan only) with a `vcs` block and a `vcs` actor. The config version and
run ids are derived from the upload and the workspace, so a redelivered message or
a second S3 event for the same object creates nothing new. A newer upload from the
same source cancels that source's pending runs and discards one awaiting
confirmation; a late older upload starts nothing. A workspace with no run role is
skipped.

## The confirmations queue

A Step Functions DynamoDB integration cannot carry a task token, so the state
machine sends `{"kind": "run_confirmation_requested", "run_id", "task_token"}`
to `webbpulse-terraform-<env>-run-confirmations` instead. The worker function consumes
it through an event source mapping with a batch size of one and
`ReportBatchItemFailures`. Each event source invokes its own alias of the worker, and
`app/worker/handler.py` picks the consumer by that alias.
`app/domains/runs/consumers/confirmations.py` stores the token, conditionally on the run
still awaiting a confirmation.

No HTTP API route reaches a consumer. A record that cannot be stored is returned as a
batch item failure, which retries the message and eventually parks it rather than losing
a token an execution is blocked on.

## GitHub App

`app/domains/github` sets up the environment's one GitHub App from the admin
page at `/settings/github`. Every route needs the `admin` scope, which only an
admin session or a key minted with it holds.

**Create.** With no App configured the page offers "Create GitHub App".
`POST /github/app/manifest` stores a single use state for 30 minutes and returns
the manifest; the SPA posts it to GitHub as a form. GitHub redirects to the
manifest's `redirect_url`, `<frontend>/settings/github/created`, which forwards
the code and state to `POST /github/app/conversions`. That spends the state,
converts the code with `webbpulse.integrations.github.convert_manifest_code`,
writes the `GITHUB_*` keys into the `app` secret in one version with
`SecretStore.set_many`, and stores the slug and App id in the `github` table.
The manifest points the App's webhook at this API's `/api/v1/github/webhooks`, and the
secret GitHub generates for it is stored with the other keys. With no `API_BASE_URL`
configured the App is created without a webhook.
The App is named `WebbPulse Terraform` in production and
`WebbPulse Terraform (<environment>)` elsewhere, which GitHub slugs to
`webbpulse-terraform-<environment>`. GitHub has no API to rename an App, so a
rename happens in its settings: `GET /github/app` re-reads `GET /app` with the
App JWT at most once a minute and stores the new name, slug and links, which the
install and settings URLs follow.

**Finish setup.** GitHub has no API for an App's logo. The created page links to
the App's settings, offers `/github-app-logo.png` (512x512 PNG of the mark,
under GitHub's 1 MB limit) for Display information, then Upload a logo, and
shows `#4d9fff` (`--color-accent`, dark) to paste into Badge background color,
which GitHub shows only after the upload. The same step stays on the settings
page under "Logo and badge colour".

**Install.** `POST /github/install-state` returns
`https://github.com/apps/<slug>/installations/new?state=`. GitHub returns to the
manifest's `setup_url`, `<frontend>/settings/github/setup`, which posts the
installation id to `POST /github/installations`. The state is checked, then the
installation is read with the App JWT, so an id belonging to another App is
refused. An `update` redirect carries no state and may only refresh an
installation already stored.

**Credentials.** `app/common/github/loader.py` reads them from the `app` secret
with a 60 second TTL, caching a missing App too, so credentials written by the
conversion reach other warm functions within a minute; the writer invalidates
its own cache at once. The slug comes from the `github` table first and
`GITHUB_APP_SLUG` second.
