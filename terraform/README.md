# terraform

One Terraform root for both environments of the WebbPulse Terraform control
plane. `var.environment` is `staging` or `production` and selects everything
else; resource names use the contract's slug, where `production` becomes `prod`.

## Commands

```bash
terraform fmt -recursive
terraform init -backend=false      # module and provider download, no state
terraform validate
```

Runs happen on the plane itself: workspace `ws-01M3KGVRSDRW9741ADKER2B7YG`
(`WebbPulse-Terraform-staging`) on branch `staging`, auto-apply on, and
`ws-01M3KGVX29VCFSR9NSPKB0ST6Q` (`WebbPulse-Terraform`) on `main`, applies held
for confirmation, working directory `terraform`. The runner writes the S3
backend and vends the run role, so a plain local `terraform plan` has no
backend or credentials.

If the plane cannot run its own fix, `ops/break-glass/break_glass.py` plans and
applies this root locally against the same state object (see Break-glass).

## Layout

| File | What it holds |
| --- | --- |
| `versions.tf` | Terraform and provider constraints |
| `providers.tf` | The default provider, `us_east_1` for the CloudFront cert, `dns` and `parent_dns` assume-role aliases |
| `variables.tf`, `locals.tf`, `data.tf` | Inputs, the derived names, the caller identity |
| `dynamodb.tf` | The tables: workspaces, runs, variables, config-versions, users, github, registry, and vcs-uploads, whose ingest records expire through TTL |
| `s3.tf` | The state bucket and the artifacts bucket, each with its own KMS key. The artifacts bucket sends EventBridge notifications and `ingest/` expires after 3 days. Published modules under `registry/modules/` never expire |
| `ecr.tf` | `webbpulse-terraform/{workspaces,runs,github,registry,runner}` |
| `lambda_domains.tf` | The `workspaces`, `runs`, `github` and `registry` functions, their roles and inline policies |
| `lambda_api.tf` | The zip `-api` function (Root A behind the Lambda Web Adapter) and the `-worker` function, on the shared `lambda-api` module, their roles and the app-owned managed policies they share, the deploy role's publish grant, and one disabled event source mapping per worker alias that mirrors the domain functions' mapping for the same source. No routes point at them yet |
| `apigateway.tf` | The HTTP API, the route keys and the JWT authorizer. The runner routes, the GitHub webhook route, the `/v1/modules/` and `/v1/providers/` registry protocol routes and `POST /v1/oauth/token` carry `authorization_type = "NONE"`, so neither the identity JWT nor the access gate applies; each verifies its own token in the function |
| `identity.tf`, `app_secrets.tf` | The identity platform module and the single JSON `app` secret |
| `vpc.tf`, `ecs.tf`, `runner_logs.tf` | The public-only VPC, the Fargate cluster and the two phase task definitions, the runner log group |
| `step_functions.tf`, `state_machines/run.asl.json` | The per-run state machine |
| `sqs.tf` | The run confirmations queue the state machine's task token is sent through |
| `vcs_ingest.tf` | The EventBridge rule on Object Created under `ingest/` in the artifacts bucket, and the queue it feeds the `runs` function as `config_ingested` messages |
| `registry.tf` | The module registry's ingest queue: the github function sends each semantic version tag push to it as a `module_tag` message and the `registry` function consumes it |
| `workspace_cleanup.tf` | The queue a workspace delete sends its run artifacts, config tarballs and state history purge to, consumed by the `runs` function as `workspace_cleanup` messages |
| `task_failures.tf` | The EventBridge rule on runner tasks that failed to start, and the queue it feeds so a run fails without waiting out its phase heartbeat |
| `frontend.tf`, `acm.tf`, `route53.tf` | The SPA distribution, whose `/.well-known/terraform.json` (emitted by the Vite build, `modules.v1` on the API host) is a public path past the access gate, the certificates, the staging child zone with its NS delegation, and the alias records |
| `access_gate.tf` | The email gate in front of the site and the API, on in both environments |
| `iam_github_actions.tf` | The deploy and CI OIDC roles |
| `monitoring.tf`, `management.tf` | The three aggregate alarms in production, budgets |
| `transaction_search.tf` | The shared `transaction-search` module: the X-Ray trace segment destination, the spans log resource policy and the indexing rule |
| `oidc_issuer.tf`, `oidc_issuer/handler.py` | The control plane's OIDC issuer on `oidc.<host>`: the RSA signing keys (one per `oidc_signing_key_generations` label, the last signs, the key policy denies `kms:Sign` to anyone but the runs function role), a zip Lambda serving `/.well-known/openid-configuration` and `/.well-known/jwks.json` from the public keys Terraform reads at deploy time (no AWS call per request, since Entra times out a JWKS fetch at about five seconds), its own anonymous HTTP API with no authorizer, never behind the access gate, its certificate and alias record |
| `example_run_role.tf` | The run role for the first end to end run, gated on `var.example_workspace_id` |
| `config.tf` | The operator-owned `/<prefix>/config` SSM parameter |
| `stripe_billing.tf` | The account's Stripe catalog, billing meters, webhook endpoint and customer portal on the shared `stripe-billing` module, behind `stripe_billing_enabled` (on in staging, test mode; refused in production until the account is activated). The stripe provider reads its restricted key from the SecureString `/<prefix>/stripe/terraform-api-key` with an ephemeral resource, and the webhook signing secret is written to `/<prefix>/stripe/webhook-signing-secret` |
| `stripe/` | Its own root and workspace (WebbPulse-Terraform-Stripe-staging) for the Stripe catalog, billing meters and customer portal on the shared `stripe-billing` module, so no other Terraform role needs the Stripe key (TF-330). The workspace never plans on a PR and its run role reads only `/<prefix>/stripe/terraform-api-key`, so review of `terraform/stripe` is the gate: a merge applies to Stripe. `env/staging.tfvars` imports the objects the main root created; production is refused until the account is activated |
| `env/*.tfvars` | Non-secret per environment config, including `identity_jwt_mode` (`gate` in both, required while the gate is on; production refuses `off`, and `gate` without the gate, at plan time), `access_gate` and `access_gate_users` |
| `outputs.tf` | Everything the workflows and the GitHub environment variables read |

## Hostnames

The contract names one hostname per environment. The API needs a custom domain
of its own, so the frontend takes `terraform.webbpulse.com` (staging
`staging.terraform.webbpulse.com`) and the API takes `api.` in front of it,
matching the Portfolio split.

## Bootstrap sequence

Lambda resolves an image tag during `CreateFunction`, so the two domain
functions cannot be created before their ECR repositories hold an image.
`var.bootstrap_image_tag` gates them: the empty string resolves the domain map
to empty, and everything downstream of the functions resolves to nothing with
it.

| Run | `bootstrap_image_tag` | What happens |
| --- | --- | --- |
| 1 | `""` (the default) | Everything but the two domain functions: the API with no integrations and no routes, the tables, buckets, VPC, cluster, state machine, gate and roles |
| between | n/a | Merge the backend to `staging`. `deploy-backend` builds and pushes `sha-<head sha>` for both domains and skips the Lambda deploy, because neither function exists yet |
| 2 | `sha-<head sha>` | The two functions, their integrations, routes and permissions, the runs SQS event source and the identity role policies |
| after | unchanged | `deploy-backend` owns the image. Each push deploys by digest through `UpdateFunctionCode` |

Set `bootstrap_image_tag` by hand as a workspace variable on the plane workspace,
not through the factory. It must be `sha-` followed by a full 40 character
commit sha, which is the tag the image build pushes.

In a fresh account every domain's repository is new, so run 2 also sets
`domain_image_tags` for `github` and `registry` to the same tag. Run 1 creates
no authorizer: the identity JWT authorizer needs routes, and there are none
until the functions exist.

The tag is read only when a function is created. It can expire out of ECR,
which keeps three tagged images, without affecting a running function, so
refresh it to a tag that still exists before any apply that recreates one.

### A domain added later

A domain added after an account is bootstrapped, today `github` and `registry`, is declared
with `own_image_tag = true`. Its ECR repository is new, so it holds no image and
`bootstrap_image_tag` cannot seed it. The domain stays out of the function map
until `var.domain_image_tags` names a tag for it.

| Run | `domain_image_tags` | What happens |
| --- | --- | --- |
| 1 | `{}` | The domain's ECR repository and table, and the deploy role's push grant on the repository |
| between | n/a | Merge the backend to `staging`. `deploy-backend` pushes `sha-<head sha>` to the new repository and skips the missing function |
| 2 | `{ github = "sha-<head sha>" }` | The function, its integration, routes, runtime policy and identity grant |

Set it as an HCL workspace variable. It is read only at create time, like
`bootstrap_image_tag`.

## GitHub App

Each environment has one operator owned GitHub App, created from the GitHub
settings page through the App manifest flow. The `github` function writes the
App's `GITHUB_*` keys into the `app` secret with a read, merge and compare and
swap, which is why that secret sets `json_preserve_unmanaged` and why the `github`
role alone holds `secretsmanager:PutSecretValue`,
`secretsmanager:UpdateSecretVersionStage` and `secretsmanager:DescribeSecret` on
it. Terraform declares none of those keys, so an apply never removes them. The App slug and id are stored in the
`github` table; `var.github_app_slug` is only the fallback passed as
`GITHUB_APP_SLUG`.

## Transaction Search

Both domain functions export OTLP spans, and X-Ray rejects the export with a 400
until the account's trace segment destination is `CloudWatchLogs`.
`transaction_search.tf` instantiates the shared `transaction-search` module,
which sets that destination, grants `xray.amazonaws.com` the `logs:PutLogEvents`
it needs on `aws/spans` and `/aws/application-signals/data`, and holds the
indexing rule at 1 percent.

X-Ray creates the reserved `aws/spans` log group itself on the first span it
writes, and Terraform cannot pre-create a name beginning with `aws/`. So an
account applies once with `adopt_spans_log_group` false, generates one span, then
sets the workspace variable true and applies again to adopt the group and hold it
at 7 day retention. The `import` block stays in this root module, because
Terraform allows `import` only there, and it targets the module's log group. Neither account has written a span yet, so both start false.

`/aws/application-signals/data` already exists in both accounts, so
`adopt_application_signals_log_group` defaults true and a second root `import`
adopts it at 30 day retention. The module's `span_sample_ratio` is 0.1 in every
environment, and its `otel_environment_variables` merge last into each domain
function's environment as `WEBBPULSE_OTEL_SAMPLE_RATIO`. A null ratio would drop
the variable and the functions would fall back to sampling everything.

## Staging profile

`var.staging_profile` is `none`, `reduced` or `full`. With `none` the staging
workspace refuses to plan. `reduced` skips the custom domains and the gate;
`full` adds both.

## Configuration

Non-secret per environment config lives in `env/<environment>.tfvars`, which
WebbPulse-Platform loads on every plan through the workspace's `TF_CLI_ARGS_plan`
(`-var-file`). A value there overrides a workspace variable of the same name, so
the image tags stay hand-set workspace variables and never go in the file.
Secrets live only in the `app` secret and are set with `webbpulse-config secret
set`. Private non-secret config lives in the SSM parameter `/<prefix>/config`,
which `config.tf` creates as `{}` and never writes again; set keys with
`webbpulse-config config set`.

## Variables set on the workspace

Everything else takes its default or comes from `env/<environment>.tfvars`.

| Variable | Value |
| --- | --- |
| `environment` | `staging` or `production` |
| `staging_profile` | `none`, `reduced` or `full` |
| `bootstrap_image_tag` | `""` on run 1, then `sha-<head sha>`; see the bootstrap sequence |
| `domain_image_tags` | `{}` until a later domain's first image is pushed, then `{ github = "sha-<head sha>" }`; see A domain added later |
| `runner_image_tag` | The runner image tag the task definitions point at. Unlike a Lambda image it is not ignored, so a revision follows it |
| `route53_zone_id`, `route53_write_role_arn` | The parent zone and the role that writes into it, both required when `staging_profile` is `full` |
| `staging_access_gate`, `staging_access_users` | Delivered to staging by the WebbPulse-Platform factory; merged with `access_gate` and `access_gate_users` from the tfvars |
| `lambda_api_enabled` | `false` until the backend deploy's zip job has run in the environment and seeded `lambda/webbpulse-terraform-api/bootstrap.zip`, then `true`; it creates `-api` and `-worker` from that object, which is read only at create time. The deploy job updates them from then on; until they exist it skips them |
| `lambda_api_consumers_enabled` | `false` until the cutover. `true` enables the worker's event source mappings, disables the domain functions' mappings for the same queues and runs stream in the same apply, and moves the identity users stream and its read grant to the `-api` function's `live` alias. Needs `lambda_api_enabled` and a deployed worker |
| `lambda_api_routes_enabled` | `false` until the route cutover. `true` moves every HTTP API route's target in place from its domain function to the `api` integration (the `-api` function's `live` alias) and turns on the lambda-api warm ping. Rollback is setting it back to `false`. Needs `lambda_api_enabled` and a deployed `-api` |
| `adopt_spans_log_group` | `false` until the first span is written, then `true`; see Transaction Search |
| `e2e_run_role_workspace_ids` | Staging only, in `env/staging.tfvars`: durable workspace ids the e2e run role trusts besides the suite's `e2e-` named workspaces |
| `example_workspace_id` | The `ws-` id of the example workspace. Non-empty creates the example run role for the first end to end run; empty, the default, creates nothing. See `examples/first-run/README.md` |

## Break-glass

The plane applies its own infrastructure, so a bad apply can take down the
thing that would apply the fix. `ops/break-glass/break_glass.py` runs this root
from a checkout against the plane's S3 state key for the workspace, with no
call to the plane's API or registry:

```bash
granted sso login   # WebbPulse-Terraform-*, WebbPulse-Management AdministratorAccess
python3 ops/break-glass/break_glass.py plan staging --engine-bin /path/to/terraform
python3 ops/break-glass/break_glass.py apply production --engine-bin /path/to/terraform
```

- The engine must be exactly the version in the state; the script refuses
  otherwise. Verify a downloaded binary against `runner/versions.env`'s key.
- State is read as `WebbPulse-Terraform-Production/AdministratorAccess`,
  providers run as the environment's AdministratorAccess profile, and the
  `dns`/`parent_dns` aliases as `WebbPulse-Management/AdministratorAccess`,
  because the Route 53 roles trust only the plane's run role.
- Variables come from the plane's variables table; a workspace with a
  sensitive variable is refused. Platform-modules come from GitHub at the
  newest v2 tag.
- `plan` uses `-lock=false` and writes nothing. `apply` takes the S3 lock,
  saves a plan and applies it only after `yes`. Expected noise: the zip
  Lambdas (`oidc_issuer`, the gate's `login`) show `source_code_hash` changes
  because the archive is rebuilt locally.
