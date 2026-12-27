/** Everything a person needs to let runs into their AWS account. */

import { Button, Field } from '@webbpulse/ui';
import { useEffect, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import {
  invalidateQueries,
  useMutationWithRefetch,
} from '@webbpulse/api-client/react';

import {
  PERMISSIONS_CHOICES,
  SNIPPET_FORMATS,
  accountIdFromArn,
  accountStatus,
  api,
  connectionVerification,
  runRoleArnProblem,
  runRolePrefix,
  snippetFor,
  trustedPrincipals,
  type AwsConnection,
  type ConnectionVerification,
  type PendingRunRoleCheck,
  type RunRoleCheck,
  type RunRolePermissions,
  type RunRoleQuickSetup,
  type SnippetFormat,
  type Workspace,
} from '../../api';
import {
  CodeBlock,
  CopyButton,
  ErrorNotice,
  INPUT_CLASS,
  SegmentedControl,
  formatDateTime,
  runPath,
} from '../../components';
import { useOptionalWorkspace, type WorkspaceKeys } from '../workspaceContext';
import { latestUploaded } from './settings/latestUploaded';

/** How often the workspace is reread while a stack is expected to report back. */
export const CONNECT_POLL_INTERVAL_MS = 3_000;

/** How often the check is reread while the verification run is still going. */
export const VERIFY_POLL_INTERVAL_MS = 5_000;

/** Props for {@link ConnectAccountPanel}. */
export interface ConnectAccountPanelProps {
  workspace: Workspace;
  /** The live run role check the workspace frame shares, or null until it answers. */
  runRoleCheck: RunRoleCheck | null;
  /** The workspace frame's refetch keys, so a save or a check refreshes every reader. */
  keys: WorkspaceKeys;
}

/**
 * Whether a link is out and its stack has not reported back yet.
 *
 * @param connection - The connection.
 * @returns Whether a link is out and its stack has not reported back yet.
 */
function isWaiting(connection: AwsConnection | null): boolean {
  if (connection?.status !== 'waiting') {
    return false;
  }
  const expiresAt = connection.expires_at ?? null;
  return expiresAt === null || Date.parse(expiresAt) > Date.now();
}

/**
 * Whether a link ran out before any stack reported back.
 *
 * @param connection - The connection.
 * @returns Whether a link ran out before any stack reported back.
 */
function isExpired(connection: AwsConnection | null): boolean {
  return (
    connection?.status === 'expired' ||
    (connection?.status === 'waiting' && !isWaiting(connection))
  );
}

/**
 * The connection a stack reported for `arn`, when that role is still the one it names.
 *
 * @param connection - The connection.
 * @param arn - The ARN.
 * @returns The connection a stack reported for `arn`, when that role is still the one it names.
 */
function connectionFor(
  connection: AwsConnection | null,
  arn: string
): AwsConnection | null {
  return connection?.status === 'connected' && connection.role_arn === arn
    ? connection
    : null;
}

/**
 * Rereads the workspace while a stack is due to report back, and the check while
 * the verification run it started has not answered yet or its outcome is still
 * pending.
 *
 * @param workspace - The workspace.
 * @param runRoleCheck - The run role check.
 * @param keys - The keys.
 */
function useConnectionPolling(
  workspace: Workspace,
  runRoleCheck: RunRoleCheck | null,
  keys: WorkspaceKeys
): void {
  const connection = workspace.aws_connection ?? null;
  const waiting = isWaiting(connection);
  const staged =
    connection?.pending === true &&
    connection.role_arn === (workspace.pending_run_role_arn ?? null);
  const unverifiedRole =
    connection?.pending !== true &&
    connection?.role_arn === (workspace.run_role_arn ?? null) &&
    accountStatus(workspace, runRoleCheck).state === 'unverified';
  const verifying =
    connection?.status === 'connected' &&
    ((Boolean(connection.run_id) && (staged || unverifiedRole)) ||
      connection.verification === 'pending');

  useEffect(() => {
    if (!waiting) {
      return;
    }
    const timer = window.setInterval(() => {
      invalidateQueries(keys.workspace);
    }, CONNECT_POLL_INTERVAL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, [waiting, keys.workspace]);

  useEffect(() => {
    if (!verifying) {
      return;
    }
    const timer = window.setInterval(() => {
      invalidateQueries(keys.workspace);
      invalidateQueries(keys.runRoleCheck);
    }, VERIFY_POLL_INTERVAL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, [verifying, keys.workspace, keys.runRoleCheck]);

  const reportedAt =
    connection?.status === 'connected'
      ? (connection.reported_at ?? null)
      : null;
  const seenReport = useRef(reportedAt);
  useEffect(() => {
    if (seenReport.current === reportedAt) {
      return;
    }
    seenReport.current = reportedAt;
    if (reportedAt !== null) {
      invalidateQueries(keys.runs);
      invalidateQueries(keys.runRoleCheck);
    }
  }, [reportedAt, keys.runs, keys.runRoleCheck]);
}

/**
 * The saved role as a connected card, or the ways to connect one.
 *
 * With a role saved the card leads, as HCP Terraform shows a configured
 * integration, and Change role opens the setup paths. Without one, Connect AWS
 * comes first: it opens AWS CloudFormation in whatever account the person is
 * signed in to, and the stack reports its account and role back, so the panel
 * follows it from waiting to connected with nothing typed or copied. The manual
 * path is folded away for anyone creating the role with their own tooling.
 *
 * @returns The saved role as a connected card, or the ways to connect one.
 */
export function ConnectAccountPanel({
  workspace,
  runRoleCheck,
  keys,
}: ConnectAccountPanelProps): React.ReactElement {
  const { run_role_setup: setup } = workspace;
  const savedArn = workspace.run_role_arn ?? null;
  const pendingArn = workspace.pending_run_role_arn ?? null;
  const connection = workspace.aws_connection ?? null;
  const [changing, setChanging] = useState(savedArn === null);
  useConnectionPolling(workspace, runRoleCheck, keys);

  const reportedAt =
    connection?.status === 'connected'
      ? (connection.reported_at ?? null)
      : null;
  const seenReport = useRef(reportedAt);
  useEffect(() => {
    if (seenReport.current !== reportedAt) {
      seenReport.current = reportedAt;
      if (reportedAt !== null) {
        setChanging(false);
      }
    }
  }, [reportedAt]);

  const pending =
    pendingArn === null ? null : (
      <PendingRole
        workspace={workspace}
        arn={pendingArn}
        check={
          runRoleCheck?.pending?.role_arn === pendingArn
            ? runRoleCheck.pending
            : null
        }
        keys={keys}
      />
    );
  const reconnect = workspace.run_role_reconnect_required ? (
    <ReconnectNotice connection={connection} />
  ) : null;
  if (savedArn !== null && !changing) {
    return (
      <div className="space-y-5">
        {reconnect}
        {pending}
        <ConnectedRole
          workspace={workspace}
          arn={savedArn}
          runRoleCheck={runRoleCheck}
          keys={keys}
          onChange={() => {
            setChanging(true);
          }}
        />
      </div>
    );
  }
  return (
    <div className="space-y-5">
      {reconnect}
      {pending}
      {savedArn === null ? null : (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-line bg-raised px-3 py-2 text-sm">
          <span className="min-w-0 text-text-muted">
            Current role:{' '}
            <code className="font-mono text-xs break-all text-text">
              {savedArn}
            </code>
          </span>
          <Button
            variant="outline"
            onClick={() => {
              setChanging(false);
            }}
          >
            Keep the current role
          </Button>
        </div>
      )}
      {savedArn === null && connection?.status === 'disconnected' ? (
        <p
          data-testid="aws-connect-disconnected"
          className="max-w-prose text-sm text-text-muted"
        >
          The AWS CloudFormation stack for account{' '}
          <code className="font-mono text-text">
            {connection.account_id ?? 'unknown'}
          </code>{' '}
          was deleted, so this workspace has no role to run as. Connect AWS
          again to create a new one.
        </p>
      ) : null}
      <p className="max-w-prose text-sm text-text-muted">
        Runs assume an IAM role in your AWS account to read and write your
        infrastructure. Connect AWS creates that role with one AWS
        CloudFormation stack. The role trusts only WebbPulse Terraform, and only
        when it presents this workspace's id.
      </p>
      <QuickSetup workspace={workspace} keys={keys} />
      <details className="group rounded-md border border-line">
        <summary className="cursor-pointer px-3 py-2 text-sm text-text select-none hover:text-text-strong">
          Set up the role manually
        </summary>
        <div className="space-y-5 border-t border-line p-3">
          <p className="max-w-prose text-sm text-text-muted">
            Create the role with your own Terraform, CloudFormation or the AWS
            CLI, then save its ARN.
          </p>
          <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-[auto_1fr]">
            <ValueRow label="Role name" value={setup.role_name} />
            {trustedPrincipals(setup).map((arn, index) => (
              <ValueRow
                key={arn}
                label={index === 0 ? 'Trusted principals' : ''}
                value={arn}
              />
            ))}
            <ValueRow label="External id" value={setup.external_id} />
          </dl>
          <RoleSnippets workspace={workspace} />
          <RoleArnForm workspace={workspace} keys={keys} />
          <ConnectionCheck
            workspace={workspace}
            runRoleCheck={runRoleCheck}
            keys={keys}
          />
        </div>
      </details>
    </div>
  );
}

/**
 * The role came from a stack whose trust is older than the current template.
 * The stack name is the role name, so a second stack cannot be created beside
 * it: the old one is deleted first.
 *
 * @returns The role came from a stack whose trust is older than the current template.
 */
function ReconnectNotice({
  connection,
}: {
  connection: AwsConnection | null;
}): React.ReactElement {
  const account = connection?.account_id ?? null;
  return (
    <div
      role="alert"
      data-testid="aws-reconnect-required"
      className="space-y-2 rounded-lg border border-warning-line bg-warning-soft/30 px-4 py-3 text-sm"
    >
      <p className="font-medium text-warning">Reconnect required</p>
      <p className="max-w-prose text-text-muted">
        This role was created from an older AWS CloudFormation template whose
        trust is looser than the current one, or that runs can no longer assume.
        Delete the stack
        {account === null ? null : (
          <>
            {' '}
            in account <code className="font-mono text-text">{account}</code>
          </>
        )}
        , then choose Connect AWS again to create the role with the current
        trust.
      </p>
    </div>
  );
}

/**
 * A link to the verification run a stack's report started, when there is one.
 *
 * @returns A link to the verification run a stack's report started, when there is one.
 */
function VerificationRunLink({
  workspace,
  connection,
}: {
  workspace: Workspace;
  connection: AwsConnection | null;
}): React.ReactElement | null {
  const runId = connection?.run_id ?? null;
  if (runId === null) {
    return null;
  }
  return (
    <Link
      to={runPath({ run_id: runId, workspace_id: workspace.workspace_id })}
      data-testid="verification-run-link"
      className="text-sm text-accent underline-offset-2 hover:underline"
    >
      View the verification run
    </Link>
  );
}

/**
 * The badge beside a connected account: Verified, Verifying while the run the
 * stack started is going, or Verification failed once it ended badly.
 *
 * @returns The badge beside a connected account: Verified, Verifying while the run the stack started is going, or Verification failed once it ended badly.
 */
function VerificationBadge({
  verified,
  verification,
}: {
  verified: boolean;
  verification: ConnectionVerification | null;
}): React.ReactElement | null {
  if (verified) {
    return (
      <span
        data-testid="verified-badge"
        className="rounded-full border border-success/40 px-2 py-0.5 text-xs font-medium text-success"
      >
        Verified
      </span>
    );
  }
  if (verification?.state === 'pending') {
    return (
      <span
        data-testid="verifying-badge"
        className="rounded-full border border-line px-2 py-0.5 text-xs font-medium text-text-muted"
      >
        Verifying
      </span>
    );
  }
  if (verification?.state === 'failed') {
    return (
      <span
        data-testid="verification-failed-badge"
        className="rounded-full border border-danger/40 px-2 py-0.5 text-xs font-medium text-danger"
      >
        Verification failed
      </span>
    );
  }
  return null;
}

/**
 * The sentence under a connection whose verification run has not succeeded.
 *
 * @returns The sentence under a connection whose verification run has not succeeded.
 */
function VerificationOutcome({
  verification,
}: {
  verification: ConnectionVerification | null;
}): React.ReactElement | null {
  if (verification?.state === 'pending') {
    return (
      <StatusLine
        tone="neutral"
        testValue="pending"
        testId="verification-status"
      >
        The stack reported back and the verification run is running. It only
        plans, and changes nothing.
      </StatusLine>
    );
  }
  if (verification?.state === 'failed') {
    return (
      <StatusLine tone="bad" testValue="failed" testId="verification-status">
        {verification.error ?? 'The verification run failed.'}
      </StatusLine>
    );
  }
  return null;
}

/**
 * The connected state: the account, the role ARN, whether it is verified, and Change role.
 *
 * @returns The connected state: the account, the role ARN, whether it is verified, and Change role.
 */
function ConnectedRole({
  workspace,
  arn,
  runRoleCheck,
  keys,
  onChange,
}: {
  workspace: Workspace;
  arn: string;
  runRoleCheck: RunRoleCheck | null;
  keys: WorkspaceKeys;
  onChange: () => void;
}): React.ReactElement {
  const accountId = accountIdFromArn(arn);
  const verification = connectionVerification(
    workspace.aws_connection ?? null,
    arn
  );
  const verified =
    verification === null
      ? accountStatus(workspace, runRoleCheck).state === 'connected'
      : verification.state === 'verified';
  const reported = connectionFor(workspace.aws_connection ?? null, arn);
  const planRoleArn = workspace.plan_role_arn ?? null;
  return (
    <section
      aria-label="Connected AWS account"
      data-testid="connected-account"
      className="rounded-lg border border-line bg-panel"
    >
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-line px-4 py-3">
        <div className="min-w-0">
          <h3 className="flex flex-wrap items-center gap-2 text-sm font-semibold text-text-strong">
            <span>
              Connected to AWS account{' '}
              <span className="font-mono">{accountId ?? 'unknown'}</span>
            </span>
            <VerificationBadge
              verified={verified}
              verification={verification}
            />
          </h3>
          <p className="mt-0.5 text-xs text-text-muted">
            {planRoleArn === null
              ? 'Runs assume this role to read and write your infrastructure.'
              : 'Applies assume the run role. Plans assume the read only plan role, so a plan never holds keys that can change your infrastructure.'}
          </p>
        </div>
        <Button variant="outline" onClick={onChange}>
          Change role
        </Button>
      </div>
      <div className="space-y-4 px-4 py-4">
        <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-[auto_1fr]">
          <ValueRow
            label={planRoleArn === null ? 'Role ARN' : 'Run role ARN'}
            value={arn}
          />
          {planRoleArn === null ? null : (
            <ValueRow label="Plan role ARN" value={planRoleArn} />
          )}
        </dl>
        {planRoleArn === null ? null : (
          <p className="text-xs text-text-faint">
            Roles a plan assumes beyond its own account must trust the plan
            role.
          </p>
        )}
        <VerificationOutcome verification={verification} />
        <ConnectionCheck
          workspace={workspace}
          runRoleCheck={runRoleCheck}
          keys={keys}
        />
        {verified ? null : (
          <VerificationRunLink workspace={workspace} connection={reported} />
        )}
      </div>
    </section>
  );
}

/**
 * A role staged beside the working one, as HCP Terraform keeps an integration
 * in place until the new credentials are proven.
 *
 * Runs keep the current role. The verification run is plan only and assumes the
 * staged role, and the workspace switches over once it connects. A stack that
 * reported back has already started that run. Discarding the staged role leaves
 * the current one as it is.
 *
 * @returns A role staged beside the working one, as HCP Terraform keeps an integration in place until the new credentials are proven.
 */
function PendingRole({
  workspace,
  arn,
  check,
  keys,
}: {
  workspace: Workspace;
  arn: string;
  check: PendingRunRoleCheck | null;
  keys: WorkspaceKeys;
}): React.ReactElement {
  const navigate = useNavigate();
  const context = useOptionalWorkspace();
  const latest = latestUploaded(context?.versions ?? []);
  const [verifying, setVerifying] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const discard = useMutationWithRefetch(
    () =>
      api.updateWorkspace(workspace.workspace_id, {
        pending_run_role_arn: null,
      }),
    keys.workspace
  );
  const accountId = accountIdFromArn(arn);
  const status = check?.status ?? 'unverified';
  const reported = connectionFor(workspace.aws_connection ?? null, arn);
  const started = (reported?.run_id ?? null) !== null;

  const verify = async (): Promise<void> => {
    if (latest === null) {
      return;
    }
    setVerifying(true);
    setError(null);
    try {
      const run = await api.createRun({
        workspace_id: workspace.workspace_id,
        config_version_id: latest.config_version_id,
        run_role_check: true,
        message: `Verify the run role in AWS account ${accountId ?? 'unknown'}`,
      });
      invalidateQueries(keys.runs);
      void navigate(
        runPath({ run_id: run.run_id, workspace_id: workspace.workspace_id })
      );
    } catch (thrown) {
      setError(thrown);
      setVerifying(false);
    }
  };

  return (
    <section
      aria-label="Pending AWS account"
      data-testid="pending-account"
      className="rounded-lg border border-line bg-panel"
    >
      <div className="border-b border-line px-4 py-3">
        <h3 className="text-sm font-semibold text-text-strong">
          Switching to AWS account{' '}
          <span className="font-mono">{accountId ?? 'unknown'}</span>
        </h3>
        <p className="mt-0.5 text-xs text-text-muted">
          Runs keep the current role until a verification run assumes this one.
          The workspace switches over as soon as it connects.
        </p>
      </div>
      <div className="space-y-4 px-4 py-4">
        <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-[auto_1fr]">
          <ValueRow label="Role ARN" value={arn} />
        </dl>
        {status === 'failed' ? (
          <StatusLine tone="bad" testValue="failed">
            {pendingFailure(check?.error ?? null)}
          </StatusLine>
        ) : status === 'connected' ? (
          <StatusLine tone="ok" testValue="connected">
            The verification run assumed this role. Switching the workspace
            over.
          </StatusLine>
        ) : started ? (
          <StatusLine tone="neutral" testValue="unverified">
            The stack reported back and the verification run started. It only
            plans, and changes nothing.
          </StatusLine>
        ) : (
          <StatusLine tone="neutral" testValue="unverified">
            Not verified yet. Once the AWS CloudFormation stack is created,
            start the verification run. It only plans, and changes nothing.
          </StatusLine>
        )}
        {status === 'connected' ? null : (
          <VerificationRunLink workspace={workspace} connection={reported} />
        )}
        {latest === null && !started ? (
          <p className="text-xs text-text-faint">
            Upload a configuration version first, so the verification run has
            something to plan.
          </p>
        ) : null}
        <ErrorNotice error={error ?? discard.error} />
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant={started ? 'outline' : 'primary'}
            loading={verifying}
            busyLabel="Starting the verification run"
            disabled={latest === null || status === 'connected'}
            onClick={() => {
              void verify();
            }}
          >
            {started
              ? 'Start another verification run'
              : 'Start verification run'}
          </Button>
          <Button
            variant="outline"
            loading={discard.isMutating}
            busyLabel="Discarding the new role"
            onClick={() => {
              void discard
                .mutate()
                .then(() => {
                  invalidateQueries(keys.runRoleCheck);
                })
                .catch(() => undefined);
            }}
          >
            Discard the new role
          </Button>
        </div>
      </div>
    </section>
  );
}

/**
 * Connect AWS: the permissions choice and the button that opens AWS
 * CloudFormation quick create in whatever account the person is signed in to.
 *
 * The tab is opened blank inside the click, before the request, because a
 * window opened after an await is treated as a popup and blocked. It is pointed
 * at the console once the link arrives, and closed again if the request fails.
 *
 * @returns The connect AWS section.
 */
function QuickSetup({
  workspace,
  keys,
}: {
  workspace: Workspace;
  keys: WorkspaceKeys;
}): React.ReactElement {
  const [permissions, setPermissions] =
    useState<RunRolePermissions>('administrator');
  const [planRole, setPlanRole] = useState(true);
  const [launched, setLaunched] = useState<RunRoleQuickSetup | null>(null);
  const [blocked, setBlocked] = useState(false);
  const connection = workspace.aws_connection ?? null;
  const waiting = isWaiting(connection);

  const start = useMutationWithRefetch(
    (body: { permissions: RunRolePermissions; plan_role: boolean }) =>
      api.startRunRoleQuickSetup(workspace.workspace_id, body),
    keys.workspace
  );
  const choice =
    PERMISSIONS_CHOICES.find((entry) => entry.id === permissions) ??
    PERMISSIONS_CHOICES[0];

  const launch = async (): Promise<void> => {
    const tab = window.open('', '_blank');
    if (tab !== null) {
      tab.opener = null;
    }
    try {
      const answer = await start.mutate({ permissions, plan_role: planRole });
      invalidateQueries(keys.runRoleCheck);
      setLaunched(answer);
      setBlocked(tab === null);
      if (tab !== null) {
        tab.location.href = answer.console_url;
      }
    } catch {
      tab?.close();
    }
  };

  return (
    <section
      aria-labelledby="connect-aws-title"
      className="rounded-lg border border-line bg-panel"
    >
      <div className="border-b border-line px-4 py-3">
        <h3
          id="connect-aws-title"
          className="text-sm font-semibold text-text-strong"
        >
          Connect an AWS account
        </h3>
        <p className="mt-0.5 text-xs text-text-muted">
          Opens AWS CloudFormation in the account you are signed in to. The
          stack creates the role and reports back here, so there is nothing to
          type or copy. A workspace that already has a role keeps it until the
          new one is verified.
        </p>
      </div>
      <form
        aria-label="Connect AWS"
        className="space-y-3 px-4 py-4"
        onSubmit={(event) => {
          event.preventDefault();
          void launch();
        }}
      >
        <div className="max-w-sm">
          <Field label="Permissions policy" hint={choice?.hint}>
            {(control) => (
              <select
                {...control}
                value={permissions}
                onChange={(event) => {
                  const picked = PERMISSIONS_CHOICES.find(
                    (entry) => entry.id === event.target.value
                  );
                  if (picked !== undefined) {
                    setPermissions(picked.id);
                  }
                }}
                className={INPUT_CLASS}
              >
                {PERMISSIONS_CHOICES.map((entry) => (
                  <option key={entry.id} value={entry.id}>
                    {entry.label}
                  </option>
                ))}
              </select>
            )}
          </Field>
        </div>
        <label className="flex items-start gap-2 text-sm text-text">
          <input
            type="checkbox"
            checked={planRole}
            onChange={(event) => {
              setPlanRole(event.target.checked);
            }}
            className="mt-0.5 accent-accent"
          />
          <span>
            Create a separate read only role for plans
            <span className="block text-xs text-text-faint">
              Plans assume a ReadOnlyAccess role, so only applies hold keys that
              can change your infrastructure.
            </span>
          </span>
        </label>
        <ErrorNotice error={start.error} />
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="submit"
            variant={waiting ? 'outline' : 'primary'}
            loading={start.isMutating}
            busyLabel="Preparing the AWS CloudFormation stack"
          >
            {waiting ? 'Connect AWS again' : 'Connect AWS'}
          </Button>
        </div>
      </form>
      <ConnectProgress
        connection={connection}
        launched={launched}
        blocked={blocked}
      />
    </section>
  );
}

/**
 * Where the last link stands: waiting on the stack, or run out unused.
 *
 * Waiting is amber because a person has to finish it in AWS. A connected stack
 * needs nothing here, since the connected card takes over the panel.
 *
 * @returns Where the last link stands: waiting on the stack, or run out unused.
 */
function ConnectProgress({
  connection,
  launched,
  blocked,
}: {
  connection: AwsConnection | null;
  launched: RunRoleQuickSetup | null;
  blocked: boolean;
}): React.ReactElement | null {
  if (isWaiting(connection)) {
    const expiresAt = connection?.expires_at ?? null;
    return (
      <div
        data-testid="aws-connect-waiting"
        className="space-y-3 border-t border-warning-line bg-warning-soft/30 px-4 py-4 text-sm"
      >
        <p
          role="status"
          className="flex items-center gap-2 font-medium text-warning"
        >
          <span
            aria-hidden="true"
            className="inline-block size-2 shrink-0 animate-pulse rounded-full bg-warning"
          />
          Waiting for the stack in AWS
        </p>
        {blocked && launched !== null ? (
          <p className="text-text-muted">
            Your browser blocked the new tab.{' '}
            <a
              href={launched.console_url}
              target="_blank"
              rel="noopener noreferrer"
              className="text-accent underline-offset-2 hover:underline"
            >
              Open AWS CloudFormation
            </a>
            .
          </p>
        ) : null}
        <ol className="list-decimal space-y-1.5 pl-5 text-text-muted marker:text-text-faint">
          <li>
            Check the AWS account in the top right of the console. The role is
            created in whichever account you are signed in to.
          </li>
          <li>
            Tick the acknowledgement that AWS CloudFormation might create IAM
            resources with custom names, then choose Create stack.
          </li>
          <li>
            This page updates when the stack reports back, and a plan only run
            verifies the connection.
          </li>
        </ol>
        {expiresAt === null ? null : (
          <p className="text-xs text-text-faint">
            The link works until {formatDateTime(expiresAt)}. Connect AWS again
            for a fresh one.
          </p>
        )}
      </div>
    );
  }
  if (isExpired(connection)) {
    return (
      <div
        data-testid="aws-connect-expired"
        className="border-t border-line px-4 py-4 text-sm text-text-muted"
      >
        <p role="status">
          The last link expired before a stack reported back. Connect AWS again
          for a fresh one.
        </p>
      </div>
    );
  }
  return null;
}

/**
 * The live connection state and the button that records it on the workspace.
 *
 * @returns The live connection state and the button that records it on the workspace.
 */
function ConnectionCheck({
  workspace,
  runRoleCheck,
  keys,
}: {
  workspace: Workspace;
  runRoleCheck: RunRoleCheck | null;
  keys: WorkspaceKeys;
}): React.ReactElement {
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<unknown>(null);
  const [result, setResult] = useState<RunRoleCheck | null>(null);
  const unsaved = (workspace.run_role_arn ?? null) === null;

  const shownCheck = useRef(runRoleCheck);
  useEffect(() => {
    if (shownCheck.current !== runRoleCheck) {
      shownCheck.current = runRoleCheck;
      setResult(null);
    }
  }, [runRoleCheck]);

  const shownArn = useRef(workspace.run_role_arn);
  useEffect(() => {
    if (shownArn.current !== workspace.run_role_arn) {
      shownArn.current = workspace.run_role_arn;
      setResult(null);
    }
  }, [workspace.run_role_arn]);

  const check = async (): Promise<void> => {
    setChecking(true);
    setCheckError(null);
    try {
      const outcome = await api.checkRunRole(workspace.workspace_id);
      setResult(outcome);
      invalidateQueries(keys.workspace);
      invalidateQueries(keys.runRoleCheck);
    } catch (thrown) {
      setCheckError(thrown);
    } finally {
      setChecking(false);
    }
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        <Button
          variant="outline"
          loading={checking}
          busyLabel="Checking the latest runs"
          disabled={unsaved}
          title={unsaved ? 'Save a role ARN first.' : undefined}
          onClick={() => {
            void check();
          }}
        >
          Check connection
        </Button>
        <ConnectionStatus
          workspace={workspace}
          check={result ?? runRoleCheck}
        />
      </div>
      <ErrorNotice error={checkError} />
    </div>
  );
}

/**
 * One label and copyable monospace value.
 *
 * @returns One label and copyable monospace value.
 */
function ValueRow({
  label,
  value,
}: {
  label: string;
  value: string;
}): React.ReactElement {
  return (
    <>
      <dt className="text-text-faint sm:py-1">{label}</dt>
      <dd className="flex min-w-0 items-center gap-2">
        <code className="min-w-0 truncate rounded border border-line bg-raised px-1.5 py-1 font-mono text-xs text-text">
          {value}
        </code>
        <CopyButton value={value} subject={value} />
      </dd>
    </>
  );
}

/**
 * The segmented control over the four ways to create the role.
 *
 * @returns The segmented control over the four ways to create the role.
 */
function RoleSnippets({
  workspace,
}: {
  workspace: Workspace;
}): React.ReactElement {
  const [format, setFormat] = useState<SnippetFormat>('terraform');
  const { run_role_setup: setup } = workspace;
  const label =
    SNIPPET_FORMATS.find((entry) => entry.id === format)?.label ?? format;
  return (
    <div className="space-y-3">
      <SegmentedControl
        label="Role creation format"
        segments={SNIPPET_FORMATS}
        value={format}
        onChange={setFormat}
      />
      <CodeBlock
        code={snippetFor(format, setup)}
        subject={`${label} snippet`}
      />
      <p className="text-xs text-text-faint">
        The snippets attach AdministratorAccess so a first run has what it
        needs. Attach a narrower policy instead when the configuration needs
        less.
      </p>
    </div>
  );
}

/**
 * The ARN input for a role created outside quick setup.
 *
 * @returns The ARN input for a role created outside quick setup.
 */
function RoleArnForm({
  workspace,
  keys,
}: {
  workspace: Workspace;
  keys: WorkspaceKeys;
}): React.ReactElement {
  const { run_role_setup: setup } = workspace;
  const [arn, setArn] = useState(workspace.run_role_arn ?? '');
  const [problem, setProblem] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    setArn(workspace.run_role_arn ?? '');
    setProblem(null);
  }, [workspace.run_role_arn]);

  const save = useMutationWithRefetch(
    (value: string) =>
      api.updateWorkspace(workspace.workspace_id, { run_role_arn: value }),
    keys.workspace
  );

  const dirty = arn.trim() !== (workspace.run_role_arn ?? '');

  const submit = async (): Promise<void> => {
    setSaved(false);
    const value = arn.trim();
    const why = runRoleArnProblem(value, setup);
    if (why !== null) {
      setProblem(why);
      return;
    }
    setProblem(null);
    try {
      await save.mutate(value);
      invalidateQueries(keys.runRoleCheck);
      setSaved(true);
    } catch {
      return;
    }
  };

  return (
    <form
      aria-label="Run role"
      className="space-y-3"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <Field
        label="Role ARN"
        error={problem}
        hint={
          <>
            The runner only assumes roles whose name starts with{' '}
            <code className="font-mono text-text">
              {runRolePrefix(setup.role_name)}
            </code>
            , so keep that prefix if you rename the role.
          </>
        }
      >
        {(control) => (
          <input
            {...control}
            value={arn}
            placeholder={`arn:aws:iam::123456789012:role/${setup.role_name}`}
            spellCheck={false}
            autoComplete="off"
            onChange={(event) => {
              setArn(event.target.value);
              setProblem(null);
              setSaved(false);
            }}
            className={`${INPUT_CLASS} font-mono text-xs`}
          />
        )}
      </Field>
      <ErrorNotice error={save.error} />
      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="submit"
          variant={dirty ? 'primary' : 'outline'}
          loading={save.isMutating}
          busyLabel="Saving the role ARN"
          disabled={arn.trim() === '' || !dirty}
        >
          Save
        </Button>
        {saved ? (
          <span role="status" className="text-sm text-success">
            Saved. Start a plan only run to prove the runner can assume it.
          </span>
        ) : null}
      </div>
    </form>
  );
}

/**
 * What the runner's record says about the role, fresh or as last recorded.
 *
 * @returns What the runner's record says about the role, fresh or as last recorded.
 */
function ConnectionStatus({
  workspace,
  check,
}: {
  workspace: Workspace;
  check: RunRoleCheck | null;
}): React.ReactElement | null {
  const status = accountStatus(workspace, check);
  const checkedAt = status.checkedAt;
  if (status.state === 'missing') {
    return null;
  }
  if (status.state === 'connected') {
    return (
      <StatusLine tone="ok" testValue="connected">
        The runner assumed this role in account{' '}
        <code className="font-mono">{status.accountId ?? 'unknown'}</code>
        {checkedAt === null ? '.' : `, ${formatDateTime(checkedAt)}.`}
      </StatusLine>
    );
  }
  if (status.state === 'failed') {
    return (
      <StatusLine tone="bad" testValue="failed">
        The runner could not assume the role
        {checkedAt === null ? '' : ` on ${formatDateTime(checkedAt)}`}.{' '}
        {status.error ?? ''}
      </StatusLine>
    );
  }
  return (
    <StatusLine tone="neutral" testValue="unverified">
      {status.error ??
        'Not verified yet. The first run proves the runner can assume the role.'}
    </StatusLine>
  );
}

/**
 * Why a staged role was not switched to. The check's error already says so when
 * the run assumed the role but did not finish its plan.
 *
 * @param error - The error to describe.
 * @returns Why a staged role was not switched to.
 */
function pendingFailure(error: string | null): string {
  if (error?.startsWith('The verification run') === true) {
    return error;
  }
  return `The verification run could not assume this role. ${error ?? ''}`.trim();
}

/**
 * One status sentence with a coloured dot.
 *
 * @returns One status sentence with a coloured dot.
 */
function StatusLine({
  tone,
  testValue,
  testId = 'run-role-status',
  children,
}: {
  tone: 'ok' | 'bad' | 'neutral';
  testValue: string;
  testId?: string;
  children: React.ReactNode;
}): React.ReactElement {
  const dot = {
    ok: 'bg-success',
    bad: 'bg-danger',
    neutral: 'bg-surface-400',
  }[tone];
  const text = {
    ok: 'text-success',
    bad: 'text-danger',
    neutral: 'text-text-muted',
  }[tone];
  return (
    <p
      role="status"
      data-testid={testId}
      data-connection={testValue}
      className={`flex items-start gap-2 text-sm ${text}`}
    >
      <span
        aria-hidden="true"
        className={`mt-1.5 inline-block size-2 shrink-0 rounded-full ${dot}`}
      />
      <span>{children}</span>
    </p>
  );
}
