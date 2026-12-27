/** Every run across every workspace, newest first, read as the reader scrolls. */

import { Spinner } from '@webbpulse/ui';
import { useInfiniteList, usePolledQuery } from '@webbpulse/api-client/react';
import { useQueryAuth } from '@webbpulse/auth/react';

import { api } from '../api';
import { readRunHistoryPage } from '../api/runHistory';
import {
  ErrorNotice,
  ListCount,
  ListFoot,
  PageHeader,
  RunList,
} from '../components';

/** How often page one of the run list is read again, in milliseconds. */
const RUNS_REFRESH_MS = 10_000;

/**
 * Checks the value the workspace names query holds.
 *
 * @param value - The value `listWorkspaceNames` produced.
 * @returns Workspace names by id.
 * @throws TypeError when it is not a map.
 */
function parseWorkspaceNames(value: unknown): Map<string, string> {
  if (!(value instanceof Map)) {
    throw new TypeError('Expected workspace names by id.');
  }
  const workspaceNames = new Map<string, string>();
  for (const [id, name] of value) {
    if (typeof id === 'string' && typeof name === 'string') {
      workspaceNames.set(id, name);
    }
  }
  return workspaceNames;
}

/**
 * The name of every workspace, by id, for labelling runs.
 *
 * @param signal - Cancels the request.
 * @returns Workspace names by id.
 */
async function listWorkspaceNames(
  signal: AbortSignal
): Promise<Map<string, string>> {
  const workspaces = await api.listWorkspaces({ signal });
  return new Map(
    workspaces.items.map((workspace) => [
      workspace.workspace_id,
      workspace.name,
    ])
  );
}

/**
 * The runs page: the newest page of runs first, and older pages as the reader nears
 * the end. Page one is read again every ten seconds so new runs and state
 * changes show up.
 *
 * @returns The runs page.
 */
export function Runs(): React.ReactElement {
  const auth = useQueryAuth();
  const names = usePolledQuery(({ signal }) => listWorkspaceNames(signal), {
    parse: parseWorkspaceNames,
    queryKey: 'runs-workspace-names',
    auth,
  });
  const runs = useInfiniteList({
    queryKey: ['runs'],
    fetchPage: readRunHistoryPage,
    refetchInterval: RUNS_REFRESH_MS,
    getKey: (run) => run.run_id,
  });

  return (
    <div className="space-y-5">
      <PageHeader
        title="Runs"
        description="Every plan and apply across your workspaces, newest first."
      />
      <ErrorNotice error={names.error} />
      {runs.isLoading ? (
        <div className="flex items-center gap-2 text-sm text-text-faint">
          <Spinner label="Loading runs" size="sm" />
          Loading runs
        </div>
      ) : (
        <div className="space-y-3">
          {runs.items === null ? null : (
            <>
              {runs.items.length === 0 ? null : (
                <ListCount list={runs} singular="run" plural="runs" />
              )}
              <RunList
                runs={runs.items}
                workspaceNames={names.data ?? new Map<string, string>()}
                hasMore={runs.hasMore}
              />
            </>
          )}
          <ListFoot list={runs} loadingLabel="Loading more runs" />
        </div>
      )}
    </div>
  );
}
