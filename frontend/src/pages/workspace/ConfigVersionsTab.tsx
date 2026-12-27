/** The configuration versions list: upload a tarball, then start a run from it. */

import { Button, Spinner, Table } from '@webbpulse/ui';
import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { invalidateQueries } from '@webbpulse/api-client/react';

import {
  RUN_ROLE_MISSING_MESSAGE,
  api,
  hasRunRole,
  isRunRoleMissing,
  type ConfigVersion,
  type Workspace,
} from '../../api';
import {
  EmptyState,
  ErrorNotice,
  RelativeTime,
  cellClass,
  formatBytes,
  runPath,
} from '../../components';
import { UploadConfigForm } from './UploadConfigForm';

/** Props for {@link ConfigVersionsTab}. The page owns the query and hands its state down. */
export interface ConfigVersionsTabProps {
  workspace: Workspace;
  versions: ConfigVersion[];
  isLoading: boolean;
  error: unknown;
  /** The refetch keys for the workspace, its versions and its runs. */
  keys: { workspace: string; versions: string; runs: string };
}

/**
 * The configuration versions list and its upload form.
 *
 * @returns The configuration versions list and its upload form.
 */
export function ConfigVersionsTab({
  workspace,
  versions,
  isLoading,
  error,
  keys,
}: ConfigVersionsTabProps): React.ReactElement {
  const connected = hasRunRole(workspace);
  return (
    <div className="space-y-5">
      <ErrorNotice error={error} />
      <div className="rounded-lg border border-line bg-panel p-4">
        <UploadConfigForm
          workspaceId={workspace.workspace_id}
          queryKey={keys.versions}
          label="Upload a configuration version"
          fileLabel="Configuration tarball"
        />
      </div>
      {connected ? null : (
        <p
          role="note"
          className="rounded-md border border-warning-line bg-warning-soft px-3 py-2 text-sm text-warning"
        >
          {RUN_ROLE_MISSING_MESSAGE} Save a role ARN under Settings, AWS
          account. The first run proves the runner can assume it.
        </p>
      )}
      {isLoading ? (
        <div className="flex items-center gap-2 text-sm text-text-faint">
          <Spinner label="Loading configuration versions" size="sm" />
          Loading configuration versions
        </div>
      ) : (
        <ConfigVersionTable
          workspaceId={workspace.workspace_id}
          versions={versions}
          connected={connected}
          runsKey={keys.runs}
        />
      )}
    </div>
  );
}

/**
 * The table of configuration versions, each uploaded one able to start a run.
 *
 * @returns The table of configuration versions, each uploaded one able to start a run.
 */
function ConfigVersionTable({
  workspaceId,
  versions,
  connected,
  runsKey,
}: {
  workspaceId: string;
  versions: ConfigVersion[];
  connected: boolean;
  runsKey: string;
}): React.ReactElement {
  if (versions.length === 0) {
    return (
      <EmptyState
        title="No configuration versions yet."
        hint="Upload a tar.gz of your root module to start a run from it."
      />
    );
  }
  return (
    <Table
      label="Configuration versions"
      rows={versions}
      rowKey={(version) => version.config_version_id}
      columns={[
        {
          key: 'version',
          header: 'Version',
          cellClassName: cellClass('font-mono text-xs text-text-strong'),
          cell: (version) => version.config_version_id,
        },
        {
          key: 'status',
          header: 'Status',
          cell: (version) => <VersionStatus status={version.status} />,
        },
        {
          key: 'size',
          header: 'Size',
          cellClassName: cellClass('font-mono text-xs text-text-muted'),
          cell: (version) => formatBytes(version.size_bytes),
        },
        {
          key: 'uploaded',
          header: 'Uploaded',
          cellClassName: cellClass('text-xs whitespace-nowrap text-text-faint'),
          cell: (version) => <RelativeTime iso={version.created_at} />,
        },
        {
          key: 'run',
          header: 'Start a run',
          align: 'end',
          cell: (version) =>
            version.status === 'uploaded' ? (
              <StartRunButtons
                workspaceId={workspaceId}
                configVersionId={version.config_version_id}
                connected={connected}
                runsKey={runsKey}
              />
            ) : (
              <span className="text-xs text-text-faint">Not uploaded</span>
            ),
        },
      ]}
    />
  );
}

/**
 * The version's status as a small pill.
 *
 * @returns The version's status as a small pill.
 */
function VersionStatus({
  status,
}: {
  status: ConfigVersion['status'];
}): React.ReactElement {
  const uploaded = status === 'uploaded';
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-medium ${
        uploaded
          ? 'border-success-line bg-success-soft text-success'
          : 'border-line-strong bg-raised text-text'
      }`}
    >
      <span
        aria-hidden="true"
        className={`size-1.5 rounded-full ${uploaded ? 'bg-success' : 'bg-surface-500'}`}
      />
      {status}
    </span>
  );
}

/**
 * The plan-only and plan-and-apply buttons for one configuration version.
 *
 * @returns The plan-only and plan-and-apply buttons for one configuration version.
 */
function StartRunButtons({
  workspaceId,
  configVersionId,
  connected,
  runsKey,
}: {
  workspaceId: string;
  configVersionId: string;
  connected: boolean;
  runsKey: string;
}): React.ReactElement {
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  const start = async (planOnly: boolean): Promise<void> => {
    setBusy(true);
    setError(null);
    try {
      const run = await api.createRun({
        workspace_id: workspaceId,
        config_version_id: configVersionId,
        plan_only: planOnly,
      });
      invalidateQueries(runsKey);
      void navigate(runPath({ run_id: run.run_id, workspace_id: workspaceId }));
    } catch (thrown) {
      setError(
        isRunRoleMissing(thrown) ? new Error(RUN_ROLE_MISSING_MESSAGE) : thrown
      );
    } finally {
      setBusy(false);
    }
  };

  const reason = connected ? undefined : RUN_ROLE_MISSING_MESSAGE;

  return (
    <span className="inline-flex flex-wrap items-center justify-end gap-2">
      <ErrorNotice error={error} />
      {busy ? <Spinner label="Starting the run" size="sm" /> : null}
      <Button
        variant="outline"
        size="sm"
        disabled={busy || !connected}
        title={reason}
        onClick={() => {
          void start(true);
        }}
      >
        Plan only
      </Button>
      <Button
        size="sm"
        variant="primary"
        disabled={busy || !connected}
        title={reason}
        onClick={() => {
          void start(false);
        }}
      >
        Plan and apply
      </Button>
    </span>
  );
}
