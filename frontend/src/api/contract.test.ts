import { isResponseValidationError } from '@webbpulse/api-client';
import { describe, expect, it } from 'vitest';

import {
  aListedWorkspace,
  aRun,
  aVariable,
  aWorkspace,
} from '../test-helpers/fixtures';
import { mockFetch } from '../test-helpers/mockFetch';
import { TerraformApi, describeError } from './client';
import {
  ContractMismatchError,
  assertContract,
  contract,
  parseText,
} from './contract';

describe('contract parsers', () => {
  it('returns a conforming body unchanged', () => {
    const run = aRun('planned');
    expect(contract('Run')(run)).toBe(run);
  });

  it('accepts properties the schema does not name', () => {
    expect(() => {
      assertContract('Variable', { ...aVariable(), added_later: true });
    }).not.toThrow();
  });

  it('accepts null where the schema allows it', () => {
    expect(() => {
      assertContract('Workspace', aWorkspace({ run_role_arn: null }));
    }).not.toThrow();
  });

  it('names the path of a missing required property', () => {
    const { latest_change_at: _dropped, ...partial } = aListedWorkspace();
    expect(() => {
      assertContract('WorkspaceList', { items: [partial] });
    }).toThrow(
      new ContractMismatchError(
        'WorkspaceList',
        '$.items[0].latest_change_at',
        'a value'
      )
    );
  });

  it('rejects a value outside an enum through a reference', () => {
    expect(() => {
      assertContract('Run', { ...aRun('planned'), status: 'exploded' });
    }).toThrow(/at \$\.status:/);
  });

  it('rejects a wrong JSON type', () => {
    expect(() => {
      assertContract('Workspace', { ...aWorkspace(), name: 7 });
    }).toThrow(/at \$\.name: expected string/);
  });

  it('rejects a fraction where an integer is required', () => {
    expect(() => {
      assertContract('ApiKey', {
        key_id: 'k',
        name: 'agent',
        prefix: 'wpk_x',
        scopes: [],
        created_at: '2026-12-10T00:00:00Z',
        expires_at: 1.5,
      });
    }).toThrow(/at \$\.expires_at:/);
  });

  it('never puts a body value in the message', () => {
    const secret = 'wpk_secret_value';
    try {
      assertContract('ApiKeyCreated', { key: secret });
    } catch (error) {
      expect(String(error)).not.toContain(secret);
      return;
    }
    expect.unreachable();
  });

  it('parses text and refuses anything else', () => {
    expect(parseText('a,b\n')).toBe('a,b\n');
    expect(() => parseText({})).toThrow(TypeError);
  });
});

describe('TerraformApi response parsing', () => {
  /** An API over one canned workspaces route. */
  function apiReturning(body: unknown): TerraformApi {
    const transport = mockFetch({
      'GET /api/v1/workspaces': { body },
    });
    return new TerraformApi({
      baseUrl: 'https://api.test/api/v1',
      fetch: transport.fetch,
      retries: 0,
    });
  }

  it('returns a body that matches the contract', async () => {
    const result = await apiReturning({
      items: [aListedWorkspace()],
    }).listWorkspaces();
    expect(result.items[0]?.name).toBe('platform');
  });

  it('rejects a body that breaks the contract and renders the fallback', async () => {
    const error = await apiReturning({ items: [{ name: 'platform' }] })
      .listWorkspaces()
      .catch((thrown: unknown) => thrown);
    expect(isResponseValidationError(error)).toBe(true);
    expect(describeError(error)).toBe('The request failed. Please try again.');
  });
});
