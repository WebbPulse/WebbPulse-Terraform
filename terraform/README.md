# terraform

One Terraform root for both environments of the WebbPulse Terraform control
plane, and a second one in `stripe/` for the Stripe catalog. `var.environment`
is `staging` or `production` and selects everything else; resource names use the contract's slug, where `production` becomes `prod`.

## Commands

```bash
terraform fmt -recursive
terraform init -backend=false      # module and provider download, no state
terraform validate
```

Runs happen on the plane itself: workspace `ws-01M3KGVRSDRW9741ADKER2B7YG`
(`WebbPulse-Terraform-staging`) on branch `staging`, auto-apply on, and
`ws-01M3KGVX29VCFSR9NSPKB0ST6Q` (`WebbPulse-Terraform`) on `main`, auto-apply
on, both with working directory `terraform`. The production plane runs both. It
supplies the S3 backend and the credentials, so a plain local `terraform plan` has no
backend or credentials.

If the plane cannot run its own fix, `ops/break-glass/break_glass.py` plans and
applies this root locally against the same state object (see Break-glass).

## Layout

| File | What it holds |
| --- | --- |
| `versions.tf` | Terraform and provider constraints |
| `providers.tf` | The default provider, `us_east_1` for the CloudFront cert, `dns` and `parent_dns` assume-role aliases |
| `variables.tf`, `locals.tf`, `data.tf` | Inputs, the derived names, the caller identity |
| `dynamodb.tf` | The product tables. The root README lists them with their keys |
| `s3.tf` | The state, artifacts and provider mirror buckets. The artifacts bucket sends EventBridge notifications and `ingest/` expires after 3 days. Published modules under `registry/modules/` never expire |
| `ecr.tf` | `webbpulse-terraform/{workspaces,runs,github,registry,runner}`. Only `runner` is still pushed; the four domain repositories keep the retired functions' last images (PLAT-688) |
| `app_runtime.tf` | The app's tables, queue and stream sources, per-domain grants and environment that the `-api` and `-worker` functions share. It also keeps the retired domain functions' log groups (PLAT-688) |
| `lambda_api.tf` | The zip `-api` function (Root A behind the Lambda Web Adapter) and the `-worker` function, on the shared `lambda-api` module, their roles and the app-owned managed policies they share, the deploy role's publish grant, and one event source mapping per worker alias. Every HTTP route targets `-api` |
| `apigateway.tf` | The HTTP API, the route keys and the JWT authorizer. The runner routes, the GitHub webhook route, the `/v1/modules/` and `/v1/providers/` registry protocol routes and `POST /v1/oauth/token` carry `authorization_type = "NONE"`, so neither the identity JWT nor the access gate applies; each verifies its own token in the function |
| `identity.tf`, `app_secrets.tf` | The identity platform module and the single JSON `app` secret |
| `run_credentials.tf`, `run_role_boundary.tf` | The vending role, the only principal that may assume a workspace's run role, the state role, and the permissions boundary on run roles in the plane's own account |
| `platform_roles.tf` | The run roles WebbPulse-Platform publishes, which the vending role may also assume |
| `aws_connect.tf` | What AWS quick setup, the connect flow's CloudFormation stack, needs |
| `vpc.tf`, `ecs.tf`, `runner_logs.tf` | The public-only VPC, the Fargate cluster and the two phase task definitions, the runner log group |
| `step_functions.tf`, `state_machines/run.asl.json` | The per-run state machine |
| `sqs.tf` | The run confirmations queue the state machine's task token is sent through |
| `github_webhooks.tf`, `vcs_reconcile.tf` | The GitHub webhook queue, and the scheduled sweep that starts stuck runs and reports missed GitHub statuses |
| `vcs_ingest.tf` | The EventBridge rule on Object Created under `ingest/` in the artifacts bucket, and the queue it feeds the worker as `config_ingested` messages |
| `registry.tf` | The module registry's ingest queue: each semantic version tag push goes to it as a `module_tag` message, which the worker consumes |
| `workspace_cleanup.tf` | The queue a workspace delete sends its run artifacts, config tarballs and state history purge to, consumed by the worker as `workspace_cleanup` messages |
| `task_failures.tf` | The EventBridge rule on runner tasks that failed to start, and the queue it feeds so a run fails without waiting out its phase heartbeat |
| `provider_signing.tf`, `provider_acceptance.tf` | The key and the roles the terraform-provider-webbpulse release and acceptance tests use |
| `frontend.tf`, `acm.tf`, `route53.tf` | The SPA distribution, whose `/.well-known/terraform.json` (emitted by the Vite build, naming the login, registry and API services on the API host) is a public path past the access gate, the certificates, the staging child zone with its NS delegation, and the alias records |
| `access_gate.tf` | The email gate in front of the site and the API, on in both environments |
| `iam_github_actions.tf` | The deploy and CI OIDC roles |
| `monitoring.tf`, `management.tf` | The aggregate alarms in production, budgets |
| `stuck_runs.tf`, `security_alerts.tf` | Production only: the alarm on runs stuck pending, and email alerts on sensitive audit events |
| `transaction_search.tf` | The shared `transaction-search` module: the X-Ray trace segment destination, the spans log resource policy and the indexing rule |
| `oidc_issuer.tf`, `oidc_issuer/handler.py` | The control plane's OIDC issuer on `oidc.<host>`: the RSA signing keys (one per `oidc_signing_key_generations` label, the last signs, the key policy limits who may call `kms:Sign`), a zip Lambda serving `/.well-known/openid-configuration` and `/.well-known/jwks.json` from the public keys Terraform reads at deploy time (no AWS call per request, since Entra times out a JWKS fetch at about five seconds), its own anonymous HTTP API with no authorizer, never behind the access gate, its certificate and alias record |
| `example_run_role.tf` | The run role for the first end to end run, gated on `var.example_workspace_id` |
| `e2e_run_role.tf`, `e2e_quick_setup.tf`, `e2e_notification_receiver.tf` | Staging only: what the end-to-end suite runs against |
| `config.tf` | The operator-owned `/<prefix>/config` SSM parameter |
| `stripe_billing.tf` | `removed` blocks only: the Stripe catalog moved to `stripe/` (TF-330), and this root no longer declares the stripe provider or reads its key |
| `stripe/` | Its own root and workspace (WebbPulse-Terraform-Stripe-staging) for the Stripe catalog, billing meters and customer portal on the shared `stripe-billing` module, so no other Terraform role needs the Stripe key (TF-330). The workspace never plans on a PR and its run role reads only `/<prefix>/stripe/terraform-api-key`, so review of `terraform/stripe` is the gate: a merge applies to Stripe. `env/staging.tfvars` imports the objects the main root created; production is refused until the account is activated |
| `env/*.tfvars` | Non-secret per environment config, including `identity_jwt_mode` (`gate` in both, required while the gate is on; production refuses `off`, and `gate` without the gate, at plan time), `access_gate` and `access_gate_users` |
| `outputs.tf` | Everything the workflows and the GitHub environment variables read |

## Hostnames

The contract names one hostname per environment. The API needs a custom domain
of its own, so the frontend takes `terraform.webbpulse.com` (staging
`staging.terraform.webbpulse.com`) and the API takes `api.` in front of it,
matching the Portfolio split.

## Bootstrap sequence

A fresh account takes two applies, because `-api` and `-worker` are created from
`lambda/webbpulse-terraform-api/bootstrap.zip`, which the backend deploy's zip job
seeds.

| Run | Variables | What happens |
| --- | --- | --- |
| 1 | `lambda_api_enabled = false` (the default) | Everything but the functions: the API with no integrations and no routes, the tables, buckets, VPC, cluster, state machine, gate and roles |
| between | n/a | Merge the backend to `staging`. The zip job seeds the bootstrap object and skips the deploy, because neither function exists yet |
| 2 | `lambda_api_enabled`, `lambda_api_consumers_enabled` and `lambda_api_routes_enabled` true | The functions, the api integration, every route, the event source mappings, the identity users stream and the identity role policies |
| after | unchanged | The zip job owns the code and moves the aliases |

Run 1 creates no authorizer: the identity JWT authorizer needs routes, and there
are none until the functions exist.

## GitHub App

Each environment has one operator owned GitHub App, created from the GitHub
settings page through the App manifest flow. The `-api` function writes the
App's `GITHUB_*` keys into the `app` secret with a read, merge and compare and
swap, which is why that secret sets `json_preserve_unmanaged` and why the app's
shared domains policy holds `secretsmanager:PutSecretValue`,
`secretsmanager:UpdateSecretVersionStage` and `secretsmanager:DescribeSecret` on
it. Terraform declares none of those keys, so an apply never removes them. The App slug and id are stored in the
`github` table; `var.github_app_slug` is only the fallback passed as
`GITHUB_APP_SLUG`.

## Transaction Search

The `-api` and `-worker` functions export OTLP spans, and X-Ray rejects the export with a 400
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
Terraform allows `import` only there, and it targets the module's log group. It defaults to false.

`/aws/application-signals/data` already exists in both accounts, so
`adopt_application_signals_log_group` defaults true and a second root `import`
adopts it at 30 day retention. The module's `span_sample_ratio` is 0.1 in every
environment, and its `otel_environment_variables` merge last into each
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
| `runner_image_tag` | The runner image tag the task definitions point at. Unlike a Lambda image it is not ignored, so a revision follows it |
| `route53_zone_id`, `route53_write_role_arn` | The parent zone and the role that writes into it, both required when `staging_profile` is `full` |
| `staging_access_gate`, `staging_access_users` | Delivered to staging by the WebbPulse-Platform factory; merged with `access_gate` and `access_gate_users` from the tfvars |
| `lambda_api_enabled` | `false` until the backend deploy's zip job has run in the environment and seeded `lambda/webbpulse-terraform-api/bootstrap.zip`, then `true`; it creates `-api` and `-worker` from that object, which is read only at create time. The deploy job updates them from then on; until they exist it skips them |
| `lambda_api_consumers_enabled` | `false` on run 1, then `true`. `true` enables the worker's event source mappings and maps the identity users stream, with its read grant, to the `-api` function's `live` alias. Needs `lambda_api_enabled` and a deployed worker |
| `lambda_api_routes_enabled` | `false` on run 1, then `true`. `true` declares the `api` integration (the `-api` function's `live` alias) and every HTTP API route on it, the identity JWT authorizer, and the lambda-api warm ping. Needs `lambda_api_enabled` and a deployed `-api` |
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
