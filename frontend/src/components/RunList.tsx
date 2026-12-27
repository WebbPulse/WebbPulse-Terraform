/** The run list, shared by the runs page and a workspace's runs page. */

import { formatCount } from '@webbpulse/api-client';
import { useState } from 'react';
import { Link } from 'react-router-dom';

import { runGroup, type Run } from '../api';
import { EmptyState } from './EmptyState';
import { shortRunId } from './format';
import { RelativeTime } from './RelativeTime';
import { DestroyBadge } from './DestroyBadge';
import {
  changeSummary,
  isDestroyRun,
  isSuperseded,
  runKind,
  runPath,
  runTitle,
} from './runText';
import { RunSourceLine } from './RunSourceLine';
import { StateBadge } from './StateBadge';

/** Props for {@link RunList}. */
export interface RunListProps {
  runs: readonly Run[];
  /** Workspace names by id, when the list spans workspaces. */
  workspaceNames?: ReadonlyMap<string, string>;
  /** Words for an empty list. Defaults to the plain sentence. */
  emptyHint?: string;
  /** Whether older runs are still unread, which makes the counts here lower bounds. */
  hasMore?: boolean;
}

/**
 * A list of runs, or a sentence when there are none. Pull request plans a newer
 * commit replaced are hidden until asked for, and shown dimmed.
 *
 * @returns A list of runs, or a sentence when there are none.
 */
export function RunList({
  runs,
  workspaceNames,
  emptyHint = 'Start one from a configuration version on a workspace.',
  hasMore = false,
}: RunListProps): React.ReactElement {
  const [showSuperseded, setShowSuperseded] = useState(false);
  if (runs.length === 0) {
    return <EmptyState title="No runs yet." hint={emptyHint} />;
  }
  const supersededCount = runs.filter(isSuperseded).length;
  const supersededLabel = formatCount({
    total: null,
    totalIsLowerBound: false,
    loadedCount: supersededCount,
    hasMore,
  });
  const shown = showSuperseded
    ? runs
    : runs.filter((run) => !isSuperseded(run));
  return (
    <div className="space-y-2">
      {supersededCount === 0 ? null : (
        <div className="flex justify-end">
          <button
            type="button"
            aria-pressed={showSuperseded}
            onClick={() => {
              setShowSuperseded((value) => !value);
            }}
            className="rounded-md px-2 py-1 text-xs text-text-faint hover:bg-raised hover:text-text-strong focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
          >
            {`${showSuperseded ? 'Hide' : 'Show'} superseded runs (${supersededLabel})`}
          </button>
        </div>
      )}
      {shown.length === 0 ? (
        <p className="rounded-lg border border-dashed border-line px-4 py-6 text-center text-sm text-text-faint">
          Every run here was superseded by a newer commit.
        </p>
      ) : (
        <RunRows runs={shown} workspaceNames={workspaceNames} />
      )}
    </div>
  );
}

/**
 * The rows of {@link RunList}.
 *
 * @returns The rows of {@link RunList}.
 */
function RunRows({
  runs,
  workspaceNames,
}: {
  runs: readonly Run[];
  workspaceNames: ReadonlyMap<string, string> | undefined;
}): React.ReactElement {
  return (
    <ul
      aria-label="Runs"
      className="divide-y divide-line rounded-lg border border-line bg-panel"
    >
      {runs.map((run) => {
        const needsAction = runGroup(run) === 'attention';
        const superseded = run.superseded_by ?? null;
        const workspaceName =
          workspaceNames === undefined
            ? null
            : (workspaceNames.get(run.workspace_id) ?? run.workspace_id);
        return (
          <li
            key={run.run_id}
            data-run-id={run.run_id}
            data-needs-action={needsAction}
            data-superseded={superseded !== null}
            className={`relative flex flex-col gap-2 border-l-2 px-4 py-3 sm:flex-row sm:items-center sm:gap-4 ${
              needsAction
                ? 'border-l-warning bg-warning-soft/30'
                : 'border-l-transparent hover:bg-raised/60'
            } ${superseded === null ? '' : 'opacity-60'}`}
          >
            <div className="min-w-0 sm:flex-1">
              <div className="flex min-w-0 items-center gap-2">
                <Link
                  to={runPath(run)}
                  className="block truncate text-sm font-medium text-text-strong after:absolute after:inset-0 hover:text-accent hover:underline focus-visible:outline-none focus-visible:after:rounded-md focus-visible:after:ring-2 focus-visible:after:ring-accent"
                >
                  {runTitle(run)}
                </Link>
                {isDestroyRun(run) ? <DestroyBadge /> : null}
              </div>
              <p className="mt-0.5 flex min-w-0 flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-text-faint">
                <span className="font-mono" title={run.run_id}>
                  #{shortRunId(run.run_id)}
                </span>
                <span>{runKind(run).toLowerCase()}</span>
                {run.vcs === undefined || run.vcs === null ? null : (
                  <RunSourceLine run={run} raised />
                )}
                {workspaceName === null ? null : (
                  <Link
                    to={`/workspaces/${run.workspace_id}`}
                    title={workspaceName}
                    className="relative z-10 line-clamp-2 min-w-0 break-all hover:text-accent hover:underline"
                  >
                    {workspaceName}
                  </Link>
                )}
                <ChangeCounts run={run} />
                {superseded === null ? null : (
                  <Link
                    to={runPath({
                      run_id: superseded.run_id,
                      workspace_id: run.workspace_id,
                    })}
                    className="relative z-10 hover:text-accent hover:underline"
                  >
                    superseded by{' '}
                    <span className="font-mono">
                      {superseded.sha.slice(0, 7)}
                    </span>
                  </Link>
                )}
              </p>
            </div>
            <div className="flex shrink-0 items-center gap-3">
              <StateBadge state={run.status} />
              <span className="text-xs whitespace-nowrap text-text-faint">
                <RelativeTime iso={run.created_at} />
              </span>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

/**
 * A run's plan counts, each in its own colour, or a hyphen before a plan.
 *
 * @returns A run's plan counts, each in its own colour, or a hyphen before a plan.
 */
function ChangeCounts({ run }: { run: Run }): React.ReactElement {
  if (run.changes === null || run.changes === undefined) {
    return <span className="font-mono">{changeSummary(run)}</span>;
  }
  const { add, change, destroy } = run.changes;
  return (
    <span
      className="font-mono tabular-nums"
      aria-label={`${String(add)} to add, ${String(change)} to change, ${String(destroy)} to destroy`}
    >
      <span className="text-add">+{add}</span>{' '}
      <span className="text-change">~{change}</span>{' '}
      <span className="text-destroy">-{destroy}</span>
    </span>
  );
}
