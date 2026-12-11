/** The API keys page's model: expiry choices, key status and the caller's scopes. */

import type { ApiKey } from '../../api';
import { isRecord } from '../../api/contract';

/** The refetch key for the key list. */
export const API_KEYS_KEY = 'api-keys';

/** The expiry a new key starts with, in days. The API's own default. */
export const DEFAULT_EXPIRY_DAYS = 90;

/** The expiries offered, in days. The API refuses anything past 365. */
export const EXPIRY_CHOICES: readonly number[] = [7, 30, 60, 90, 180, 365];

/** The select value for a key that never expires. */
export const NO_EXPIRY = 'never';

/**
 * The expiry part of a create request for a choice from the select.
 *
 * @param choice - Days until expiry, or {@link NO_EXPIRY}.
 * @param now - The current time in epoch milliseconds.
 * @returns The `expires_at` or `no_expiry` body fragment.
 */
export function expiryBody(
  choice: number | typeof NO_EXPIRY,
  now: number = Date.now()
): { expires_at: string } | { no_expiry: true } {
  return choice === NO_EXPIRY
    ? { no_expiry: true }
    : { expires_at: expiryFrom(choice, now) };
}

/**
 * The `scope` claim of a JWT, split, or an empty list when it cannot be read.
 *
 * @param token - The access token, or null when signed out.
 * @returns The scopes the token carries.
 */
export function scopesFromToken(token: string | null): string[] {
  const payload = token?.split('.')[1];
  if (payload === undefined || payload === '') {
    return [];
  }
  try {
    const padded = payload.replace(/-/g, '+').replace(/_/g, '/');
    const claims: unknown = JSON.parse(atob(padded));
    const scope = isRecord(claims) ? claims['scope'] : undefined;
    return typeof scope === 'string'
      ? scope.split(' ').filter((entry) => entry !== '')
      : [];
  } catch {
    return [];
  }
}

/**
 * Where a key stands now, from its revocation and expiry.
 *
 * @param key - The stored key.
 * @param now - The current time in epoch milliseconds.
 * @returns Whether the key is active, revoked or expired.
 */
export function keyStatus(
  key: ApiKey,
  now: number = Date.now()
): 'active' | 'revoked' | 'expired' {
  if (key.revoked_at !== null && key.revoked_at !== undefined) {
    return 'revoked';
  }
  if (
    key.expires_at !== null &&
    key.expires_at !== undefined &&
    key.expires_at * 1000 <= now
  ) {
    return 'expired';
  }
  return 'active';
}

/**
 * The ISO expiry `days` from `now`.
 *
 * @param days - Days until expiry.
 * @param now - The current time in epoch milliseconds.
 * @returns The expiry as an ISO 8601 string.
 */
export function expiryFrom(days: number, now: number = Date.now()): string {
  return new Date(now + days * 86_400_000).toISOString();
}
