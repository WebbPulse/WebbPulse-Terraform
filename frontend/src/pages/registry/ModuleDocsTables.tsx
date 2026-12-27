/** The inputs, outputs, resources and providers of a module version, as tables. */

import { Table } from '@webbpulse/ui';

import type {
  ModuleInput,
  ModuleOutput,
  ModuleProvider,
  ModuleResource,
} from '../../api';
import { cellClass } from '../../components';

/**
 * The line a table shows when a list is empty.
 *
 * @returns The line a table shows when a list is empty.
 */
function Nothing({ children }: { children: string }): React.ReactElement {
  return (
    <p className="rounded-lg border border-dashed border-line px-4 py-6 text-center text-sm text-text-faint">
      {children}
    </p>
  );
}

/**
 * A small pill beside a name.
 *
 * @returns A small pill beside a name.
 */
function Tag({
  children,
  tone = 'neutral',
}: {
  children: string;
  tone?: 'neutral' | 'warning';
}): React.ReactElement {
  const classes =
    tone === 'warning'
      ? 'border-warning-line bg-warning-soft text-warning'
      : 'border-line bg-raised text-text-muted';
  return (
    <span
      className={`rounded-full border px-1.5 py-px text-[10px] font-medium ${classes}`}
    >
      {children}
    </span>
  );
}

/**
 * The inputs, required ones first, with type, default and description.
 *
 * @returns The inputs, required ones first, with type, default and description.
 */
export function InputsTable({
  inputs,
}: {
  inputs: readonly ModuleInput[];
}): React.ReactElement {
  if (inputs.length === 0) {
    return <Nothing>This module takes no inputs.</Nothing>;
  }
  return (
    <Table
      label="Inputs"
      rows={inputs}
      rowKey={(input) => input.name}
      columns={[
        {
          key: 'name',
          header: 'Name',
          cell: (input) => (
            <span className="flex flex-wrap items-center gap-1.5">
              <span className="font-mono text-xs text-text-strong">
                {input.name}
              </span>
              {input.required ? <Tag tone="warning">required</Tag> : null}
              {input.sensitive === true ? <Tag>sensitive</Tag> : null}
            </span>
          ),
        },
        {
          key: 'type',
          header: 'Type',
          cellClassName: cellClass('font-mono text-xs text-text-muted'),
          cell: (input) => (
            <pre className="whitespace-pre-wrap">{input.type ?? 'any'}</pre>
          ),
        },
        {
          key: 'default',
          header: 'Default',
          cellClassName: cellClass('font-mono text-xs text-text-muted'),
          cell: (input) =>
            input.default === null || input.default === undefined ? (
              <span className="font-sans text-text-faint">None</span>
            ) : (
              <pre className="max-w-xs overflow-x-auto whitespace-pre">
                {input.default}
              </pre>
            ),
        },
        {
          key: 'description',
          header: 'Description',
          cellClassName: cellClass('text-sm text-text'),
          cell: (input) => input.description ?? '',
        },
      ]}
    />
  );
}

/**
 * The outputs with their descriptions.
 *
 * @returns The outputs with their descriptions.
 */
export function OutputsTable({
  outputs,
}: {
  outputs: readonly ModuleOutput[];
}): React.ReactElement {
  if (outputs.length === 0) {
    return <Nothing>This module has no outputs.</Nothing>;
  }
  return (
    <Table
      label="Outputs"
      rows={outputs}
      rowKey={(output) => output.name}
      columns={[
        {
          key: 'name',
          header: 'Name',
          cell: (output) => (
            <span className="flex flex-wrap items-center gap-1.5">
              <span className="font-mono text-xs text-text-strong">
                {output.name}
              </span>
              {output.sensitive === true ? <Tag>sensitive</Tag> : null}
            </span>
          ),
        },
        {
          key: 'description',
          header: 'Description',
          cellClassName: cellClass('text-sm text-text'),
          cell: (output) => output.description ?? '',
        },
      ]}
    />
  );
}

/**
 * The resources the module declares, by type and name.
 *
 * @returns The resources the module declares, by type and name.
 */
export function ResourcesTable({
  resources,
}: {
  resources: readonly ModuleResource[];
}): React.ReactElement {
  if (resources.length === 0) {
    return <Nothing>This module declares no resources.</Nothing>;
  }
  return (
    <Table
      label="Resources"
      rows={resources}
      rowKey={(resource) => `${resource.type}.${resource.name}`}
      columns={[
        {
          key: 'type',
          header: 'Type',
          cellClassName: cellClass('font-mono text-xs text-text-strong'),
          cell: (resource) => resource.type,
        },
        {
          key: 'name',
          header: 'Name',
          cellClassName: cellClass('font-mono text-xs text-text-muted'),
          cell: (resource) => resource.name,
        },
      ]}
    />
  );
}

/**
 * The provider requirements with source and version constraint.
 *
 * @returns The provider requirements with source and version constraint.
 */
export function ProvidersTable({
  providers,
}: {
  providers: readonly ModuleProvider[];
}): React.ReactElement {
  if (providers.length === 0) {
    return <Nothing>This module declares no provider requirements.</Nothing>;
  }
  return (
    <Table
      label="Providers"
      rows={providers}
      rowKey={(provider) => provider.name}
      columns={[
        {
          key: 'name',
          header: 'Name',
          cellClassName: cellClass('font-mono text-xs text-text-strong'),
          cell: (provider) => provider.name,
        },
        {
          key: 'source',
          header: 'Source',
          cellClassName: cellClass('font-mono text-xs text-text-muted'),
          cell: (provider) => provider.source ?? '',
        },
        {
          key: 'version',
          header: 'Version',
          cellClassName: cellClass('font-mono text-xs text-text-muted'),
          cell: (provider) => provider.version ?? 'any',
        },
      ]}
    />
  );
}
