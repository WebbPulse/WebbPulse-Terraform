# WebbPulse Terraform

A self-hosted Terraform control plane that runs on AWS serverless services. It
does the job HCP Terraform does for a team: it holds workspaces, variables and
state, runs plans and applies in isolated containers, and keeps a record of who
changed what. It speaks enough of the HCP Terraform API that the stock Terraform
CLI works against it with a `cloud {}` block and `terraform login`.

What it does:

- **Runs.** A plan, a confirmation, then an apply, for Terraform or OpenTofu at
  the version the workspace pins. Workspaces can auto-apply, and a finished run
  can trigger runs on other workspaces.
- **GitHub.** A push to the tracked branch starts a run and a pull request gets a
  speculative plan, both reported back as checks.
- **Cloud access without stored keys.** Each phase gets short-lived credentials for
  the workspace's own AWS run role, and a plan gets a read-only session. Google
  Cloud and Azure are reached through workload identity.
- **Private registry.** Modules published from Git tags and signed providers, over
  the standard registry protocols.
- **Policy checks.** OPA policy sets, attached through the API, are evaluated
  against the plan.
- **Around the runs.** Projects, notifications, state history, scoped API keys,
  passkeys and authenticator codes, and an audit log.

## Status

WebbPulse uses it to run its own infrastructure, including this repository's.
Production is at `https://terraform.webbpulse.com`. Both environments sit behind
an access gate that admits a named list of people, and registration is disabled,
so it is not a service you can sign up for. The source is public to read under the
[PolyForm Strict License](LICENSE), which allows noncommercial use only and does
not permit changes or redistribution.

## How it works

The API is FastAPI, deployed as two Lambda functions: `-api` serves every HTTP
route and `-worker` consumes the queues and streams. A React single page app sits
in front on CloudFront. DynamoDB holds the records and S3 holds state and
artifacts. Each run is one Step Functions execution, and each plan or apply is one
Fargate task that exits when the phase ends. State locking is Terraform's native S3
lockfile, which is why the engine floor is 1.11.

## Repository layout

| Path | Holds |
| --- | --- |
| `backend/` | The FastAPI domains, the worker and the end-to-end suite |
| `frontend/` | The Vite React app |
| `runner/` | The Fargate task that executes one phase of one run |
| `terraform/` | The Terraform root for both environments, and a separate root for the Stripe catalog in `terraform/stripe` |
| `ops/break-glass/` | Applies the control plane's own Terraform when the control plane cannot |
| `examples/` | Configurations for driving the control plane by hand, starting with `first-run` |

`backend/`, `frontend/`, `runner/`, `terraform/` and `examples/first-run/` each
carry a README with their layout and commands. `terraform/README.md` also holds the
bootstrap sequence, the workspace variables and the break-glass procedure. The
Standupless document "Terraform plane agent notes" (id
`01M4MERJW1XV5D79VDF213GY5V`, read through the standupless MCP `get_document` tool)
holds the internal design, runbooks and gotchas.

## Run it locally

You need Python 3.13, [uv](https://docs.astral.sh/uv/), Node 22 and Docker. The
`webbpulse` and `@webbpulse/*` packages come from a private CodeArtifact
repository, so installing needs WebbPulse AWS access; `backend/README.md` and
`frontend/README.md` have the login steps.

The backend, on port 8000 against a local DynamoDB:

```bash
cd backend
UV_KEYRING_PROVIDER=subprocess uv sync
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

The frontend, on port 5173, in a second shell:

```bash
cd frontend
npm install
npm run dev:local
```

Sign in with the address and password you seeded. Runs do not execute locally: they
need Step Functions, Fargate and S3.

## Test and ship

| Slice | Lint and format | Types | Tests |
| --- | --- | --- | --- |
| `backend/`, `runner/` | `uv run ruff check . && uv run ruff format --check .` | `uv run pyright` | `uv run pytest` |
| `frontend/` | `npm run lint && npm run format:check` | `npm run build` | `npm run test:run` |
| `terraform/` | `terraform fmt -check -recursive` | `terraform validate` | none |

`ci.yml` runs the checks for what a pull request touches, plus the end-to-end suite
on a stack built from source when the backend or frontend changes.
`all-checks-passed` gathers them into one check.

Work branches from `staging` and merges back there by pull request. A merge deploys
what changed to staging, and `e2e.yml` then runs the suite against it. A release is
a `staging` to `main` pull request, which deploys the same way to production. The
control plane plans and auto-applies its own infrastructure, in the workspaces
`WebbPulse-Terraform-staging` and `WebbPulse-Terraform`.

The rest of this file is reference: the contract the slices share.

## Environments

`var.environment` is `staging` or `production` and selects everything else.
Resource names use the environment slug, where `production` becomes `prod`, in
the prefix `webbpulse-terraform-<slug>`. Both accounts are `us-west-2`.

| | Staging | Production |
| --- | --- | --- |
| Branch | `staging` | `main` |
| AWS account | 870550636948 | 897427573432 |
| Slug | `staging` | `prod` |
| Frontend host | `staging.terraform.webbpulse.com` | `terraform.webbpulse.com` |
| API host | `api.staging.terraform.webbpulse.com` | `api.terraform.webbpulse.com` |
| `identity_jwt_mode` | `gate` | `gate` |
| Access gate | on, `var.access_gate` | on, `var.access_gate` |

Custom domains and the gate require `var.staging_profile` of `full` together with
`var.route53_zone_id`. With `reduced` the hostnames fall back to the CloudFront
and HTTP API endpoints, and the CORS origin follows. With custom domains on, the
default `execute-api` endpoint is disabled, so the API answers only on its host.

With the access gate on, `identity_jwt_mode` must be `gate`, since a route takes
one authorizer and the gate's already holds the slot. Production refuses `off`,
and `gate` without a working access gate, since neither enforces anything there.
`native` and `lambda` are for production without the gate.

## Storage

Three buckets, all created by the platform `s3-bucket` module.

| Bucket | Holds | Lifecycle |
| --- | --- | --- |
| `webbpulse-terraform-<slug>-state` | Workspace state at `workspaces/<workspace_id>/terraform.tfstate` | Noncurrent versions expire after 365 days, 10 kept |
| `webbpulse-terraform-<slug>-artifacts` | Config tarballs under `configs/`, plan artifacts and phase logs under `runs/`, VCS ingest tarballs under `ingest/`, published modules and providers under `registry/`, policy bundles under `policy-sets/` | `configs/` and `runs/` expire after `var.artifact_retention_days`, default 90; `ingest/` after three days |
| `webbpulse-terraform-<slug>-provider-mirror` | Provider packages and engine releases the runner reuses | Both expire after `var.provider_mirror_retention_days`, default 90 |

The artifacts bucket allows CORS `PUT` from the frontend origin so a
configuration version uploads straight to S3 over a presigned URL. The runner's own
role reaches only the provider mirror: every artifact transfer is presigned, and
state goes through a vended session narrowed to the workspace.

## DynamoDB

`terraform/dynamodb.tf` declares the tables, prefixed `webbpulse-terraform-<slug>-`,
with deletion protection in production.

| Table | Key | Index |
| --- | --- | --- |
| `workspaces` | `workspace_id` | `by_name` on `name`, `by_vcs_repo` on `vcs_repo_key`, `by_vcs_repository_id` on `vcs_repository_id` |
| `projects` | `project_id` | `by_name` on `name_key` |
| `runs` | `run_id` | `by_workspace` on `workspace_id`, range `created_at`; `by_recency` on `collection`, range `run_id` |
| `variables` | `workspace_id`, range `key` | none |
| `config-versions` | `config_version_id` | `by_workspace` on `workspace_id`, range `created_at` |
| `users` | `id` | `email_lower-index` on `email_lower` |
| `vcs-uploads` | `upload_id` | none, TTL on `expires_at` |
| `registry` | `pk`, range `sk` | none, TTL on `expires_at` |
| `github` | `pk`, range `sk` | none, TTL on `expires_at` |
| `notification-configurations` | `workspace_id`, range `notification_id` | none |
| `policy-sets` | `pk`, range `sk` | `by_version` on `policy_set_version_id` |
| `rate-limits` | `pk` | none, TTL on `expires_at` |
| `audit` | `tenant_id`, range `event_id` | `target_key-event_id-index` on `target_key`, range `event_id`; TTL on `expires_at` |

The `runs` table also holds the concurrency semaphore as a single item with
`run_id` of `run-semaphore`, whose `holders` string set the state machine adds to
and removes from. `var.run_concurrency_cap`, default 25, is the size it is
condition checked against. It is an abuse limit, not a queue: 25 one vCPU runner
tasks sit under the 30 vCPU Fargate On-Demand quota in both accounts. Runs that
can apply on one workspace stay serial whatever the cap. Plan only runs do not queue
unless the workspace caps its concurrent speculative plans.

VCS ingest is described in `backend/README.md`. The identity module creates tables
of its own beside these, for credentials, refresh tokens, second factors and the
rest, and `users` is the only account row this control plane keeps.

## Backend

The product API is mounted under `/api/v1`, and `frontend/src/api/openapi.json` is
its generated reference. Other paths sit beside it:

| Path | Serves | Credential |
| --- | --- | --- |
| `/api/v1` | Workspaces, projects, variables, configuration versions, runs, registry, GitHub App, audit | A session JWT or a `wpk_` API key |
| Runner routes under `/api/v1/runs/{run_id}/` | One run's bundle, credentials, heartbeats, uploads and results | The run token, or the task's signed identity for the token exchange |
| `/api/v1/github/webhooks` | GitHub deliveries | The webhook signature |
| `/api/v2` | The HCP Terraform API the CLI and `go-tfe` call | A `wpk_` API key |
| `/v1/modules`, `/v1/providers` | The Terraform registry protocols | A `wpk_` API key |
| `/v1/oauth/token` | The code exchange behind `terraform login` | A one-time code |
| `/api/auth` | Sign-in, sessions and second factors, from the shared identity package | Varies by route |

Every other product route in `terraform/apigateway.tf` is marked
`require_identity_jwt`. A person arrives with a JWT the gateway authorizer verified.
An agent arrives with a `wpk_` key, which the gateway authorizer passes through by
prefix (`identity_jwt.api_key_prefixes`), behind the gate's origin header or signed
cookies. `claims_or_api_key` then verifies it in process, reloading the owner on
every request so a disabled or demoted owner's keys lose their scopes at once. Both
render as the same claims, so a scope guard cannot tell them apart. API Gateway's
native JWT authorizer refuses any bearer that is not a JWT, so `native` mode cannot
admit agent keys on product routes.

`runs:apply` exists so confirming an apply can be granted separately from
creating or cancelling a run. Applying from the CLI is ordinary, as with an HCP
user token: a default `wp-tf login` session carries read and write on workspaces,
variables, configs, runs and the registry plus `runs:apply` (`wp-tf`'s
`STANDARD_SCOPES`), and the key `terraform login` leaves carries `runs:apply` too,
plus `state:download` and `state:write` for `terraform output`, `state mv`, `import`
and `force-unlock`. Both are limited by the person's own scopes, so only an admin
gets the state scopes. A `wp-tf login` session gets `state:download`,
`state:write` and `admin` only when named. A run's API token never gets `runs:apply`.

Confirming and discarding a run take no step-up: a browser session, a `wp-tf login`
session and a key all confirm on their scopes alone, as an HCP user token does
(TF-52). The other sensitive writes still need a login within 15 minutes; in the
browser a stale one opens an in-place prompt (passkey, authenticator code or
password) and the action is retried once it succeeds.

A browser session slides while it is used: each refresh pushes its idle limit
out to 12 hours from then, up to 7 days from the sign-in, after which the person
signs in again. Signing out and revoking a session end it at once. The access gate
in front of the site lasts the same 7 days.

`DELETE /workspaces/{workspace_id}` follows HCP Terraform's safe delete. It is a
409 carrying `WORKSPACE_MANAGES_RESOURCES` while the current state tracks any
resource instance, so apply a destroy run first, or pass `?force=true` to delete
anyway and leave those resources unmanaged. Either mode is a 409 carrying
`WORKSPACE_HAS_ACTIVE_RUN` while a run on the workspace has not finished. A
delete removes the workspace's finished runs, its current state object (the
versioned bucket keeps the history behind a delete marker), its variables and
then the workspace row, so a failure part way leaves the workspace in place for a
retry. Config versions are left to the artifacts bucket lifecycle.

### Agent API keys

The three `/api-keys` routes are how a `wpk_` key comes to exist. `POST` mints
one and returns the plaintext in that response and nowhere else, since only its
SHA-256 reaches the table; `GET` lists the caller's own keys without the
plaintext; `DELETE` revokes one, the caller's own or, for an admin, anybody's.
Keys and run tokens share the identity `api-keys` table, and the list and revoke
routes leave run tokens out: revoking one would strand a run mid-apply.

They are guarded by authentication rather than by a scope. A key carries at most
what its minter holds, narrowed further if the request asks for less, so
requiring a scope to mint one would gate a capability the caller already has.
What is gated is the credential kind: minting requires a signed-in person and
refuses an API key actor with `API_KEY_ACTOR_FORBIDDEN`, because a key able to
mint its successor would outlive being revoked. Listing and revoking stay open to
a key so a service can rotate the credential it is holding.

A new key expires 90 days out when the request names no `expires_at`, and no
later than 365 days out when it does (422 otherwise). `no_expiry: true` mints a
key that stays valid until it is revoked, rendered with `expires_at: null`;
sending it with `expires_at` is a 422. On every request a key's stored scopes are
intersected with what its owner holds now (`auth.key_owner_scopes`, read from the
`users` table), so a demoted admin's keys fall to the read scopes and a disabled,
unverified or deleted owner's keys hold nothing.

Queue and stream batches go to the `-worker` function, one alias per event source,
so the HTTP API never routes them.

### Identity

`/api/auth` is the shared `webbpulse.identity` package's own router, mounted by
the `-api` function with no prefix because it already carries the issuer's
path. The glue lives in `backend/app/common/identity/`, is imported only when
`IDENTITY_ISSUER` is set, and reads the identity module's tables plus the
`users` table through `IdentityHooks`, where `is_admin` becomes an `admin` entry
in the `roles` claim and the `scope` claim an admin's token carries: an admin
holds every scope, anyone else the read scopes only.
Registration is disabled in every environment, so the first
account is created with `backend/scripts/create_user.py`; the backend README has
the command. There is no email sender configured, so the package declares no
email route, and no OAuth client id, so it declares no OAuth route.

## Runs and Step Functions

A run holds one of ten states.

| State | Meaning |
| --- | --- |
| `pending` | Created, queued behind another applying run on the workspace |
| `planning` | Plan task running |
| `planned` | Plan finished |
| `awaiting_confirmation` | Plan has changes and is waiting for `runs:apply` |
| `applying` | Apply task running |
| `applied` | Apply finished |
| `planned_and_finished` | Plan only, or a plan with no changes |
| `errored` | A phase or the execution failed |
| `cancelled` | Cancelled |
| `discarded` | Discarded before it applied |

`applied`, `planned_and_finished`, `errored`, `cancelled` and `discarded` are
terminal. Only `awaiting_confirmation` is confirmable; `planned` and
`awaiting_confirmation` are discardable.

One execution per run, named for the run id, started by the runs domain with
`run_id`, `workspace_id` and `plan_only`. No run token is in the input or passed to
a task, so none reaches the execution history. Every state keeps the input on the
state path so the apply task still sees the run id. The states in order:

1. `AcquireSemaphore` adds the run to the `holders` set, condition checked
   against the cap, retrying every 15 seconds up to 240 times.
2. `Plan` runs the plan task definition with `runTask.waitForTaskToken`, timing
   out at `var.plan_timeout_seconds`, default 7200. The runner beats through the API
   every minute once it has its run token, and a phase that goes
   `var.task_heartbeat_seconds`, default 1200, without a beat is stopped. That
   allowance mostly covers a slow Fargate placement.
3. `PlanOutcome` chooses: a plan only run, or one with no changes, goes straight to
   `MarkPlannedAndFinished`; anything else goes to `AwaitConfirmation`.
4. `AwaitConfirmation` uses `sqs:sendMessage.waitForTaskToken` to put a
   `run_confirmation_requested` message carrying the run id and the task token on
   the confirmations queue, timing out at `var.confirmation_timeout_seconds`,
   which defaults to null and lets the environment decide: 86400 in production,
   7200 in staging.
5. `Apply` runs the apply task definition the same way, timing out at
   `var.apply_timeout_seconds`, default 14400.
6. `MarkApplied` or `MarkPlannedAndFinished` then `ReleaseSemaphore`; any failure
   catches to `MarkErrored` then `ReleaseSemaphoreAfterFailure` then `Failed`. A
   failure before the semaphore was taken goes to `MarkErroredWithoutSemaphore`, and a
   discard releases the semaphore without marking the run. A phase that goes silent or
   outruns its budget has its task stopped, and the run errors with a message saying
   which.

A Step Functions task token cannot travel through a DynamoDB integration, so the
confirmation path is indirect. The state machine sends the token to the queue,
the runs domain's confirmations consumer stores it against the run conditionally
on the run still awaiting a confirmation, and `POST /runs/{run_id}/confirm` sends
task success with it. Until the token lands the confirm route answers 409, which
is the only window in which a planned run cannot be confirmed. The event source
mapping runs with a batch size of one and reports batch item failures, so a
malformed or unusable message parks on the dead letter queue rather than losing a
token nobody else holds.

A workspace with `auto_apply` on (HCP's auto-apply, off by default) is confirmed by
the system when the token lands. A run snapshots the setting at create, only for an
`api` or `vcs_push` run that is not plan only, and the consumer reads the workspace
again before confirming, so turning it off holds a run already planned. The run also
records whether its creator could apply (`auto_apply_authorized`): a request from a
caller without `runs:apply` gets a run that waits for a confirmation, and one that asks
for auto-apply outright is refused. A push to the tracked branch counts as able to. The
decision's actor is `{"kind": "system", "id": "auto-apply"}` and the confirm logs
`runs.run.auto_applied`; a refused `SendTaskSuccess` puts the token back for a
person. Changing the setting takes `admin`, turning it on also the step-up, and is
logged as `workspaces.workspace.auto_apply`. A held auto-apply run reports its
GitHub check `in_progress` rather than `action_required`.

`auto_apply_hold_destroys` (`auto-apply-hold-destroys` on `/api/v2`, not an HCP
attribute) is an opt-in guard on top, off by default. With it on, a destroy run, or a
plan that destroys any resource, waits for a person. A replacement counts as a destroy.
A run that asked for auto-apply itself, as `terraform apply -auto-approve` does, still
applies. Changing it takes `admin`, and turning it off also the step-up.

`allow_destroy_plan` (HCP's `allow-destroy-plan`, on by default) decides whether a
destroy run may be created. Off, `POST /runs` on both APIs refuses one, plan only
included, with a 422 `DESTROY_PLAN_NOT_ALLOWED`. It does not stop a normal plan that
destroys resources, nor a destroy run created before it was turned off. Changing it
takes `admin`, and turning it on also the step-up.

## Runner

A linux/arm64 image on Fargate, one task per phase, launched into the public subnets
of the runner VPC. `runner/README.md` covers the protocol in detail. In outline:

1. The runner signs an STS `GetCallerIdentity` with its task role and trades it at
   `POST /runs/{run_id}/runner-token` for the run token. A refused exchange fails the
   phase.
2. It fetches `GET /runs/{run_id}/bundle`, the only response in the API carrying
   decrypted variable values, which is why it is gated on the run token rather than on
   scopes. Its shape is `Bundle` in `runner/app/models.py`.
3. The bundle carries short-lived AWS sessions the runs domain vended: one for the
   workspace's run role, which the providers use, and one narrowed to the workspace's
   state prefix, which the S3 backend uses. A plan gets a read-only session and an
   apply gets the role as it is. The runner's own task role cannot assume a run role.
   The runner asks for fresh sessions before they expire.
4. It unpacks the configuration, writes the backend override and the variable files,
   and runs the engine as a separate user without the runner's tokens.
5. A plan is judged against any attached policy sets.
6. Output is redacted, streamed to the `<run_id>/<phase>` stream in the runner log
   group and uploaded. The result goes to `POST /runs/{run_id}/phase-result`, and the
   API completes the Step Functions task, since the runner holds no Step Functions
   permission.

A run's artifacts sit under `runs/<run_id>/` in the artifacts bucket, the prefix the
bucket's lifecycle rule expires. A plan and an apply keep separate logs.

## Run identity

Ids are a prefix plus a ULID, matching `^<prefix>-[0-9A-HJKMNP-TV-Z]{26}$`:
`ws-` for a workspace, `cv-` for a configuration version, `run-` for a run.

A run token is a `wpk_` key the runs domain mints when a runner task proves its identity, carrying
the `runner` scope, an expiry four hours out, and the run id as its subject. The
plaintext exists once, at mint time. It is not interchangeable with an agent key:
the guard checks the key verifies, carries the `runner` scope, and is bound to
the run in the path, so a token minted for one run cannot read another run's
bundle. Only the key hash is stored on the run row, and neither it nor the stored
confirmation task token is ever rendered to a caller.

## First run

`examples/first-run` is a configuration for proving staging end to end by hand: a
`random_pet` and an output, no AWS resources, no backend block. Its run role is
`terraform/example_run_role.tf`, created only when `var.example_workspace_id` holds
the workspace's `ws-` id. It trusts only the control plane's credential vending role,
with the workspace id as the external id, and holds no permissions. The steps, from
creating the workspace to confirming the apply, are in
`examples/first-run/README.md`.

VCS driven runs are proven in `WebbPulse/webbpulse-terraform-staging-e2e`, the
staging end-to-end test repository holding the same configuration and the upload
workflow. The staging GitHub App is installed there and not on this repository, and the staging
`first-run` workspace is bound to it.

## Pins

Python packages resolve through `backend/uv.lock` and `runner/uv.lock`, and npm
packages through `frontend/package-lock.json`. Platform modules are pinned to exact
versions from the control plane's own registry. Terraform is `>= 1.11`, and the
runner image pins its engine and OPA versions in `runner/versions.env`.
