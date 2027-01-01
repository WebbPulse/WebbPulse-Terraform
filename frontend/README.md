# Frontend

React 19 and TypeScript on Vite, styled with Tailwind CSS. The operator surface
for the control plane: workspaces, projects, runs, the registry and settings.

## Routes

`src/App.tsx` declares them, and `src/pages/workspaceRoutes.tsx` the ones inside a
workspace.

| Path                       | What it is                                                                        |
| -------------------------- | --------------------------------------------------------------------------------- |
| `/sign-in`                 | Sign-in, for guests only                                                          |
| `/terms`, `/privacy`       | The legal pages, open to everyone                                                 |
| `/oauth/authorize`         | The consent page `terraform login` opens                                          |
| `/workspaces`              | The workspaces list, with the create form at `/workspaces/new`                    |
| `/workspaces/:workspaceId` | Overview, runs, configuration versions, variables and settings, each its own page |
| `/projects`                | Projects, and one project at `/projects/:projectId`                               |
| `/runs`                    | Every run in the environment                                                      |
| `/runs/:runId`             | State, the plan, the log tail, actions                                            |
| `/registry`                | Modules and providers, and the forms that connect a repository                    |
| `/settings/...`            | API keys, security, the audit log and the GitHub App                              |

## Getting started

Prerequisites: Node 22, npm, and an AWS login to the WebbPulse Identity Center
for the shared packages.

```bash
npm install       # log npm in to CodeArtifact first, below
npm run dev:local # :5173, proxies /api to localhost:8000
```

### Shared packages from CodeArtifact

The `@webbpulse/*` packages in `package.json` are published to CodeArtifact rather than
the public registry, and `package-lock.json` fixes the version each build installs.
`frontend/.npmrc` points the `@webbpulse` scope at that repository but
deliberately holds no token. Before your first install, log npm in for 12 hours:

```bash
aws codeartifact login --tool npm --domain webbpulse --domain-owner 432410731887 \
  --repository npm --namespace webbpulse --region us-west-2 \
  --profile WebbPulse-Artifacts/AgentToolkit >/dev/null 2>&1
```

That appends the token to `~/.npmrc`, leaving the checked-in `frontend/.npmrc`
untouched. Re-run it when an install starts returning 401. A `ReadOnlyAccess`
profile is not enough: the AWS managed policy omits `sts:GetServiceBearerToken`,
which `codeartifact login` requires. CI obtains its token over OIDC.

## Scripts

| Command                          | What it does                                                     |
| -------------------------------- | ---------------------------------------------------------------- |
| `npm run dev:local`              | Dev server on :5173, proxying `/api` to localhost:8000           |
| `npm run dev:remote-api`         | Dev server against `https://api.staging.terraform.webbpulse.com` |
| `npm run build`                  | `tsc -b` then a Vite production build                            |
| `npm run api:generate`           | Regenerate `src/api/openapi.json` and `src/api/schema.d.ts`      |
| `npm run lint`, `lint:fix`       | ESLint                                                           |
| `npm run format`, `format:check` | Prettier                                                         |
| `npm run test`                   | Vitest in watch mode                                             |
| `npm run test:run`               | Vitest once. CI appends `-- --coverage`                          |
| `npm run preview`                | Serve the built bundle                                           |

There is no `npm run dev`. Use `dev:local`.

## Configuration

The bundle's configuration comes from the deploy workflow's build step only.
There is no `.env` file.

| Variable            | Meaning                                                                                                                               |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| `VITE_API_BASE_URL` | API base. Defaults to `https://api.terraform.webbpulse.com/api/v1` in a production build and `http://localhost:8000/api/v1` otherwise |

In local dev Vite proxies `/api/*` to `http://localhost:8000`, so it does not need
setting.

## Auth

Auth is `AuthClient` from `@webbpulse/auth`: an in-memory access token, an
httpOnly refresh cookie and one retry on a 401. `App.tsx` hands `AuthProvider`
the client `TerraformApi` itself refreshes through, so the guards and the API
share one session rather than two tokens.

`RequireAuth` holds a route back on `isLoading`, which is true only until the
session settles once, and redirects on `!isAuthenticated`. `RequireGuest` waits
on `isBusy` as well, so a sign-in form mid-request is not unmounted and an MFA
challenge is not lost with it.

## API layer

`src/api/` is the whole surface. Its main files:

| File              | What it holds                                                   |
| ----------------- | --------------------------------------------------------------- |
| `openapi.json`    | The backend's OpenAPI document, generated. Do not edit          |
| `schema.d.ts`     | Types generated from that document. Do not edit                 |
| `types.ts`        | The contract types, each an alias into `schema.d.ts`            |
| `runStates.ts`    | Which actions each run state allows, and how it is badged       |
| `runRoleSetup.ts` | The trust policy, the role snippets and the connection state    |
| `client.ts`       | `TerraformApi`, one method per route, plus the presigned upload |

`TerraformApi` wraps `@webbpulse/api-client`, which rejects on a non-2xx, so the
pages read failures off `usePolledQuery` and `useMutationWithRefetch` rather
than an envelope. `uploadConfigTarball` is deliberately a bare `fetch`: the URL
is presigned for S3, so the request must carry neither the API's auth header nor
its cookies.

Sensitive variable values are write-only. The API never returns them, so editing
one starts with an empty box and a save re-enters the value.

### Workspace setup

A workspace is created from its name alone. The run role comes afterwards, on
the workspace page, which leads with a three step checklist until the first
plan has run: connect an AWS account, upload a configuration, run a plan. Each
workspace response carries `run_role_setup`, the role name, the principal to
trust and the external id, and the connect step renders the trust policy
and a Terraform, CloudFormation and AWS CLI snippet from those values. Saving
the role ARN is a `PATCH` of `run_role_arn`, which is all a run needs, so the
connect step is done and run starts are enabled once an ARN is saved. The run
role panel reads `GET
/workspaces/{id}/run-role/check`, which answers `connected`, `failed` or
`unverified` from the AssumeRole outcome of the newest run, and
its Check connection button posts the same route to record the answer as
`run_role_checked_at` and `run_role_account_id` for the workspace list. A
saved role no run has proven reads as Not verified, and the first plan only
run is the check. A `409` carrying `RUN_ROLE_MISSING` renders the missing role
sentence.

AWS quick setup on a workspace that already has a role stages the new one as
`pending_run_role_arn` instead of replacing it, so an unfinished stack never
breaks a working workspace. The panel shows the staged role with its own
verdict from the check's `pending` block, a Start verification run button that
creates a plan only run with `run_role_check: true`, which assumes the staged
role, and Discard the new role, a `PATCH` of `pending_run_role_arn: null`. The
workspace frame posts `run-role/check` once the staged role reads connected,
and that recording check makes it the workspace's `run_role_arn`.

`RunRoleSetup` and `RunRoleCheck` are aliases into `schema.d.ts` like every
other contract type, so `runRoleSetup.ts` holds only the trust policy, the
snippets and the connection predicates. The generated `Workspace` leaves the
run role fields optional, so code that reads one coalesces an absent value to
null rather than comparing against `null` alone.

### Regenerating the types

`openapi.json` and `schema.d.ts` are generated, never hand-edited. `types.ts`
holds only aliases into them, so a backend schema change becomes a type error
here rather than a runtime surprise.

```bash
npm run api:generate
```

That builds every domain through the backend's own composition, writes the
merged document to `src/api/openapi.json` with each path under the gateway
prefix the frontend calls, then runs `openapi-typescript` over it to produce
`src/api/schema.d.ts`. It needs the backend's `uv` environment, so run
`uv sync` in `backend/` first if you have not already. Nothing reaches AWS: the
export uses the same fake table names and in-process identity signer the test
suite does.

Commit both files with the change that moved them. The `api-contract` CI job
regenerates and fails on any diff, so a backend schema change that skips this
step is caught on the pull request rather than in the browser.

`--default-non-nullable=false` is deliberate. Without it every field carrying a
Pydantic default is emitted as required, which would make an omitted
`description` a type error while still letting a genuinely required field like
`run_role_arn` slip through as satisfied.

## Structure

```
src/
├── api/            types, run state gating, the run role setup, the typed client
├── components/     guards, the app shell, the primitives, the badge, the log viewer
├── pages/          one file per page, with the larger areas in folders
│   ├── workspace/  a workspace's pages, the setup checklist and the connect panel
│   ├── registry/   modules and providers
│   ├── settings/   API keys, security, audit and the GitHub App
│   └── legal/      terms and privacy
├── styles/         the Tailwind theme: the surface and brand scales, and the
│                   semantic tokens (bg, panel, line, text, accent) built on them
├── theme/          the dark and light preference and its toggle
└── test-helpers/   fixtures, the fetch double, the api mock, render helpers
```

## UI

The app opens in the dark theme; a person can switch to light, and the choice is
kept in the browser (`src/theme/`). `styles/globals.css` defines semantic tokens
(`bg`, `panel`, `raised`, `line`, `text`, `text-muted`, `text-faint`, `accent`)
with a value per theme, and every component uses those rather than raw colours.
`components/` holds the shell (`Layout`, a left rail with the
sections and the session) and the primitives every page is built from:
`PageHeader`, `Tabs`, `Table`, `Field` with `INPUT_CLASS`, `EmptyState`,
`Button`, `Dialog`, `SegmentedControl`, `CodeBlock` and `CopyButton`. Lists
render one of three shapes: a spinner with a sentence while loading, an
`EmptyState` when empty, and the table otherwise, with `ErrorNotice` above any
of them when the read failed.

## Tests

Vitest with Testing Library and jsdom. Mocks are hand-rolled rather than MSW:
`test-helpers/mockFetch.ts` serves a route table keyed by method and path, which
is smaller than a service worker and can assert on the exact request the client
built. `test-helpers/apiMock.ts` is the typed stand-in the page tests swap in
for the module level `api`.
