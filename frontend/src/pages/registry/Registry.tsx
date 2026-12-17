/** The private registry: its modules and providers, with the way to connect each. */

import { buttonVariants, Spinner, Table, Tabs } from '@webbpulse/ui';
import { useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { usePolledQuery } from '@webbpulse/api-client/react';
import { useQueryAuth } from '@webbpulse/auth/react';

import {
  api,
  type Module,
  type ModuleVersionStatus,
  type Provider,
} from '../../api';
import {
  EmptyState,
  ErrorNotice,
  INPUT_CLASS,
  PageHeader,
  RelativeTime,
  cellClass,
  useIsAdmin,
} from '../../components';
import { MODULES_KEY, latestPublished, modulePagePath } from './moduleText';
import {
  PROVIDERS_KEY,
  latestPublishedProvider,
  providerPagePath,
} from './providerText';
import { VersionStatusBadge } from './VersionStatusBadge';
import { contract } from '../../api/contract';

type RegistryTab = 'modules' | 'providers';

/**
 * The registry page, tabbed between modules and providers like HCP's.
 *
 * @returns The registry page, tabbed between modules and providers like HCP's.
 */
export function Registry(): React.ReactElement {
  const auth = useQueryAuth();
  const isAdmin = useIsAdmin();
  const [search, setSearch] = useSearchParams();
  const tab: RegistryTab =
    search.get('tab') === 'providers' ? 'providers' : 'modules';
  const [filter, setFilter] = useState('');
  const query = usePolledQuery(({ signal }) => api.listModules({ signal }), {
    parse: contract('ModuleList'),
    intervalMs: 30_000,
    queryKey: MODULES_KEY,
    auth,
  });
  const providers = usePolledQuery(
    ({ signal }) => api.listProviders({ signal }),
    {
      parse: contract('ProviderList'),
      intervalMs: 30_000,
      queryKey: PROVIDERS_KEY,
      auth,
    }
  );
  const active = tab === 'modules' ? query : providers;
  const connect = !isAdmin ? null : tab === 'modules' ? (
    <Link to="/registry/new" className={buttonVariants({ variant: 'primary' })}>
      Connect module
    </Link>
  ) : (
    <Link
      to="/registry/providers/new"
      className={buttonVariants({ variant: 'primary' })}
    >
      Connect provider
    </Link>
  );

  const panel = (
    <div className="space-y-5">
      <ErrorNotice error={active.error} />
      {active.isLoading ? (
        <div className="flex items-center gap-2 text-sm text-text-faint">
          <Spinner label={`Loading ${tab}`} size="sm" />
          {`Loading ${tab}`}
        </div>
      ) : tab === 'modules' ? (
        query.data === null ? null : (
          <ModuleTable
            modules={query.data.modules}
            filter={filter}
            onFilter={setFilter}
            connect={connect}
          />
        )
      ) : providers.data === null ? null : (
        <ProviderTable providers={providers.data.providers} connect={connect} />
      )}
    </div>
  );

  return (
    <div className="space-y-5">
      <PageHeader
        title="Registry"
        description="Private modules published from GitHub tags and providers published from signed GitHub releases."
        meta={
          active.isFetching && !active.isLoading ? (
            <Spinner label={`Refreshing ${tab}`} size="sm" />
          ) : null
        }
        actions={connect}
      />
      <Tabs
        label="Registry"
        value={tab}
        onValueChange={(next) => {
          setFilter('');
          setSearch(next === 'modules' ? {} : { tab: next }, { replace: true });
        }}
        tabs={[
          { value: 'modules', label: 'Modules', content: panel },
          { value: 'providers', label: 'Providers', content: panel },
        ]}
      />
    </div>
  );
}

/**
 * The table of providers, or an invitation to connect the first one.
 *
 * @returns The table of providers, or an invitation to connect the first one.
 */
function ProviderTable({
  providers,
  connect,
}: {
  providers: Provider[];
  connect: React.ReactNode;
}): React.ReactElement {
  if (providers.length === 0) {
    return (
      <EmptyState
        title="No providers yet."
        hint="Connect a terraform-provider-name repository the GitHub App can reach. Each signed vX.Y.Z release publishes a version."
        action={connect}
      />
    );
  }
  return (
    <Table
      label="Providers"
      rows={providers}
      rowKey={(provider) => provider.source}
      columns={[
        {
          key: 'provider',
          header: 'Provider',
          cell: (provider) => (
            <>
              <Link
                to={providerPagePath(provider)}
                className="font-medium text-text-strong hover:text-accent hover:underline"
              >
                {provider.type}
              </Link>
              <p className="font-mono text-xs text-text-faint">
                {provider.namespace}
              </p>
            </>
          ),
        },
        {
          key: 'latest',
          header: 'Latest version',
          cell: (provider) => (
            <LatestVersion
              latest={latestPublishedProvider(provider.versions)}
              newest={provider.versions[0] ?? null}
            />
          ),
        },
        {
          key: 'repository',
          header: 'Repository',
          cellClassName: cellClass('font-mono text-xs text-text-muted'),
          cell: (provider) => provider.vcs_repo,
        },
        {
          key: 'published',
          header: 'Published',
          cellClassName: cellClass('text-xs whitespace-nowrap text-text-faint'),
          cell: (provider) => (
            <PublishedAt latest={latestPublishedProvider(provider.versions)} />
          ),
        },
      ]}
    />
  );
}

/**
 * The table of modules behind a filter, or an invitation to connect the first one.
 *
 * @returns The table of modules behind a filter, or an invitation to connect the first one.
 */
function ModuleTable({
  modules,
  filter,
  onFilter,
  connect,
}: {
  modules: Module[];
  filter: string;
  onFilter: (value: string) => void;
  connect: React.ReactNode;
}): React.ReactElement {
  if (modules.length === 0) {
    return (
      <EmptyState
        title="No modules yet."
        hint="Connect a repository the GitHub App can reach. Each vX.Y.Z tag pushed there publishes a version."
        action={connect}
      />
    );
  }
  const needle = filter.trim().toLowerCase();
  const shown =
    needle === ''
      ? modules
      : modules.filter((module) =>
          `${module.namespace}/${module.name}/${module.provider}`
            .toLowerCase()
            .includes(needle)
        );
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <input
          type="search"
          aria-label="Filter modules"
          placeholder="Filter modules"
          value={filter}
          onChange={(event) => {
            onFilter(event.target.value);
          }}
          className={`${INPUT_CLASS} max-w-xs`}
        />
        <span className="text-xs text-text-faint">
          {shown.length} of {modules.length}
        </span>
      </div>
      {shown.length === 0 ? (
        <p className="rounded-lg border border-dashed border-line px-4 py-6 text-center text-sm text-text-faint">
          No modules match that filter.
        </p>
      ) : (
        <Table
          label="Modules"
          rows={shown}
          rowKey={(module) => module.source}
          columns={[
            {
              key: 'module',
              header: 'Module',
              cell: (module) => (
                <>
                  <Link
                    to={modulePagePath(module)}
                    className="font-medium text-text-strong hover:text-accent hover:underline"
                  >
                    {module.name}
                  </Link>
                  <p className="font-mono text-xs text-text-faint">
                    {module.namespace}
                  </p>
                </>
              ),
            },
            {
              key: 'provider',
              header: 'Provider',
              cell: (module) => (
                <span className="rounded border border-line bg-raised px-1.5 py-0.5 font-mono text-[11px] text-text-muted">
                  {module.provider}
                </span>
              ),
            },
            {
              key: 'latest',
              header: 'Latest version',
              cell: (module) => (
                <LatestVersion
                  latest={latestPublished(module.versions)}
                  newest={module.versions[0] ?? null}
                />
              ),
            },
            {
              key: 'repository',
              header: 'Repository',
              cellClassName: cellClass('font-mono text-xs text-text-muted'),
              cell: (module) =>
                module.vcs_repo ?? (
                  <span className="font-sans">Not connected</span>
                ),
            },
            {
              key: 'published',
              header: 'Published',
              cellClassName: cellClass(
                'text-xs whitespace-nowrap text-text-faint'
              ),
              cell: (module) => (
                <PublishedAt latest={latestPublished(module.versions)} />
              ),
            },
          ]}
        />
      )}
    </div>
  );
}

/**
 * The newest published version, flagged when a newer one is not published yet.
 *
 * @returns The newest published version, flagged when a newer one is not published yet.
 */
function LatestVersion({
  latest,
  newest,
}: {
  latest: { version: string } | null;
  newest: { status: ModuleVersionStatus } | null;
}): React.ReactElement {
  return (
    <span className="inline-flex items-center gap-2">
      {latest === null ? (
        <span className="text-xs text-text-faint">None published</span>
      ) : (
        <span className="font-mono text-xs text-text">{latest.version}</span>
      )}
      {newest !== null && newest.status !== 'published' ? (
        <VersionStatusBadge status={newest.status} />
      ) : null}
    </span>
  );
}

/**
 * When the newest published version was published, or nothing.
 *
 * @returns When the newest published version was published, or nothing.
 */
function PublishedAt({
  latest,
}: {
  latest: { published_at?: string | null } | null;
}): React.ReactElement | null {
  return latest?.published_at ? (
    <RelativeTime iso={latest.published_at} />
  ) : null;
}
