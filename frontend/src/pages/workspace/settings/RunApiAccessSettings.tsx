/** Decides which API scopes the key handed to each of this workspace's runs carries. */

import { useEffect, useMemo, useState } from 'react';
import { useMutationWithRefetch } from '@webbpulse/api-client/react';
import { Button } from '@webbpulse/ui';

import {
  api as defaultApi,
  type RunApiTokenScope,
  type TerraformApi,
  type Workspace,
} from '../../../api';
import { ErrorNotice, useIsAdmin } from '../../../components';

/** Every scope a run's API key may hold, in the order the backend stores them. */
const RUN_API_TOKEN_SCOPES: readonly RunApiTokenScope[] = [
  'workspaces:read',
  'workspaces:write',
  'variables:read',
  'variables:write',
  'registry:read',
  'registry:write',
  'workspaces:factory',
];

/** What each scope lets a run's API key do, shown under its checkbox. */
const SCOPE_HINTS: Record<RunApiTokenScope, string> = {
  'workspaces:read': 'Read this workspace and its runs.',
  'workspaces:write': 'Edit this workspace and start runs.',
  'variables:read': "Read this workspace's variables.",
  'variables:write': "Create, edit and delete this workspace's variables.",
  'registry:read': 'Read the private module and provider registry.',
  'registry:write': 'Publish to the private module and provider registry.',
  'workspaces:factory':
    'Reach every workspace and pass step-up, for the factory workspace that manages the others.',
};

/**
 * Whether a stored value is a scope this page knows.
 *
 * @param value - One entry of the workspace's stored grant.
 * @returns True when it names a {@link RunApiTokenScope}.
 */
function isRunApiTokenScope(value: string): value is RunApiTokenScope {
  return RUN_API_TOKEN_SCOPES.some((scope) => scope === value);
}

/**
 * The scopes a workspace grants its runs, in canonical order.
 *
 * @param workspace - The workspace as the API returned it.
 * @returns The known scopes it grants; empty when its runs get no API key.
 */
function grantedScopes(workspace: Workspace): RunApiTokenScope[] {
  const stored = (workspace.run_api_token_scopes ?? []).filter(
    isRunApiTokenScope
  );
  return RUN_API_TOKEN_SCOPES.filter((scope) => stored.includes(scope));
}

/**
 * Whether two canonical scope lists hold the same scopes.
 *
 * @param left - One list, in canonical order.
 * @param right - The other, in canonical order.
 * @returns True when they are equal.
 */
function sameScopes(
  left: readonly RunApiTokenScope[],
  right: readonly RunApiTokenScope[]
): boolean {
  return (
    left.length === right.length &&
    left.every((value, index) => value === right[index])
  );
}

/** Props for {@link RunApiAccessSettings}. */
export interface RunApiAccessSettingsProps {
  /** The workspace whose grant is shown and edited. */
  workspace: Workspace;
  /** The query key the workspace was read under, refetched after a save. */
  queryKey: string;
  /** The API the save goes through. Injected for tests. */
  api?: TerraformApi;
}

/**
 * The "Run API access" form on the general settings page.
 *
 * An admin picks the scopes of the API key every later run of the workspace receives,
 * and none means the runs get no key. The save is a workspace PATCH the server gates on
 * `admin` and a recent sign-in, so the app wide step-up prompt asks for one when it is
 * due. Anyone else sees the grant read only.
 *
 * @param props - The workspace, its query key and the API.
 * @returns The form.
 */
export function RunApiAccessSettings({
  workspace,
  queryKey,
  api = defaultApi,
}: RunApiAccessSettingsProps): React.ReactElement {
  const isAdmin = useIsAdmin();
  const stored = useMemo(() => grantedScopes(workspace), [workspace]);
  const [scopes, setScopes] = useState<RunApiTokenScope[]>(stored);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    setScopes(stored);
  }, [stored]);

  const { mutate, isMutating, error } = useMutationWithRefetch(
    () =>
      api.updateWorkspace(workspace.workspace_id, {
        run_api_token_scopes: scopes.length === 0 ? null : scopes,
      }),
    queryKey
  );

  const changed = !sameScopes(scopes, stored);

  const toggle = (scope: RunApiTokenScope, on: boolean): void => {
    setSaved(false);
    setScopes((current) =>
      RUN_API_TOKEN_SCOPES.filter((candidate) =>
        candidate === scope ? on : current.includes(candidate)
      )
    );
  };

  const submit = async (): Promise<void> => {
    setSaved(false);
    try {
      await mutate();
      setSaved(true);
    } catch {
      return;
    }
  };

  return (
    <form
      aria-label="Run API access"
      className="space-y-4 rounded-lg border border-line bg-panel p-4"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <div>
        <h3 className="text-sm font-medium text-text-strong">Run API access</h3>
        <p className="mt-1 text-xs text-text-muted">
          Every run of this workspace receives an API key with these scopes, so
          its configuration can call this control plane. With none chosen, runs
          get no API key.
          {isAdmin ? '' : ' Only an admin can change run API access.'}
        </p>
      </div>
      <p role="status" aria-label="Current scopes" className="text-sm">
        <span className="text-text-muted">Current: </span>
        <span className="font-mono text-text">
          {stored.length === 0 ? 'none' : stored.join(', ')}
        </span>
      </p>
      <fieldset className="space-y-2">
        <legend className="text-sm text-text-muted">Scopes</legend>
        {RUN_API_TOKEN_SCOPES.map((scope) => (
          <label key={scope} className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              aria-label={scope}
              checked={scopes.includes(scope)}
              disabled={!isAdmin}
              onChange={(event) => {
                toggle(scope, event.target.checked);
              }}
              className="mt-0.5 accent-accent"
            />
            <span>
              <span className="font-mono text-text">{scope}</span>
              <span className="block text-xs text-text-muted">
                {SCOPE_HINTS[scope]}
              </span>
            </span>
          </label>
        ))}
      </fieldset>
      {isAdmin ? (
        <>
          <ErrorNotice error={error} />
          <div className="flex items-center gap-3">
            <Button
              type="submit"
              variant="primary"
              loading={isMutating}
              busyLabel="Saving run API access"
              disabled={!changed}
            >
              Save run API access
            </Button>
            {saved ? (
              <span role="status" className="text-sm text-success">
                Saved.
              </span>
            ) : null}
          </div>
        </>
      ) : null}
    </form>
  );
}
