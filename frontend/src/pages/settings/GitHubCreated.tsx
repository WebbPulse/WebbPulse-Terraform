/** Where GitHub returns after creating the App: store its credentials, then finish setup. */

import { Button, Spinner } from '@webbpulse/ui';
import { useCallback } from 'react';
import { Link } from 'react-router-dom';
import { useMutationWithRefetch } from '@webbpulse/api-client/react';

import { api, type GitHubAppStatus } from '../../api';
import { ErrorNotice, PageHeader } from '../../components';
import { FinishSetup } from './FinishSetup';
import { GITHUB_APP_KEY } from './GitHubSettings';
import { goTo } from './githubNavigation';
import { useCallbackOnce } from './useCallbackOnce';
import { useClearQueryWhen, useInitialParams } from './useCallbackParams';

/** The page's crumbs. */
const CRUMBS = [
  { label: 'Settings' },
  { label: 'GitHub', to: '/settings/github' },
] as const;

/**
 * The create callback page.
 *
 * @returns The create callback page.
 */
export function GitHubCreated(): React.ReactElement {
  const params = useInitialParams();
  const code = params.get('code') ?? '';
  const state = params.get('state') ?? '';
  const run = useCallback(
    () =>
      code === '' || state === ''
        ? null
        : api.convertGitHubManifest({ code, state }),
    [code, state]
  );
  const result = useCallbackOnce<GitHubAppStatus>(run);
  useClearQueryWhen(!result.isLoading);

  return (
    <div className="space-y-6">
      <PageHeader title="Finish setup" crumbs={CRUMBS} />
      {result.isLoading ? (
        <div className="flex items-center gap-2 text-sm text-text-faint">
          <Spinner label="Storing the App credentials" size="sm" />
          Storing the App credentials
        </div>
      ) : result.data === null ? (
        <div className="space-y-3">
          {result.error === null ? (
            <p role="alert" className="text-sm text-text-muted">
              This page is where GitHub returns after creating the App, and the
              link is missing its code. Start again from GitHub settings.
            </p>
          ) : (
            <ErrorNotice error={result.error} />
          )}
          <Link
            to="/settings/github"
            className="text-sm text-accent hover:underline"
          >
            Back to GitHub settings
          </Link>
        </div>
      ) : (
        <Created app={result.data} />
      )}
    </div>
  );
}

/**
 * The App was created: the manual logo steps, then install.
 *
 * @returns The App was created: the manual logo steps, then install.
 */
function Created({ app }: { app: GitHubAppStatus }): React.ReactElement {
  const install = useMutationWithRefetch(
    () => api.startGitHubInstall(),
    GITHUB_APP_KEY
  );
  const startInstall = async (): Promise<void> => {
    try {
      goTo((await install.mutate()).install_url);
    } catch {
      return;
    }
  };
  return (
    <div className="space-y-4">
      <section
        aria-label="App created"
        className="space-y-1 rounded-lg border border-success-line bg-success-soft px-4 py-3"
      >
        <p className="text-sm font-medium text-text-strong">
          {app.name ?? app.slug} is created and its credentials are stored.
        </p>
        <p className="text-sm text-text-muted">
          Two manual steps give it the WebbPulse Terraform logo, then install it
          on the repositories it should reach.
        </p>
        <dl className="flex flex-wrap gap-x-6 gap-y-1 pt-1 text-sm">
          <div className="flex gap-2">
            <dt className="text-text-faint">Slug</dt>
            <dd className="font-mono text-text-strong">
              {app.slug ?? 'Not set'}
            </dd>
          </div>
          <div className="flex gap-2">
            <dt className="text-text-faint">App ID</dt>
            <dd className="font-mono text-text-strong">
              {app.app_id ?? 'Unknown'}
            </dd>
          </div>
        </dl>
      </section>
      <section
        aria-label="Logo and badge"
        className="rounded-lg border border-line bg-panel p-4"
      >
        <FinishSetup app={app} />
      </section>
      <ErrorNotice error={install.error} />
      <div className="flex flex-wrap items-center gap-3">
        <Button
          variant="primary"
          disabled={!app.can_install}
          loading={install.isMutating}
          busyLabel="Opening GitHub"
          onClick={() => {
            void startInstall();
          }}
        >
          Install on repositories
        </Button>
        <Link
          to="/settings/github"
          className="text-sm text-text-muted hover:text-text-strong"
        >
          Later
        </Link>
      </div>
    </div>
  );
}
