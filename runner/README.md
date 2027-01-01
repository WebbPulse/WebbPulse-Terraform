# Runner

The Fargate task that executes one phase of one run. Step Functions starts it
with `runTask.waitForTaskToken`, it fetches everything it needs from the runs
domain, runs Terraform or OpenTofu, and posts the result back to that domain, which
completes the Step Functions task.

## Layout

| Path | Holds |
| --- | --- |
| `Dockerfile` | linux/arm64 image: pinned Terraform, OpenTofu and OPA, git, the uv installed `app` package |
| `versions.env` | the pinned engine and OPA versions, their per architecture SHA256 sums and the release key fingerprints |
| `app/main.py` | the `python -m app.main` entrypoint |
| `app/models.py` | the runner environment and the bundle the runs domain serves |
| `app/identity.py` | the signed proof of which task this is, traded for the run token |
| `app/api.py` | the calls to the runs domain and the presigned artifact transfers |
| `app/heartbeat.py` | the liveness beat sent every minute |
| `app/workspace.py` | config tarball unpack, the S3 backend override, the tfvars files |
| `app/credential_files.py`, `app/workload_identity.py` | the vended AWS sessions, and the Google and Azure identity tokens, as files the engine reads |
| `app/refresher.py` | replacing those files before they expire |
| `app/engine.py` | the engine subprocess, its environment, plan JSON and apply summary parsing |
| `app/isolation.py` | running the engine as its own unprivileged user |
| `app/install.py`, `app/engine_mirror.py` | installing the workspace's pinned engine version when the image bakes another, and keeping it in S3 |
| `app/provider_mirror.py`, `app/provider_release.py`, `app/provider_seed.py` | the S3 provider mirror, fetching a provider from its publisher, and filling the mirror ahead of time |
| `app/policies.py` | fetching attached policy sets and evaluating the plan against them with OPA |
| `app/diagnostics.py` | the error diagnostics of a failed phase |
| `app/logs.py` | redaction and the CloudWatch Logs sink |
| `app/live_log.py` | the growing copy of the log the control plane streams to the CLI |
| `pyrightconfig.json` | pyright settings, strict mode |
| `tests/` | pytest with moto, an httpx mock transport and a fake engine on PATH |

## Commands

```sh
uv sync                              # install, including the dev group
uv run ruff check app tests          # lint
uv run ruff format app tests         # format
uv run pyright                       # type check, strict
uv run pytest                        # tests

docker buildx build --platform linux/arm64 -t webbpulse-terraform-runner:local .
```

`pyrightconfig.json` runs strict, including `tests`.

## Protocol

The task definition supplies `RUNNER_LOG_GROUP` and the state machine's
container overrides supply `RUN_ID`, `WORKSPACE_ID`, `PHASE` (`plan` or
`apply`), `TASK_TOKEN` and `API_BASE_URL`. The run token is never passed in:
the runner signs an STS `GetCallerIdentity` with its task role, binding the run
id in the signed `x-webbpulse-run-id` header, and trades it at
`POST {API_BASE_URL}/api/v1/runs/{RUN_ID}/runner-token`. A refused exchange fails
the phase, and a `RUN_TOKEN` in the environment is ignored. The runner then:

1. `GET {API_BASE_URL}/api/v1/runs/{RUN_ID}/bundle` with the run token as
   bearer, validating the response as `Bundle` in `app/models.py`. It carries the
   engine and version, the configuration's URL, the plan options, the variables, the
   state backend, the vended credentials and any policy sets. The phase comes from
   `PHASE`, not from the bundle.
2. Downloads and unpacks the config tarball, refusing members that escape the
   unpack directory, then resolves `working_directory` under it. An absolute
   value, one climbing out with `..`, or one the configuration does not carry
   fails the task before the engine runs. Empty means the tarball root.
3. Writes the S3 backend override with `use_lockfile = true` and the terraform
   variables into the working directory, since neither is loaded from a parent.
   The variables go to two auto loaded files. Literal values go to
   `zz_webbpulse.auto.tfvars.json`, where JSON decoding makes every value what it
   says it is, so a value carrying quotes, braces or `${` cannot be reinterpreted.
   Values the workspace marked HCL go to `zz_webbpulse.auto.tfvars`, the native
   form, written as `key = (\n<value>\n)` so the engine parses each one and the
   value stays inside its own parenthesis, which the backend's write time check
   guarantees it cannot close. That is the only way a `list` or `map` typed input variable can be given a
   value: quoting `["a", "b"]` into the JSON file would hand a `list(string)`
   variable an eight character string instead. A key is in one file or the other,
   never both, so the two auto loaded files never contend.
4. Writes the two AWS sessions the bundle carries into files outside the
   configuration. The control plane vended both, and the runner's own task role can
   assume neither role. The providers read the workspace's run role through
   `AWS_PROFILE`, and the backend override names the `webbpulse-state` profile, whose
   session reaches only the workspace's state prefix. A run role in another account
   therefore still reads and writes the control plane's state bucket. Each profile is a
   `credential_process`, so when `app/refresher.py` fetches fresh sessions from
   `POST /runs/{RUN_ID}/credentials` during a long apply, the SDK picks them up. Only
   the profile name reaches the plan file and `.terraform`.
5. Runs the engine from the working directory: `init`, then
   `plan -out plan.tfplan -detailed-exitcode` plus `show -json`
   for the plan phase, with `-destroy` added when the bundle's `is_destroy` is
   set, or downloads `plan.tfplan` and runs `apply plan.tfplan` for the apply
   phase, which applies a destroy plan the same way. The engine prints its own
   `Plan:` summary, so the runner adds none. An apply reads its counts from the
   engine's closing `Apply complete!` or `Destroy complete!` line and then runs
   `output -json`, captured rather than logged.
   When the task definition names `PROVIDER_MIRROR_BUCKET`, every public
   provider the lock file selects whose `h1:` package hash the bucket holds is
   unpacked into a local filesystem mirror first, and `init` gets a
   `TF_CLI_CONFIG_FILE` that installs those providers from it and never from the
   registry. A locked public provider the bucket lacks is fetched from its
   publisher's release downloads instead, `releases.hashicorp.com` for the
   `hashicorp` namespace and the publisher's GitHub releases otherwise. It is
   used only when its archive matches one of the lock file's `zh:` hashes and its
   files match one of its `h1:` hashes. A HashiCorp archive must also be listed in
   a SHA256SUMS file carrying a good signature from the baked HashiCorp key.
   It is then kept in the bucket, and a fetch that fails leaves the provider to
   `init`. After a successful `init`, each locked public provider the engine
   left in its plugin cache is uploaded under its own hash. To fill a bucket
   ahead of time, run `python -m app.provider_seed --bucket <bucket>` with an
   operator SSO profile and `ENGINE_KEYRING_DIRECTORY` naming a directory that
   holds HashiCorp's key as `terraform.gpg`. Pass lock files as paths or as
   `--git <repository>@<ref>`. Seeding is idempotent. An `init` that fails
   on a registry or release host answering 5xx, or not at all, runs again after
   30 and 90 seconds, and a failure that outlasts that names the upstream outage.
   When the bundle carries `policy_sets`, the plan phase downloads and unpacks each
   one before the engine starts, refusing links, devices and members or a
   `policies_path` that leave the bundle. After the plan it evaluates every policy
   with the baked `opa`, as the engine user, with an empty environment and without
   `http.send`, `net.lookup_ip_addr` or `opa.runtime`. The input is the plan JSON,
   repeated under `plan` beside a `run` object. A query must answer with one list:
   empty passes, anything in it fails, and any other answer is an error that counts
   as a failure at the policy's level. The results go to the log and the
   `policy_results` artifact. A failed `hard-mandatory` policy fails the phase as
   `PolicyCheckFailed` and a failed `soft-mandatory` one as
   `PolicyOverrideRequired`. An `advisory` one changes nothing. A results
   upload that fails is a `PolicyCheckFailed` too, and the control plane refuses a
   successful plan whose results are missing, unreadable, incomplete or failing.
   Without `policy_sets` none of this runs.
6. Streams the engine's combined output line by line to the `<run_id>/<phase>`
   stream in `RUNNER_LOG_GROUP` and to stdout.
7. Uploads `plan.tfplan` and `plan.json` on a plan phase and the redacted log on
   both. An apply also uploads `outputs_json`, the applied outputs with every
   sensitive value set to null before it leaves the task. That upload is best
   effort: a failure is logged and the apply still succeeds. Each one is uploaded by first posting its exact byte count to
   `POST /runs/{RUN_ID}/artifact-uploads` as `{artifact, size_bytes}`, then
   PUTting the bytes to the returned `url` with the returned `headers` sent
   verbatim. The URL signs `Content-Type` and `Content-Length`, so a body of any
   other length is refused and nothing may be added to those headers. It then
   posts the outcome to `POST /runs/{RUN_ID}/phase-result`. The API completes the Step
   Functions task from that, since the runner holds no Step Functions permission.

From the moment it has its run token the runner also posts
`POST /runs/{RUN_ID}/heartbeat` every minute.

The engine comes from the bundle's `engine` field, `terraform` or `tofu`, and its
version from `engine_version`. An empty pin, or one equal to the release the image
bakes (read from `version -json`), runs the baked binary. Any other pin must be an
exact release such as `1.11.0`: the runner downloads that release's linux zip and
`SHA256SUMS` from `releases.hashicorp.com` or the OpenTofu GitHub releases,
verifies the SUMS file's detached signature (`.sig`, or `.gpgsig` for OpenTofu)
with `gpgv` against the publisher's release key baked into the image, requires the
signing primary key to be the fingerprint pinned in `app/install.py`, checks the
archive against the listed sum, unpacks it into the run's temporary directory and
runs it from there. A constraint, a missing release or signature, a signature from
any other key or a checksum mismatch fails the phase as `EngineInstallFailed`.

The image build fetches each release key from the publisher's own published
location (`https://www.hashicorp.com/.well-known/pgp-key.txt` and
`https://get.opentofu.org/opentofu.asc`), not from the download hosts, refuses it
unless it is exactly the key whose fingerprint `versions.env` pins, and bakes it
under `/usr/local/share/webbpulse-runner/keys` (`ENGINE_KEYRING_DIRECTORY`). A unit
test keeps the `versions.env` and `app/install.py` fingerprints equal.

## Logging

Every line passes through `app.logs.Redactor` before it reaches CloudWatch Logs,
stdout or the uploaded log artifact. The run token, the task token, the vended
credentials and every environment, terraform and HCL variable
value are registered as sensitive, and an HCL value's string and heredoc
literals are registered on their own too, since the engine can print a member
without the rest of the expression. The engine's environment is built without the
runner's own tokens and without the task role's container credentials, so a
provider that dumps its environment cannot leak them.
