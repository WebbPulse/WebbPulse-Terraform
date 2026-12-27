/** Whether the signed in person holds the admin role, for hiding admin only navigation. */

import { useAuth } from '@webbpulse/auth/react';
import { isRecord } from '../api/contract';

/**
 * The `roles` claim of a JWT, or an empty list when it cannot be read.
 *
 * @param token - The token.
 * @returns The `roles` claim of a JWT, or an empty list when it cannot be read.
 */
export function rolesFromToken(token: string | null): string[] {
  const payload = token?.split('.')[1];
  if (payload === undefined || payload === '') {
    return [];
  }
  try {
    const padded = payload.replace(/-/g, '+').replace(/_/g, '/');
    const claims: unknown = JSON.parse(atob(padded));
    const roles = isRecord(claims) ? claims['roles'] : undefined;
    if (Array.isArray(roles)) {
      return roles.map(String);
    }
    return typeof roles === 'string' && roles !== '' ? [roles] : [];
  } catch {
    return [];
  }
}

/**
 * Whether a user record says it is an admin, for a loader that returns the flag.
 *
 * @param user - The user.
 * @returns Whether a user record says it is an admin, for a loader that returns the flag.
 */
function userIsAdmin(user: unknown): boolean {
  if (!isRecord(user)) {
    return false;
  }
  const roles = user['roles'];
  return (
    user['is_admin'] === true ||
    (Array.isArray(roles) && roles.includes('admin'))
  );
}

/**
 * Whether the session is an admin's.
 *
 * Only ever a hint for what the rail shows: every admin route is enforced by the
 * API's `admin` scope, so a wrong answer here hides a link or shows one that
 * answers 403, and grants nothing.
 *
 * @returns Whether the session is an admin's.
 */
export function useIsAdmin(): boolean {
  const { user, getAccessToken } = useAuth();
  return (
    userIsAdmin(user) || rolesFromToken(getAccessToken()).includes('admin')
  );
}
