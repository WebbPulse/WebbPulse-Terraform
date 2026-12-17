import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';

import { TerraformApi } from '../../../api';
import { StepUpBoundary } from '../../../components';
import { aWorkspace } from '../../../test-helpers/fixtures';
import {
  jsonResponse,
  renderWithAuth,
} from '../../../test-helpers/renderWithAuth';
import { RunApiAccessSettings } from './RunApiAccessSettings';

const WORKSPACE_ID = 'ws-01J000000000000000000000';
const GOOD_CODE = '123456';

/**
 * An unsigned JWT whose claims carry the admin role, as the identity service issues one.
 *
 * @returns The token.
 */
function adminToken(): string {
  const encode = (value: object): string =>
    btoa(JSON.stringify(value))
      .replace(/\+/g, '-')
      .replace(/\//g, '_')
      .replace(/=+$/, '');
  return `${encode({ alg: 'none' })}.${encode({ roles: ['admin'] })}.sig`;
}

/**
 * The refusal the control plane answers a stale sign-in with.
 *
 * @returns The 401 response.
 */
function stepUpRequired(): Response {
  return new Response(
    JSON.stringify({
      success: false,
      status: 401,
      message: 'Confirm your password to continue.',
      error_code: 'STEP_UP_REQUIRED',
      max_age: 900,
      request_id: 'r-test',
    }),
    {
      status: 401,
      headers: {
        'content-type': 'application/json',
        'www-authenticate':
          'Bearer error="insufficient_user_authentication", max_age=900',
      },
    }
  );
}

/**
 * A fake backend whose workspace PATCH refuses until an authenticator code is confirmed.
 *
 * @returns The stub `fetch` and the PATCH bodies it received.
 */
function backend(): {
  fetch: typeof globalThis.fetch;
  patches: unknown[];
} {
  const patches: unknown[] = [];
  let steppedUp = false;
  const fetch: typeof globalThis.fetch = (input, init) => {
    const url =
      typeof input === 'string'
        ? input
        : input instanceof URL
          ? input.href
          : input.url;
    const path = new URL(url).pathname;
    if (path.endsWith('/auth/refresh')) {
      return Promise.resolve(
        jsonResponse({ access_token: adminToken(), expires_in: 3600 })
      );
    }
    if (path.endsWith('/auth/step-up')) {
      const raw = typeof init?.body === 'string' ? init.body : '{}';
      const body = JSON.parse(raw) as { code?: string };
      if (body.code !== GOOD_CODE) {
        return Promise.resolve(jsonResponse({}, 401));
      }
      steppedUp = true;
      return Promise.resolve(
        jsonResponse({ access_token: adminToken(), expires_in: 600 })
      );
    }
    if (path === `/api/v1/workspaces/${WORKSPACE_ID}`) {
      const raw = typeof init?.body === 'string' ? init.body : '{}';
      patches.push(JSON.parse(raw));
      return Promise.resolve(
        steppedUp
          ? jsonResponse(
              aWorkspace({ run_api_token_scopes: ['workspaces:read'] })
            )
          : stepUpRequired()
      );
    }
    return Promise.resolve(jsonResponse({}, 404));
  };
  return { fetch, patches };
}

/**
 * Mounts the section inside the step-up gate, sharing the API's own auth client.
 *
 * @returns The PATCH bodies the backend received.
 */
function mount(): { patches: unknown[] } {
  const { fetch, patches } = backend();
  const api = new TerraformApi({
    baseUrl: 'https://api.test/api/v1',
    fetch,
    retries: 0,
  });
  renderWithAuth(
    <StepUpBoundary api={api}>
      <RunApiAccessSettings
        workspace={aWorkspace()}
        queryKey="workspace"
        api={api}
      />
    </StepUpBoundary>,
    api.getAuthClient()
  );
  return { patches };
}

/**
 * Ticks `workspaces:read` and presses save, as an admin would.
 *
 * @param user - The user event session.
 */
async function grantRead(
  user: ReturnType<typeof userEvent.setup>
): Promise<void> {
  const form = screen.getByRole('form', { name: 'Run API access' });
  const box = within(form).getByRole('checkbox', { name: 'workspaces:read' });
  await waitFor(() => {
    expect(box).toBeEnabled();
  });
  await user.click(box);
  await user.click(
    within(form).getByRole('button', { name: 'Save run API access' })
  );
}

describe('RunApiAccessSettings step-up', () => {
  it('asks for a recent sign-in on save and replays the change once', async () => {
    const user = userEvent.setup();
    const { patches } = mount();

    await grantRead(user);
    await screen.findByRole('dialog', { name: 'Confirm it is you' });
    await user.type(screen.getByLabelText('Authenticator code'), GOOD_CODE);
    await user.click(screen.getByRole('button', { name: 'Confirm code' }));

    expect(await screen.findByText('Saved.')).toBeInTheDocument();
    expect(patches).toEqual([
      { run_api_token_scopes: ['workspaces:read'] },
      { run_api_token_scopes: ['workspaces:read'] },
    ]);
  });

  it('says nothing was saved when the prompt is cancelled', async () => {
    const user = userEvent.setup();
    const { patches } = mount();

    await grantRead(user);
    await screen.findByRole('dialog', { name: 'Confirm it is you' });
    await user.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.queryByText('Saved.')).not.toBeInTheDocument();
    expect(patches).toHaveLength(1);
  });
});
