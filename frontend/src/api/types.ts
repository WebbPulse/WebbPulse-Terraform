/**
 * Contract types for the WebbPulse Terraform control plane API.
 *
 * Every type here is an alias into `schema.d.ts`, which `npm run api:generate`
 * derives from the backend's own OpenAPI document. Nothing in this file is
 * hand-written, so a backend schema change lands here as a type error rather
 * than as a runtime surprise. See frontend/README.md to regenerate.
 */

import type { components, paths } from './schema';

type Schemas = components['schemas'];

/**
 * The engine a workspace plans and applies with.
 *
 * `NonNullable` because the property is optional on the wire, carrying a
 * default the backend fills in, while this names the value itself. A form's
 * engine state is always one of the two.
 */
export type Engine = NonNullable<Schemas['Workspace']['engine']>;

/** A workspace as the API returns it. */
export type Workspace = Schemas['Workspace'];

/** The body that creates a workspace. */
export type WorkspaceCreate = Schemas['WorkspaceCreate'];

/**
 * What a workspace hands a person so they can create its run role.
 *
 * `principal_arns` names every runner task role, one per phase. A trust policy
 * naming only the plan role passes a plan only run and then fails at apply, so
 * the snippets name them all.
 */
export type RunRoleSetup = Schemas['RunRoleSetup'];

/**
 * Whether the runner can assume a workspace's run role, from its own record.
 *
 * The API never calls STS. `status` is `connected` or `failed` from the newest
 * run on the current ARN that reached the runner's AssumeRole, and
 * `unverified` while no run has, so a plan only run is the check.
 */
export type RunRoleCheck = Schemas['RunRoleCheck'];

/**
 * The verdict on a staged role, which runs do not use until it connects.
 *
 * A verification run assumes the staged role, and the recording check then
 * makes it the workspace's run role.
 */
export type PendingRunRoleCheck = Schemas['PendingRunRoleCheck'];

/**
 * The body that starts AWS quick setup: the managed policy, and optionally an account.
 *
 * Without an account the stack reports its own account back, so the SPA sends none.
 */
export type RunRoleQuickSetupCreate = Schemas['RunRoleQuickSetupCreate'];

/** The managed policy choices quick setup offers. */
export type RunRolePermissions = NonNullable<
  RunRoleQuickSetupCreate['permissions']
>;

/**
 * What quick setup answers: the AWS CloudFormation link and, when an account was given, the saved role ARN.
 *
 * The link carries a presigned template URL, so it lasts `expires_in` seconds.
 */
export type RunRoleQuickSetup = Schemas['RunRoleQuickSetup'];

/**
 * What the last Quick setup link and its stack reported: waiting for the stack,
 * connected to an account, expired unused, or disconnected by a stack delete.
 */
export type AwsConnection = Schemas['AwsConnection'];

/**
 * The body that edits a workspace. Every field is optional.
 *
 * The name is absent because the backend's update model omits it: a rename
 * would break both the state key, which is derived from the workspace id, and
 * the uniqueness claim on the name.
 */
export type WorkspaceUpdate = Schemas['WorkspaceUpdate'];

/** A scope a workspace may grant the API key each of its runs receives. */
export type RunApiTokenScope = NonNullable<
  WorkspaceUpdate['run_api_token_scopes']
>[number];

/** Every workspace, newest last by id. */
export type WorkspaceList = Schemas['WorkspaceList'];

/** A workspace as the list returns it, with its newest run and latest change. */
export type WorkspaceListItem = Schemas['WorkspaceListItem'];

/** The newest run on a workspace, as the workspace list carries it. */
export type LatestRun = Schemas['LatestRun'];

/** Whether a variable is passed to Terraform or to the process environment. */
export type VariableCategory = Schemas['Variable']['category'];

/**
 * A workspace variable as the API returns it.
 *
 * A sensitive variable never carries `value`: the backend seals it app-side and
 * the read routes omit it, so the form treats it as write-only.
 */
export type Variable = Schemas['Variable'];

/** The body that creates or replaces a variable. */
export type VariableWrite = Schemas['VariableWrite'];

/** Every variable on a workspace, by key. */
export type VariableList = Schemas['VariableList'];

/**
 * A notification configuration as the API returns it.
 *
 * The webhook URL and the generic token are write-only: reads carry
 * `url_masked` and `has_token` instead.
 */
export type NotificationConfiguration = Schemas['NotificationConfiguration'];

/** The body that creates a notification configuration. */
export type NotificationConfigurationCreate =
  Schemas['NotificationConfigurationCreate'];

/** A partial edit of a notification configuration. An empty `token` clears it. */
export type NotificationConfigurationUpdate =
  Schemas['NotificationConfigurationUpdate'];

/** Every notification configuration on a workspace. */
export type NotificationConfigurationList =
  Schemas['NotificationConfigurationList'];

/** The outcome of one delivery attempt, a test send included. */
export type NotificationDelivery = Schemas['NotificationDelivery'];

/** Where a notification configuration delivers. */
export type NotificationDestination =
  NotificationConfiguration['destination_type'];

/** A run event a notification configuration can fire on. */
export type NotificationTrigger = NotificationConfiguration['triggers'][number];

/** Where a configuration version is in its upload lifecycle. */
export type ConfigVersionStatus = Schemas['ConfigVersion']['status'];

/** A configuration version as the API returns it. */
export type ConfigVersion = Schemas['ConfigVersion'];

/** The commit a VCS configuration version was ingested from. */
export type ConfigVersionVcs = Schemas['ConfigVersionVcs'];

/** The README a configuration version carries for its working directory. */
export type ConfigReadme = Schemas['ConfigReadme'];

/** One configuration version with its README, as the single read returns it. */
export type ConfigVersionDetail = Schemas['ConfigVersionDetail'];

/** The body that creates a configuration version. */
export type ConfigVersionCreate = Schemas['ConfigVersionCreate'];

/**
 * A new configuration version plus the presigned PUT to upload its tarball to.
 *
 * The upload goes straight to S3, so the tarball never passes through Lambda.
 * Every header in `headers` is inside the signature, so a PUT that omits or
 * changes one is rejected by S3.
 */
export type ConfigVersionUpload = Schemas['ConfigVersionUpload'];

/** One workspace's configuration versions, newest last. */
export type ConfigVersionList = Schemas['ConfigVersionList'];

/** The state of a run. */
export type RunState = Schemas['Run']['status'];

/**
 * Every state a run can be in, in the contract's order.
 *
 * A runtime array because the tests iterate it. The annotation ties it to the
 * generated union, so a state added or removed backend-side fails to compile
 * here until this list is brought back into line.
 */
export const RUN_STATES: readonly RunState[] = [
  'pending',
  'planning',
  'planned',
  'awaiting_confirmation',
  'applying',
  'applied',
  'planned_and_finished',
  'errored',
  'cancelled',
  'discarded',
];

/** The resource counts a plan reported. */
export type RunChanges = Schemas['RunChanges'];

/** A run as the API returns it. */
export type Run = Schemas['Run'];

/** Who confirmed or discarded a run's plan, when, and their comment. */
export type RunDecision = Schemas['RunDecision'];

/** The commit a VCS run was started from. */
export type RunVcs = Schemas['RunVcs'];

/**
 * A newly created run.
 *
 * It carries no run token: only the runner task holds one, obtained by
 * proving its task identity.
 */
export type RunCreated = Schemas['RunCreated'];

/** The body that starts a run. */
export type RunCreate = Schemas['RunCreate'];

/** One workspace's runs, newest first. */
export type RunList = Schemas['RunList'];

/** Which phase's log stream to read. */
export type RunPhase = Schemas['LogPage']['phase'];

/** One log line as the logs route returns it. */
export type RunLogLine = Schemas['LogEvent'];

/**
 * A page of log lines.
 *
 * `next_after` is the cursor to pass back as `after`, so the viewer tails the
 * stream rather than re-reading it. It is null when the stream does not exist
 * yet, which is not the same as an empty page.
 */
export type RunLogPage = Schemas['LogPage'];

/**
 * A run's plan, summarised and redacted for the viewer.
 *
 * The raw `terraform show -json` document never crosses the wire: the backend
 * projects it into this shape and replaces every value the plan marked
 * sensitive, so no sealed variable reaches the browser.
 */
export type RunPlan = Schemas['RunPlan'];

/** One resource's entry in a plan. */
export type PlanResourceChange = Schemas['PlanResourceChange'];

/** One root output's change in a plan. */
export type PlanOutputChange = Schemas['PlanOutputChange'];
/** One root output's value after a successful apply, redacted when sensitive. */
export type AppliedOutput = Schemas['AppliedOutput'];

/**
 * What one resource or output is doing in the plan.
 *
 * Terraform writes a replacement as a two element action list whose order is a
 * provider detail. The backend collapses both orders to `replace`.
 */
export type PlanAction = Schemas['PlanResourceChange']['action'];

/** Whether a change is to a managed resource or to a data source read. */
export type PlanMode = Schemas['PlanResourceChange']['mode'];

/** The error envelope every failing route renders. */
export type ErrorResponse = Schemas['ErrorResponse'];

/** A project, the group workspaces are organised into. */
export type Project = Schemas['Project'];

/** Every project, the default first. */
export type ProjectList = Schemas['ProjectList'];

/** The body that creates a project. */
export type ProjectCreate = Schemas['ProjectCreate'];

/** A partial project edit. */
export type ProjectUpdate = Schemas['ProjectUpdate'];

/** The project every workspace is in until it is moved, which is never stored. */
export const DEFAULT_PROJECT_ID = 'prj-default';

/** The query the workspace list accepts: a project, a name search and a sort. */
export type WorkspaceListQuery = NonNullable<
  paths['/api/v1/workspaces']['get']['parameters']['query']
>;

/** The orders the workspace list can return. */
export type WorkspaceSort = NonNullable<WorkspaceListQuery['sort']>;

/** The query the runs list accepts, so a caller cannot invent a filter. */
export type RunListQuery = NonNullable<
  paths['/api/v1/runs']['get']['parameters']['query']
>;

/** The query a logs page takes: which phase, and where to resume from. */
export type RunLogsQuery = NonNullable<
  paths['/api/v1/runs/{run_id}/logs']['get']['parameters']['query']
>;

/** Whether this environment has a GitHub App, and what the settings page may offer. */
export type GitHubAppStatus = Schemas['GitHubAppStatus'];

/** Where a new App is created: a personal account, or a named organization. */
export type ManifestStartRequest = Schemas['ManifestStartRequest'];

/** The form action and manifest the SPA posts to GitHub. */
export type ManifestStart = Schemas['ManifestStart'];

/** The create callback's code and state, forwarded to the API. */
export type ManifestConversionRequest = Schemas['ManifestConversionRequest'];

/** Where the App's webhook now delivers, and the events to subscribe on GitHub. */
export type WebhookConfig = Schemas['WebhookConfig'];

/** The App's install URL, carrying a one-time state. */
export type InstallStart = Schemas['InstallStart'];

/** The setup callback's query, forwarded to the API. */
export type InstallationCallback = Schemas['InstallationCallback'];

/** One installation of the App, as GitHub last confirmed it. */
export type Installation = Schemas['Installation'];

/** Every stored installation. */
export type InstallationList = Schemas['InstallationList'];

/** A repository an installation can reach. */
export type Repository = Schemas['Repository'];

/** Every repository an installation can reach. */
export type RepositoryList = Schemas['RepositoryList'];

/** One of the caller's API keys. Never carries the plaintext. */
export type ApiKey = Schemas['ApiKey'];

/** The body that mints an API key. */
export type ApiKeyCreate = Schemas['ApiKeyCreate'];

/** A freshly minted key, carrying its plaintext exactly once. */
export type ApiKeyCreated = Schemas['ApiKeyCreated'];

/** The caller's API keys, newest first. */
export type ApiKeyList = Schemas['ApiKeyList'];

/** Where the caller stands on every legal document, and which they still owe. */
export type LegalAcceptanceStatus = Schemas['LegalAcceptanceStatus'];

/** The versions of the legal documents the caller accepted. */
export type LegalAcceptanceCreate = Schemas['LegalAcceptanceCreate'];

/** One recorded change in the audit trail: who, when, what and what moved. */
export type AuditEvent = Schemas['AuditEvent'];

/** One action the audit trail records, for the action filter. */
export type AuditEventType = Schemas['AuditEventType'];

/** One page of the audit trail, newest first, with every action it records. */
export type AuditEventList = Schemas['AuditEventList'];

/** The audit trail's filters and paging. */
export type AuditEventQuery = NonNullable<
  paths['/api/v1/audit-events']['get']['parameters']['query']
>;

/** The audit trail's filters, which the CSV export shares. */
export type AuditExportQuery = NonNullable<
  paths['/api/v1/audit-events/export']['get']['parameters']['query']
>;

/** One private registry module with every version published or attempted. */
export type Module = Schemas['Module'];

/** Every module in the private registry. */
export type ModuleList = Schemas['ModuleList'];

/** The body that connects a module to a repository. */
export type ModuleCreate = Schemas['ModuleCreate'];

/** One version of a module and where its publishing stands. */
export type ModuleVersion = Schemas['ModuleVersion'];

/** Where a module version's publishing stands. */
export type ModuleVersionStatus = ModuleVersion['status'];

/** One version with the documentation read from its tarball. */
export type ModuleVersionDetail = Schemas['ModuleVersionDetail'];

/** The readme, inputs, outputs, providers, resources and submodules of a version. */
export type ModuleDocs = Schemas['ModuleDocs'];

/** One input variable of a module. */
export type ModuleInput = Schemas['ModuleInput'];

/** One output of a module. */
export type ModuleOutput = Schemas['ModuleOutput'];

/** One provider requirement of a module. */
export type ModuleProvider = Schemas['ModuleProvider'];

/** One resource a module declares. */
export type ModuleResource = Schemas['ModuleResource'];

/** One submodule under `modules/`. */
export type Submodule = Schemas['Submodule'];

/** A queued tag import for a module. */
export type ModuleSync = Schemas['ModuleSync'];

/** One private registry provider with every version published or attempted. */
export type Provider = Schemas['Provider'];

/** Every provider in the private registry. */
export type ProviderList = Schemas['ProviderList'];

/** The body that connects a provider to a repository. */
export type ProviderCreate = Schemas['ProviderCreate'];

/** One version of a provider and where its publishing stands. */
export type ProviderVersion = Schemas['ProviderVersion'];

/** A queued release import for a provider. */
export type ProviderSync = Schemas['ProviderSync'];

/** The query Terraform CLI opened the approve page with. */
export type LoginAuthorizationCreate = Schemas['LoginAuthorizationCreate'];

/** Where to send the browser after approving, and the scopes the key carries. */
export type LoginAuthorization = Schemas['LoginAuthorization'];
