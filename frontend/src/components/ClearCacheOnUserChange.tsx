/** Empties the polled query cache whenever the signed-in identity changes. */

import { useEffect, useRef } from 'react';
import { clearPolledQueryCache } from '@webbpulse/api-client/react';
import { useAuth } from '@webbpulse/auth/react';

import { identityKeyOf } from './identityKey';

/**
 * Clears every cached polled read once a signed-in user signs out or is
 * replaced by another user, so the next person on this browser never sees
 * the previous user's projects, workspaces or runs. Renders nothing.
 *
 * @returns Null.
 */
export function ClearCacheOnUserChange(): null {
  const { user } = useAuth();
  const identity = identityKeyOf(user);
  const previous = useRef<string | null>(identity);

  useEffect(() => {
    if (previous.current !== null && previous.current !== identity) {
      clearPolledQueryCache();
    }
    previous.current = identity;
  }, [identity]);

  return null;
}
