/** The sign-in page: a password or passkey leg, then a second factor when the account has one. */

import { Button, Field } from '@webbpulse/ui';
import { useState } from 'react';
import {
  PASSKEY_FACTOR,
  TOTP_FACTOR,
  passkeysSupported,
  type PasskeySignInOutcome,
} from '@webbpulse/auth';
import {
  useAuthClient,
  usePasskeySignInButton,
  useSignInFlow,
} from '@webbpulse/auth/react';
import { useIdentityHandOff } from '@webbpulse/auth/react-router';
import {
  PASSKEY_AVAILABILITY_PATH,
  identityUrl,
  passkeyLoginAvailability,
} from '@webbpulse/discovery';

import { API_BASE_URL, identityOriginFrom } from '../api';
import { DEVICE_APPROVAL_PATH } from '../components/RequireAuth';
import { leaveForDeviceApproval } from '../components/deviceNavigation';
import { ErrorNotice, INPUT_CLASS, Mark } from '../components';
import { LegalFooter } from '../components/LegalFooter';

/** The identity routes whose sign-in hand-off this page honours. */
const HAND_OFF_PATHS: readonly string[] = [DEVICE_APPROVAL_PATH];

/**
 * Asks the identity service whether a passkey is a way in on this deployment.
 *
 * @returns Whether passkey sign-in is available, or unknown.
 */
function probePasskeyLogin(): Promise<'available' | 'unavailable' | 'unknown'> {
  return passkeyLoginAvailability(
    identityUrl(identityOriginFrom(API_BASE_URL), PASSKEY_AVAILABILITY_PATH)
  );
}

/** Props for {@link SignIn}. */
export interface SignInProps {
  /** Whether to arm passkey autofill on mount. Off in tests. */
  conditionalPasskey?: boolean;
}

/**
 * The sign-in form, with the second factor the first leg can ask for.
 *
 * The shared `useSignInFlow` holds the stages, the MFA ticket and the factor
 * list, so an account with a passkey can finish with it as well as with an
 * authenticator or recovery code.
 *
 * @param props - Whether to arm passkey autofill.
 * @returns The page.
 */
export function SignIn({
  conditionalPasskey = true,
}: SignInProps = {}): React.ReactElement {
  const client = useAuthClient();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [code, setCode] = useState('');
  const [passkeyError, setPasskeyError] = useState<unknown>(null);
  const handOff = useIdentityHandOff({
    handOffPaths: HAND_OFF_PATHS,
    identityOrigin: identityOriginFrom(API_BASE_URL),
  });

  const signedIn = (): void => {
    if (handOff?.reauthenticate) {
      leaveForDeviceApproval(handOff.returnTo);
    }
  };

  const flow = useSignInFlow({ onDone: signedIn });
  const { stage } = flow;
  const secondFactor = stage.kind === 'second-factor' ? stage : null;
  const error =
    passkeyError ?? (flow.message === null ? null : new Error(flow.message));

  const handlePasskey = (result: PasskeySignInOutcome): void => {
    if (!result.ok) {
      setPasskeyError(new Error(result.message));
      return;
    }
    setPasskeyError(null);
    if (result.kind === 'mfa-required') {
      flow.beginSecondFactor({ ticket: result.ticket });
    } else {
      signedIn();
    }
  };

  const passkey = usePasskeySignInButton({
    client,
    probe: probePasskeyLogin,
    email,
    conditional: conditionalPasskey,
    onResult: handlePasskey,
    onError: setPasskeyError,
  });

  const offersCode = secondFactor?.factors.includes(TOTP_FACTOR) ?? false;
  const offersPasskey =
    (secondFactor?.factors.includes(PASSKEY_FACTOR) ?? false) &&
    passkeysSupported();

  return (
    <div className="flex min-h-screen items-center justify-center px-4 py-10">
      <div className="w-full max-w-sm">
        <div className="mb-6 flex items-center gap-2.5">
          <Mark className="size-7 text-xs" />
          <h1 className="text-base font-semibold text-text-strong">
            WebbPulse Terraform
          </h1>
        </div>
        <div className="space-y-4 rounded-lg border border-line bg-panel p-6 shadow-sm">
          <div>
            <h2 className="text-sm font-medium text-text-strong">
              {secondFactor === null ? 'Sign in' : 'Second factor'}
            </h2>
            <p className="mt-0.5 text-xs text-text-faint">
              {secondFactor === null
                ? 'Use the account your administrator gave you, or a passkey you added to it.'
                : offersCode
                  ? 'Enter the code from your authenticator app, or a recovery code.'
                  : 'Confirm with the passkey you added to this account.'}
            </p>
          </div>
          <ErrorNotice error={error} />
          {secondFactor === null ? (
            <form
              className="space-y-3"
              onSubmit={(event) => {
                event.preventDefault();
                setPasskeyError(null);
                void flow.submitPassword(email, password);
              }}
            >
              <Field label="Email">
                {(control) => (
                  <input
                    {...control}
                    type="email"
                    required
                    autoFocus
                    autoComplete={
                      passkey.conditional ? 'username webauthn' : 'username'
                    }
                    value={email}
                    onChange={(event) => {
                      setEmail(event.target.value);
                    }}
                    className={INPUT_CLASS}
                  />
                )}
              </Field>
              <Field label="Password">
                {(control) => (
                  <input
                    {...control}
                    type="password"
                    required
                    autoComplete="current-password"
                    value={password}
                    onChange={(event) => {
                      setPassword(event.target.value);
                    }}
                    className={INPUT_CLASS}
                  />
                )}
              </Field>
              <Button
                type="submit"
                variant="primary"
                loading={flow.busy}
                busyLabel="Signing in"
                className="w-full"
              >
                Sign in
              </Button>
              {passkey.offered ? (
                <>
                  <div
                    aria-hidden="true"
                    className="flex items-center gap-3 text-xs text-text-faint"
                  >
                    <span className="h-px flex-1 bg-line" />
                    or
                    <span className="h-px flex-1 bg-line" />
                  </div>
                  <Button
                    variant="outline"
                    className="w-full"
                    loading={passkey.busy}
                    busyLabel="Waiting for your passkey"
                    disabled={flow.busy}
                    onClick={() => {
                      setPasskeyError(null);
                      void passkey.signIn();
                    }}
                  >
                    Sign in with passkey
                  </Button>
                </>
              ) : null}
            </form>
          ) : (
            <div className="space-y-3">
              {offersCode ? (
                <form
                  className="space-y-3"
                  onSubmit={(event) => {
                    event.preventDefault();
                    void flow.submitCode(code);
                  }}
                >
                  <Field label="Authentication or recovery code">
                    {(control) => (
                      <input
                        {...control}
                        inputMode="numeric"
                        required
                        autoFocus
                        autoComplete="one-time-code"
                        value={code}
                        onChange={(event) => {
                          setCode(event.target.value);
                        }}
                        className={`${INPUT_CLASS} font-mono tracking-widest`}
                      />
                    )}
                  </Field>
                  <Button
                    type="submit"
                    variant="primary"
                    loading={flow.busy}
                    busyLabel="Verifying"
                    className="w-full"
                  >
                    Verify
                  </Button>
                </form>
              ) : null}
              {offersPasskey ? (
                <Button
                  variant={offersCode ? 'outline' : 'primary'}
                  className="w-full"
                  loading={flow.busy && !offersCode}
                  busyLabel="Waiting for your passkey"
                  disabled={flow.busy}
                  onClick={() => {
                    void flow.submitPasskey();
                  }}
                >
                  Use a passkey
                </Button>
              ) : null}
              <Button
                variant="ghost"
                className="w-full"
                onClick={() => {
                  flow.restart();
                  setCode('');
                  setPasskeyError(null);
                }}
              >
                Back
              </Button>
            </div>
          )}
        </div>
        <LegalFooter className="mt-6" />
      </div>
    </div>
  );
}
