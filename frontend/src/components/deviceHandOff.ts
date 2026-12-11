/** The `wp-tf login` device approval hand-off a sign-in URL can carry. */

import { identityReturnUrl } from '@webbpulse/auth';
import { useMemo } from 'react';
import { useLocation } from 'react-router-dom';

import { API_BASE_URL, identityOriginFrom } from '../api';

/** Where the identity service serves the `wp-tf login` approval page. */
export const DEVICE_APPROVAL_PATH = '/api/auth/device';

/** What a sign-in hand-off from the device approval page asks for. */
export interface DeviceHandOff {
  /** The approval page to send the browser back to once signed in. */
  returnTo: string;
  /** Whether a fresh sign-in is required even with a live session. */
  reauthenticate: boolean;
}

/**
 * The device approval hand-off a sign-in URL carries, or null.
 *
 * The approval page sends a browser here with `returnTo`, and with
 * `prompt=login` when its session is too old to approve. Only the approval
 * page on the identity origin is honoured, with its query and nothing else,
 * so the parameter cannot be used to bounce a visitor anywhere else.
 *
 * @param search - The page's query string.
 * @param identityOrigin - The origin the approval page must sit on.
 * @param pageOrigin - The SPA's own origin.
 * @returns The hand-off, or null when the URL carries none.
 */
export function deviceHandOff(
  search: string,
  identityOrigin: string,
  pageOrigin: string = window.location.origin
): DeviceHandOff | null {
  const params = new URLSearchParams(search);
  const returnTo = identityReturnUrl(params.get('returnTo'), {
    identityOrigin,
    path: DEVICE_APPROVAL_PATH,
    pageOrigin,
  });
  if (returnTo === null) {
    return null;
  }
  return {
    returnTo,
    reauthenticate: params.get('prompt') === 'login',
  };
}

/**
 * The `wp-tf login` approval hand-off in the current URL, or null. Memoised on
 * the query string, so effects keyed on it run once per hand-off.
 *
 * @returns The hand-off, or null.
 */
export function useDeviceHandOff(): DeviceHandOff | null {
  const { search } = useLocation();
  return useMemo(
    () => deviceHandOff(search, identityOriginFrom(API_BASE_URL)),
    [search]
  );
}
