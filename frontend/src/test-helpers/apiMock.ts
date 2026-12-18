/**
 * The typed stand-in for the module level `api` the pages import.
 *
 * A `vi.mock` factory sees an `any` shaped module, so the mocked methods are
 * declared here with the real signatures and the factory just returns this
 * object. That keeps each test file free of unsafe returns and gives the
 * mock methods their contract types.
 */

import { vi, type Mock } from 'vitest';

import type * as ApiClientModule from '../api/client';

type ApiClient = typeof ApiClientModule;
type TerraformApi = ApiClientModule.TerraformApi;

/** Every method a page may reach for, as a mock with the real signature. */
export type ApiMock = {
  [K in keyof TerraformApi]: TerraformApi[K] extends (
    ...args: infer TArgs
  ) => infer TResult
    ? Mock<(...args: TArgs) => TResult>
    : never;
};

/**
 * A fresh mock of every API method, each rejecting until a test sets it.
 *
 * @returns A fresh mock of every API method, each rejecting until a test sets it.
 */
export function createApiMock(): ApiMock {
  const names: (keyof TerraformApi)[] = [
    'getAuthClient',
    'setStepUpGate',
    'listWorkspaces',
    'createWorkspace',
    'getWorkspace',
    'updateWorkspace',
    'deleteWorkspace',
    'listProjects',
    'getProject',
    'createProject',
    'updateProject',
    'deleteProject',
    'readRunRoleCheck',
    'checkRunRole',
    'startRunRoleQuickSetup',
    'listVariables',
    'putVariable',
    'deleteVariable',
    'listNotificationConfigurations',
    'createNotificationConfiguration',
    'updateNotificationConfiguration',
    'deleteNotificationConfiguration',
    'verifyNotificationConfiguration',
    'listConfigVersions',
    'createConfigVersion',
    'getConfigVersion',
    'listRuns',
    'createRun',
    'getRun',
    'confirmRun',
    'cancelRun',
    'discardRun',
    'getRunLogs',
    'getGitHubApp',
    'startGitHubManifest',
    'convertGitHubManifest',
    'syncGitHubWebhook',
    'startGitHubInstall',
    'recordGitHubInstallation',
    'listGitHubInstallations',
    'refreshGitHubInstallation',
    'removeGitHubInstallation',
    'listGitHubRepositories',
    'listApiKeys',
    'listAuditEvents',
    'exportAuditEvents',
    'createApiKey',
    'revokeApiKey',
    'getLegalAcceptance',
    'acceptLegalDocuments',
    'listModules',
    'createModule',
    'getModule',
    'getModuleVersion',
    'resyncModule',
    'deleteModule',
    'listProviders',
    'createProvider',
    'getProvider',
    'resyncProvider',
    'deleteProvider',
    'createTerraformLoginAuthorization',
  ];
  const mock: Record<string, Mock> = {};
  for (const name of names) {
    mock[name] = vi.fn();
  }
  // eslint-disable-next-line @typescript-eslint/consistent-type-assertions -- a test double built by name cannot be narrowed into the mapped mock type it stands in for
  return mock as ApiMock;
}

/** The instance the `vi.mock` factories hand back in place of `api`. */
export const apiMock = createApiMock();

/** Clears every recorded call and implementation between tests. */
export function resetApiMock(): void {
  for (const value of Object.values(apiMock)) {
    value.mockReset();
  }
}

/**
 * The module a `vi.mock('../api/client', ...)` factory returns: the real module
 * with `api` swapped for {@link apiMock}.
 *
 * The `importActual` lives here so no test file needs an inline `typeof import`
 * annotation, and every page test's factory is a one-liner.
 *
 * @returns The real client module with `api` swapped for the mock.
 */
export async function apiClientModuleMock(): Promise<ApiClient> {
  const actual = await vi.importActual<ApiClient>('../api/client');
  // eslint-disable-next-line @typescript-eslint/consistent-type-assertions -- the mock stands in for the real api object, which it cannot be narrowed into
  return { ...actual, api: apiMock as unknown as ApiClient['api'] };
}
