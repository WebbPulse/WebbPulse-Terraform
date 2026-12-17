/** Every run across every workspace, newest first. */

import { Spinner } from '@webbpulse/ui';
import { usePolledQuery } from '@webbpulse/api-client/react';
import { useQueryAuth } from '@webbpulse/auth/react';

import { api, type Run } from '../api';
import { contract, isRecord } from '../api/contract';
import { listRunHistory } from '../api/runHistory';
import { ErrorNotice, PageHeader, RunList } from '../components';

/** The runs and the names of the workspaces they belong to. */
interface EveryRun {
  items: Run[];
  workspaceNames: Map<string, string>;
}

/**
 * Checks the value the runs query holds.
 *
 * @param value - The value `listEveryRun` produced.
 * @returns The runs and workspace names, typed.
 * @throws TypeError when it is not that shape.
 */
function parseEveryRun(value: unknown): EveryRun {
  if (
    !isRecord(value) ||
    !Array.isArray(value['items']) ||
    !(value['workspaceNames'] instanceof Map)
  ) {
    throw new TypeError('Expected runs and their workspace names.');
  }
  const workspaceNames = new Map<string, string>();
  for (const [id, name] of value['workspaceNames']) {
    if (typeof id === 'string' && typeof name === 'string') {
      workspaceNames.set(id, name);
    }
  }
  return { items: value['items'].map(contract('Run')), workspaceNames };
}

/** Every run in the environment, newest first, with its workspace's name. */
async function listEveryRun(signal: AbortSignal): Promise<EveryRun> {
  const [workspaces, items] = await Promise.all([
    api.listWorkspaces({ signal }),
    listRunHistory(signal),
  ]);
  const workspaceNames = new Map(
    workspaces.items.map((workspace) => [
      workspace.workspace_id,
      workspace.name,
    ])
  );
  return { items, workspaceNames };
}

/** The runs page. */
export function Runs(): React.ReactElement {
  const auth = useQueryAuth();
  const query = usePolledQuery(({ signal }) => listEveryRun(signal), {
    parse: parseEveryRun,
    intervalMs: 10_000,
    queryKey: 'runs',
    auth,
  });

  return (
    <div className="space-y-5">
      <PageHeader
        title="Runs"
        description="Every plan and apply across your workspaces, newest first."
      />
      <ErrorNotice error={query.error} />
      {query.isLoading ? (
        <div className="flex items-center gap-2 text-sm text-text-faint">
          <Spinner label="Loading runs" size="sm" />
          Loading runs
        </div>
      ) : (
        <RunList
          runs={query.data?.items ?? []}
          workspaceNames={query.data?.workspaceNames ?? new Map()}
        />
      )}
    </div>
  );
}
