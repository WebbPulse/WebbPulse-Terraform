/** The route guards every authenticated and every guest route sits behind. */

import { Spinner } from '@webbpulse/ui';
import {
  RequireAuth as RequireSession,
  RequireGuest as RequireNoSession,
} from '@webbpulse/auth/react-router';
import type { ReactNode } from 'react';

import { API_BASE_URL, identityOriginFrom } from '../api';
import { leaveForDeviceApproval } from './deviceNavigation';

/** Where the identity service serves the `wp-tf login` approval page. */
export const DEVICE_APPROVAL_PATH = '/api/auth/device';

/** The sign-in route, which no return path may point back at. */
const SIGN_IN_PATH = '/sign-in';

/** Where a signed in visitor lands when nothing names a return path. */
const HOME_PATH = '/workspaces';

/** Props for {@link RequireAuth} and {@link RequireGuest}. */
export interface RequireAuthProps {
  children: ReactNode;
}

/**
 * The full screen spinner a guard shows while the session settles.
 *
 * @param props - The spinner's accessible label.
 * @returns The spinner, centred.
 */
function SessionSpinner({ label }: { label: string }): React.ReactElement {
  return (
    <div className="flex min-h-screen items-center justify-center">
      <Spinner label={label} />
    </div>
  );
}

/**
 * Holds a route back until the session has settled, then redirects an
 * anonymous visitor to the sign-in page, remembering where they were headed.
 *
 * The shared guard gates its spinner on `isLoading` and its redirect on
 * `!isAuthenticated`, never `isBusy`, so a later token call does not unmount
 * the tree.
 *
 * @param props - The guarded content.
 * @returns The content, the spinner or a redirect.
 */
export function RequireAuth({ children }: RequireAuthProps): ReactNode {
  return (
    <RequireSession
      signInPath={SIGN_IN_PATH}
      fallback={<SessionSpinner label="Restoring your session" />}
    >
      {children}
    </RequireSession>
  );
}

/**
 * Holds a guest route back until the session settles once, then sends a signed
 * in visitor on to the page they were headed for, or the workspaces list.
 *
 * A `wp-tf login` approval hand-off goes back to the identity service's
 * approval page instead, in a full navigation since it is not an app route.
 * With `prompt=login` the form stays up even for a signed in visitor, because
 * the approval needs a fresh sign-in, and the sign-in page sends them on. The
 * redirect waits on `!isBusy`, so a second sign-in leg in flight keeps the
 * form, and the MFA ticket it holds, mounted.
 *
 * @param props - The guarded content.
 * @returns The content, the spinner or a redirect.
 */
export function RequireGuest({ children }: RequireAuthProps): ReactNode {
  return (
    <RequireNoSession
      home={HOME_PATH}
      signInPath={SIGN_IN_PATH}
      handOffPaths={[DEVICE_APPROVAL_PATH]}
      identityOrigin={identityOriginFrom(API_BASE_URL)}
      onHandOff={leaveForDeviceApproval}
      fallback={<SessionSpinner label="Checking your session" />}
    >
      {children}
    </RequireNoSession>
  );
}
