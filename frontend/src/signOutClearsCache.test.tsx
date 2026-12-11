import { act, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { prefetchPolledQuery } from '@webbpulse/api-client/react';
import { useAuth } from '@webbpulse/auth/react';

import {
  renderWithAuth,
  signedInAuthClient,
} from './test-helpers/renderWithAuth';

const KEY = ['workspaces', 'list'];

/**
 * Shows whether a user is signed in and a sign-out button, as the layout does.
 *
 * @returns The harness element.
 */
function Harness(): React.ReactElement {
  const { logout, user } = useAuth();
  return (
    <>
      <p>{user === null ? 'signed out' : 'signed in'}</p>
      <button type="button" onClick={() => void logout()}>
        Sign out
      </button>
    </>
  );
}

describe('AuthProvider identity cache clearing', () => {
  it('drops the previous user cached reads on sign-out', async () => {
    const fetcher = vi.fn(() => Promise.resolve(['ws-of-first-user']));
    renderWithAuth(<Harness />, signedInAuthClient());
    await screen.findByText('signed in');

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
    await screen.findByText('signed in');

    await prefetchPolledQuery(KEY, fetcher);
    await prefetchPolledQuery(KEY, fetcher);

    expect(fetcher).toHaveBeenCalledTimes(1);
  });
});
