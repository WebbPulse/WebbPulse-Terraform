import { act, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { prefetchPolledQuery } from '@webbpulse/api-client/react';
import { useAuth } from '@webbpulse/auth/react';

import {
  renderWithAuth,
  signedInAuthClient,
} from '../test-helpers/renderWithAuth';
import { ClearCacheOnUserChange } from './ClearCacheOnUserChange';
import { identityKeyOf } from './identityKey';

const KEY = ['workspaces', 'list'];

/** Shows the signed-in email and a sign-out button, as the layout does. */
function Harness(): React.ReactElement {
  const { logout, user } = useAuth();
  return (
    <>
      <ClearCacheOnUserChange />
      <p>{identityKeyOf(user) ?? 'signed out'}</p>
      <button type="button" onClick={() => void logout()}>
        Sign out
      </button>
    </>
  );
}

describe('ClearCacheOnUserChange', () => {
  it('drops the previous user cached reads on sign-out', async () => {
    const fetcher = vi.fn(() => Promise.resolve(['ws-of-first-user']));
    renderWithAuth(<Harness />, signedInAuthClient());
    await screen.findByText('email:engineer@webbpulse.com');

    await prefetchPolledQuery(KEY, fetcher);
    await prefetchPolledQuery(KEY, fetcher);
    expect(fetcher).toHaveBeenCalledTimes(1);

    act(() => {
      screen.getByRole('button', { name: 'Sign out' }).click();
    });
    await screen.findByText('signed out');

    await prefetchPolledQuery(KEY, fetcher);
    await waitFor(() => {
      expect(fetcher).toHaveBeenCalledTimes(2);
    });
  });

  it('keeps cached reads while the same user stays signed in', async () => {
    const fetcher = vi.fn(() => Promise.resolve(['ws']));
    renderWithAuth(<Harness />, signedInAuthClient());
    await screen.findByText('email:engineer@webbpulse.com');

    await prefetchPolledQuery(KEY, fetcher);
    await prefetchPolledQuery(KEY, fetcher);

    expect(fetcher).toHaveBeenCalledTimes(1);
  });
});

describe('identityKeyOf', () => {
  it('prefers the id, falls back to the email, and is null otherwise', () => {
    expect(identityKeyOf({ id: 'u_1', email: 'a@b.c' })).toBe('id:u_1');
    expect(identityKeyOf({ email: 'a@b.c' })).toBe('email:a@b.c');
    expect(identityKeyOf({})).toBeNull();
    expect(identityKeyOf(null)).toBeNull();
  });
});
