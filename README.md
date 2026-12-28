# WebbPulse-Terraform

Serverless Terraform control plane for WebbPulse. Workspaces hold variables and
configuration versions; a run takes one configuration version through a plan and,
once confirmed, an apply, executed by a Fargate task that Step Functions drives
one phase at a time. The API is FastAPI behind a Lambda Web Adapter, one
container image per domain, with DynamoDB for records, S3 for state and
artifacts, and a React SPA in front. This file is the contract the four slices
share. `terraform/README.md` holds the bootstrap sequence and the workspace
variables, and the Standupless document "Terraform plane agent notes" (id
`01M4MERJW1XV5D79VDF213GY5V`, read through the standupless MCP `get_document`
tool) holds the design, runbooks and gotchas.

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

## Repository layout

| Path | Slice |
| --- | --- |
| `terraform/` | The single Terraform root for both environments |
| `backend/` | The FastAPI domains, one Lambda container image each |
| `frontend/` | The Vite React SPA on CloudFront and S3 |
| `runner/` | The Fargate task that executes one phase of one run |
| `examples/` | Configurations for driving the control plane by hand, starting with `first-run` |

Each slice carries its own README with its layout and commands.

## Storage

Two buckets, each with its own KMS key, both created by the platform
`s3-bucket` module.

| Bucket | Holds | Lifecycle |
| --- | --- | --- |
| `webbpulse-terraform-<slug>-state` | Workspace state at `workspaces/<workspace_id>/terraform.tfstate` | Noncurrent versions expire after 365 days, 10 kept |
| `webbpulse-terraform-<slug>-artifacts` | Config tarballs under `configs/`, plan artifacts and phase logs under `runs/`, VCS ingest tarballs under `ingest/` | `configs/` and `runs/` expire after `var.artifact_retention_days`, default 90; `ingest/` after three days |

The artifacts bucket allows CORS `PUT` from the frontend origin so a
configuration version uploads straight to S3 over a presigned URL. The runner
never holds bucket credentials: every artifact transfer is presigned.

State locking is Terraform's native S3 lockfile, which is why the engine floor is
1.11.

## DynamoDB

Six tables, prefixed `webbpulse-terraform-<slug>-`, with point in time recovery
on and deletion protection in production.

| Table | Key | Index |
| --- | --- | --- |
| `workspaces` | `workspace_id` | `by_name` on `name`, `by_vcs_repo` on `vcs_repo_key`, `by_vcs_repository_id` on `vcs_repository_id` |
| `runs` | `run_id` | `by_workspace` on `workspace_id`, range `created_at` |
| `variables` | `workspace_id`, range `key` | none |
| `config-versions` | `config_version_id` | `by_workspace` on `workspace_id`, range `created_at` |
| `users` | `id` | `email_lower-index` on `email_lower` |
| `vcs-uploads` | `upload_id` | none, TTL on `expires_at` |

The `runs` table also holds the concurrency semaphore as a single item with
`run_id` of `run-semaphore`, whose `holders` string set the state machine adds to
and removes from. `var.run_concurrency_cap`, default 25, is the size it is
condition checked against. It is an abuse limit, not a queue: 25 one vCPU runner
tasks sit under the 30 vCPU Fargate On-Demand quota in both accounts. Runs that
can apply on one workspace stay serial whatever the cap; plan only runs do not queue.

The `workspaces` domain owns `workspaces`, `variables`, `config-versions` and
`users`, and reads `runs`; the `runs` domain owns `runs` and `vcs-uploads` and
reads the other four. VCS ingest is described in `backend/README.md`. The identity module creates ten tables of its own beside these, for
credentials, refresh tokens, second factors and the rest, and `users` is the only
account row this control plane keeps.

## Backend

Every route is mounted under `/api/v1` and reached through the HTTP API. Every
product route is marked `require_identity_jwt`. A person arrives with a JWT the
gateway authorizer verified. An agent arrives with a `wpk_` API key, which the
gateway authorizer (the access gate, or the `lambda` mode REQUEST authorizer where
the gate is off) passes through by prefix, behind the gate's origin header or signed cookies, (`identity_jwt.api_key_prefixes`) and
`claims_or_api_key` verifies in process, reloading the owner on every request so a
disabled or demoted owner's keys lose their scopes at once. Both render as the same claims, so a
scope guard cannot tell them apart. The two runner routes carry no gateway
authorizer and are gated in the application on a run token bound to the run in
the path. API Gateway's native JWT authorizer refuses any non-JWT bearer, so
`native` mode cannot admit agent keys on product routes, which is why production
uses `lambda`.

| Route | Scope |
| --- | --- |
| `GET /workspaces` | `workspaces:read` |
| `POST /workspaces` | `workspaces:write` |
| `GET /workspaces/{workspace_id}` | `workspaces:read` |
| `PATCH /workspaces/{workspace_id}` | `workspaces:write` |
| `DELETE /workspaces/{workspace_id}` | `workspaces:write` |
| `GET /workspaces/{workspace_id}/variables` | `variables:read` |
| `GET /workspaces/{workspace_id}/variables/{key}` | `variables:read` |
| `PUT /workspaces/{workspace_id}/variables/{key}` | `variables:write` |
| `DELETE /workspaces/{workspace_id}/variables/{key}` | `variables:write` |
| `POST /workspaces/{workspace_id}/config-versions` | `configs:write` |
| `GET /workspaces/{workspace_id}/config-versions` | `configs:read` |
| `GET /workspaces/{workspace_id}/config-versions/{config_version_id}` | `configs:read` |
| `POST /api-keys` | signed-in person |
| `GET /api-keys` | authenticated |
| `DELETE /api-keys/{key_id}` | authenticated |
| `POST /runs` | `runs:write` |
| `GET /runs` | `runs:read` |
| `GET /runs/{run_id}` | `runs:read` |
| `POST /runs/{run_id}/confirm` | `runs:apply` |
| `POST /runs/{run_id}/cancel` | `runs:write` |
| `POST /runs/{run_id}/discard` | `runs:write` |
| `GET /runs/{run_id}/logs` | `runs:read` |
| `GET /runs/{run_id}/bundle` | run token |
| `POST /runs/{run_id}/phase-result` | run token |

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
retry. Config versions are left to the artifacts bucket lifecycle. The identity routes under `/api/auth` come from the
shared identity module and are served by the `workspaces` function.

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

The confirmations queue consumer is mounted outside `/api/v1`, on the Lambda Web
Adapter's pass-through path, so the HTTP API never routes it.

### Identity

`/api/auth` is the shared `webbpulse.identity` package's own router, mounted by
the `workspaces` function with no prefix because it already carries the issuer's
path. The glue lives in `backend/app/common/identity/`, is imported only when
`IDENTITY_ISSUER` is set, and reads the identity module's ten tables plus the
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
`run_id`, `workspace_id`, `plan_only` and `run_token`. Every state writes
`ResultPath` as `null` or into its own key and none sets `OutputPath`, so the
input survives to the apply task, which is what lets both container overrides
read `RUN_TOKEN` from `$.run_token`. The execution input is the only place the
token plaintext is written; the state machine runs with `include_execution_data`
off, so it never reaches the execution log. The states in order:

1. `AcquireSemaphore` adds the run to the `holders` set, condition checked
   against the cap, retrying every 15 seconds up to 240 times.
2. `Plan` runs the plan task definition with `runTask.waitForTaskToken`, timing
   out at `var.plan_timeout_seconds`, default 1800, with a heartbeat of
   `var.task_heartbeat_seconds`, default 1800. The runner sends no heartbeats, so
   the heartbeat is the budget for the task to start and finish.
3. `PlanOutcome` chooses: a plan only run, or one whose add, change and destroy
   counts are all zero, goes straight to `MarkPlannedAndFinished`; anything else
   goes to `AwaitConfirmation`.
4. `AwaitConfirmation` uses `sqs:sendMessage.waitForTaskToken` to put a
   `run_confirmation_requested` message carrying the run id and the task token on
   the confirmations queue, timing out at `var.confirmation_timeout_seconds`,
   which defaults to null and lets the environment decide: 86400 in production,
   7200 in staging.
5. `Apply` runs the apply task definition the same way, timing out at
   `var.apply_timeout_seconds`, default 7200.
6. `MarkApplied` or `MarkPlannedAndFinished` then `ReleaseSemaphore`; any failure
   catches to `MarkErrored` then `ReleaseSemaphoreAfterFailure` then `Failed`. A
   failure before the semaphore was taken goes to `MarkErroredWithoutSemaphore`.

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

A linux/arm64 image on Fargate, one task per phase, launched into the public
subnets of the runner VPC. The task definition supplies `TF_IN_AUTOMATION`,
`ENVIRONMENT`, `AWS_REGION_NAME`, `PHASE` and `RUNNER_LOG_GROUP`; the state
machine's container overrides add `RUN_ID`, `WORKSPACE_ID`, `PHASE`,
`TASK_TOKEN` and `API_BASE_URL`. `RunnerEnv` requires `RUN_ID`, `PHASE`,
`TASK_TOKEN`, `API_BASE_URL` and `RUNNER_LOG_GROUP`. The run token comes only from
the runner token exchange; a failed exchange fails the phase.

The runner fetches `GET /api/v1/runs/{run_id}/bundle` with the run token as
bearer. The bundle is the only response in the API carrying decrypted variable
values, which is why it is gated on the run token rather than on scopes. Its
shape is `Bundle` in `runner/app/models.py`, which the backend serves exactly:

| Field | Holds |
| --- | --- |
| `run_id`, `workspace_id` | The run and its workspace |
| `phase` | Derived from the run's status, never taken from the caller |
| `plan_only` | Whether the run stops after the plan |
| `is_destroy` | Whether the plan phase runs `plan -destroy`; the apply applies the saved plan either way |
| `engine`, `engine_version` | `terraform` or `tofu`, and the pinned version |
| `working_directory` | Directory within the configuration to run the engine from, empty for the root |
| `config_url` | Presigned GET for the config tarball |
| `backend` | `bucket`, `key`, `region`, `kms_key_id`, the last holding the key ARN |
| `run_role` | `role_arn`, `external_id` (the workspace id), `session_policy`, `duration_seconds` |
| `terraform_variables`, `environment_variables` | Decrypted values |
| `artifacts` | `plan_put_url`, `plan_json_put_url`, `plan_get_url`, `log_put_url` |

The session policy is read only for a plan and unrestricted for an apply. The
runner models the nested objects, `engine_version`, `working_directory` and
`is_destroy`, and ignores `phase` and `plan_only`, which state what the API
served rather than instructing it: the runner takes its phase from `PHASE`.

Presigned URLs live for one hour and all four objects sit under `runs/<run_id>/`
in the artifacts bucket, which is the prefix the bucket's lifecycle rule expires.
The log key is `runs/<run_id>/<phase>.log`, so a plan and an apply keep separate
transcripts. The runner unpacks the tarball refusing members
that escape the unpack directory, resolves `working_directory` under it, refusing
one that is absolute, climbs out or is not in the configuration, writes the S3
backend override and an auto loaded tfvars file there, assumes the run role with
the workspace id as the external id and the phase session policy, and exports
only those credentials to the engine.
It streams the engine's output to the `<run_id>/<phase>` stream in the runner log
group, uploads the plan artifacts and the log over the presigned URLs, posts
`POST /runs/{run_id}/phase-result`, then sends task success with the exit code
and the change counts or task failure. The plan runs under `-detailed-exitcode`,
so the engine exits 2 when it found changes; the runner reports 0 for a
successful plan either way and the change counts alone say whether there were
changes. Every line passes through the redactor
first, and the engine's environment is built without the runner's own tokens.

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

`examples/first-run` is the configuration the first end to end staging run uses:
a `random_pet` and an output, no AWS resources, no backend block. Its run role is
`terraform/example_run_role.tf`, created only when `var.example_workspace_id`
holds the workspace's `ws-` id, trusted by both runner task roles with the
workspace id as the external id, and allowed nothing but that workspace's state
object, its lock, the state bucket listing and the state KMS key. The steps, from
creating the workspace to confirming the apply, are in
`examples/first-run/README.md`.

VCS driven runs are proven in `WebbPulse/webbpulse-terraform-staging-e2e`, the
staging end-to-end test repository holding the same configuration and the upload
workflow. The staging GitHub App is installed there and not on this repository, and the staging
`first-run` workspace is bound to it.

## Pins

`webbpulse` and `@webbpulse/*` float to the newest release at build time rather
than being pinned. The backend's floor is `webbpulse>=0.42.0`; the frontend takes
`>=0.13.0 <1` for each `@webbpulse/*` package. Platform modules are `~> 2.33` from
the plane's registry, with a higher floor on a module that needs a later release
(`http-api` and `staging-access-gate` take `~> 2.43` for the access log identity
fields). Terraform is `>= 1.11`, and the runner
image pins its own engine versions in `runner/versions.env`.
