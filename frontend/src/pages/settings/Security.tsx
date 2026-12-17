/** Account security: manage passkeys, turn an authenticator app on or off and replace its recovery codes. */

import { Button, Field } from '@webbpulse/ui';
import { useCallback, useMemo, useState } from 'react';
import type { AuthClient } from '@webbpulse/auth';
import { useTotpPanel } from '@webbpulse/auth/panels';
import { useAuthClient } from '@webbpulse/auth/react';
import { qrCodeSvgPath } from '@webbpulse/qrcode';

import { CopyButton, INPUT_CLASS, PageHeader } from '../../components';
import { PasskeysSection } from './PasskeysSection';

/** The page's crumbs, the page itself left to the title. */
const CRUMBS = [{ label: 'Account' }] as const;

/** The sentence for each refusal the identity service may leave without one. */
export const REASON_FALLBACKS: Readonly<Record<string, string>> = {
  'invalid-code': 'That code is not valid. Check the app and try again.',
  'already-enabled':
    'This account already has an authenticator app. Turn it off before adding another.',
  'no-pending-enrolment':
    'That setup is no longer pending. Start again for a new key.',
  'rate-limited': 'Too many attempts. Wait a few minutes and try again.',
  'request-failed': 'That request could not be completed. Try again.',
  unavailable: 'Authenticator apps are not available on this deployment.',
};

/** The refusal shape every MFA call can resolve to. */
interface Refusal {
  ok: false;
  reason: string;
  message: string;
  retryAfter?: number | undefined;
}

/**
 * The sentence for a refusal, preferring the server's own.
 *
 * @param refusal - The refusal.
 * @returns The sentence for a refusal, preferring the server's own.
 */
export function refusalMessage(refusal: Omit<Refusal, 'ok'>): string {
  const base =
    refusal.message.trim() !== ''
      ? refusal.message
      : (REASON_FALLBACKS[refusal.reason] ?? 'That request was refused.');
  return refusal.reason === 'rate-limited' && refusal.retryAfter !== undefined
    ? `${base} Try again in ${refusal.retryAfter} seconds.`
    : base;
}

/**
 * Whether an MFA outcome is a refusal carrying a reason and a message.
 *
 * @param outcome - The outcome an MFA call resolved to.
 * @returns Whether the outcome is a refusal.
 */
function isRefusal(outcome: { ok: boolean }): outcome is Refusal {
  return (
    !outcome.ok &&
    'reason' in outcome &&
    typeof outcome.reason === 'string' &&
    'message' in outcome &&
    typeof outcome.message === 'string'
  );
}

/**
 * Runs one MFA call, giving any refusal a sentence to show. A failed request
 * resolves to a `request-failed` refusal; only an ended session throws.
 *
 * @param call - The MFA call to run.
 * @returns The call's outcome, with a sentence on any refusal.
 */
async function described<T extends { ok: boolean }>(
  call: () => Promise<T>
): Promise<T> {
  const outcome = await call();
  return isRefusal(outcome)
    ? { ...outcome, message: refusalMessage(outcome) }
    : outcome;
}

/** The sentence shown when an MFA call throws because the session is over. */
const SESSION_ENDED_MESSAGE =
  'Your session has ended. Sign in again to continue.';

/**
 * Runs MFA panel actions so one that throws, which only an ended session or a
 * rejected token does now, shows a sentence instead of rejecting unhandled.
 *
 * @returns The sentence from the last action that threw, or null, and `settle`,
 * which runs an action and records that sentence if it throws.
 */
function useSettledActions(): {
  thrown: string | null;
  settle: (action: () => Promise<void>) => void;
} {
  const [thrown, setThrown] = useState<string | null>(null);
  const settle = useCallback((action: () => Promise<void>): void => {
    setThrown(null);
    action().catch(() => {
      setThrown(SESSION_ENDED_MESSAGE);
    });
  }, []);
  return { thrown, settle };
}

/**
 * The client seen through a proxy that answers the named methods from
 * `overrides` and everything else from the client itself, bound to it so the
 * class's private state stays reachable.
 *
 * @param client - The auth client.
 * @param overrides - The methods to answer in its place.
 * @returns The client with those methods replaced.
 */
function withOverrides(
  client: AuthClient<unknown>,
  overrides: Partial<AuthClient<unknown>>
): AuthClient<unknown> {
  return new Proxy(client, {
    get(target, property): unknown {
      const override: unknown = Reflect.get(overrides, property);
      if (override !== undefined) {
        return override;
      }
      const value: unknown = Reflect.get(target, property, target);
      if (typeof value !== 'function') {
        return value;
      }
      return (...args: unknown[]): unknown => {
        const result: unknown = Reflect.apply(value, target, args);
        return result;
      };
    },
  });
}

/**
 * The client with every MFA refusal carrying a sentence.
 *
 * @param client - The auth client.
 * @returns The client with every MFA refusal carrying a sentence.
 */
function useDescribedClient(client: AuthClient<unknown>): AuthClient<unknown> {
  return useMemo(() => {
    const overrides: Partial<AuthClient<unknown>> = {
      enrolTotp: () => described(() => client.enrolTotp()),
      activateTotp: (input) => described(() => client.activateTotp(input)),
      disableTotp: (input) => described(() => client.disableTotp(input)),
      regenerateRecoveryCodes: (input) =>
        described(() => client.regenerateRecoveryCodes(input)),
    };
    return withOverrides(client, overrides);
  }, [client]);
}

/**
 * The provisioning URI as a QR code, with the setup key under it.
 *
 * @returns The provisioning URI as a QR code, with the setup key under it.
 */
function ProvisioningQr({
  uri,
  secret,
}: {
  uri: string;
  secret: string;
}): React.ReactElement {
  let drawing: { path: string; viewBox: string } | null;
  try {
    drawing = qrCodeSvgPath(uri);
  } catch {
    drawing = null;
  }
  return (
    <div className="space-y-3">
      {drawing === null ? (
        <p className="text-sm text-text-muted">
          This setup is too long to draw as a QR code. Enter the key below by
          hand.
        </p>
      ) : (
        <svg
          role="img"
          aria-label="QR code for the authenticator app"
          viewBox={drawing.viewBox}
          className="size-48 rounded-md bg-white p-2"
          shapeRendering="crispEdges"
        >
          <path d={drawing.path} fill="#000000" />
        </svg>
      )}
      <div className="text-sm">
        <p className="text-text-muted">Setup key</p>
        <div className="mt-1 flex items-center gap-2">
          <code
            data-testid="totp-secret"
            className="flex-1 rounded-md border border-line bg-raised px-2.5 py-1.5 font-mono text-xs break-all text-text-strong"
          >
            {secret}
          </code>
          <CopyButton value={secret} subject="setup key" />
        </div>
        <p className="mt-2 text-xs text-text-faint">
          Scan the code or enter the key by hand. It is shown once and cannot be
          read back.
        </p>
      </div>
    </div>
  );
}

/**
 * The one time recovery codes, behind an explicit confirmation.
 *
 * @returns The one time recovery codes, behind an explicit confirmation.
 */
function RecoveryCodes({
  codes,
  onConfirm,
}: {
  codes: string[];
  onConfirm: () => void;
}): React.ReactElement {
  const [saved, setSaved] = useState(false);
  return (
    <section className="space-y-4 rounded-lg border border-line bg-panel p-4">
      <div>
        <h2 className="text-sm font-medium text-text-strong">Recovery codes</h2>
        <p className="mt-1 text-sm text-text-muted">
          Keep these somewhere you can reach without your phone. Each works
          once, in the same field as an app code. They are shown only now.
        </p>
      </div>
      <ul
        data-testid="recovery-codes"
        className="grid grid-cols-1 gap-2 rounded-md bg-raised p-3 sm:grid-cols-2"
      >
        {codes.map((code) => (
          <li key={code} className="font-mono text-sm text-text-strong">
            {code}
          </li>
        ))}
      </ul>
      <CopyButton
        value={codes.join('\n')}
        label="Copy codes"
        variant="outline"
      />
      <label className="flex items-center gap-2 text-sm text-text-muted">
        <input
          type="checkbox"
          checked={saved}
          onChange={(event) => {
            setSaved(event.target.checked);
          }}
        />
        I have saved these codes
      </label>
      <Button variant="primary" onClick={onConfirm} disabled={!saved}>
        Done
      </Button>
    </section>
  );
}

/** Props for {@link CodePrompt}. */
interface CodePromptProps {
  title: string;
  hint: string;
  submitLabel: string;
  busy: boolean;
  code: string;
  onCodeChange: (code: string) => void;
  onSubmit: () => void;
  onCancel: () => void;
}

/**
 * A small form that takes one code and runs an action with it.
 *
 * @returns A small form that takes one code and runs an action with it.
 */
function CodePrompt({
  title,
  hint,
  submitLabel,
  busy,
  code,
  onCodeChange,
  onSubmit,
  onCancel,
}: CodePromptProps): React.ReactElement {
  return (
    <form
      className="space-y-3 rounded-lg border border-line bg-panel p-4"
      onSubmit={(event) => {
        event.preventDefault();
        onSubmit();
      }}
    >
      <h2 className="text-sm font-medium text-text-strong">{title}</h2>
      <Field label="Authenticator or recovery code" hint={hint}>
        {(control) => (
          <input
            {...control}
            type="text"
            inputMode="text"
            autoComplete="one-time-code"
            className={INPUT_CLASS}
            value={code}
            required
            disabled={busy}
            onChange={(event) => {
              onCodeChange(event.target.value);
            }}
          />
        )}
      </Field>
      <div className="flex gap-2">
        <Button
          busyLabel="Working"
          type="submit"
          variant="primary"
          loading={busy}
        >
          {submitLabel}
        </Button>
        <Button variant="ghost" onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
      </div>
    </form>
  );
}

/**
 * The account security page.
 *
 * @returns The account security page.
 */
export function Security(): React.ReactElement {
  const authClient = useAuthClient();
  const client = useDescribedClient(authClient);
  const totp = useTotpPanel({
    client,
    messages: {
      disabled: 'The authenticator app is off and its recovery codes are void.',
      saved: 'The authenticator app is on. Sign-in now asks for a code.',
    },
  });
  const { factor, step, prompt, code, busy, notice, setCode } = totp;
  const { thrown, settle } = useSettledActions();
  const error = totp.error ?? thrown;

  const status =
    factor === 'enabled'
      ? 'An authenticator app is on for this account.'
      : factor === 'disabled'
        ? 'No authenticator app is on for this account.'
        : 'Sign-in asks for a code once an authenticator app is on. This page shows only what it has changed since it opened.';

  return (
    <div className="max-w-xl space-y-6">
      <PageHeader
        title="Security"
        crumbs={CRUMBS}
        description="Passkeys to sign in without a password, and a second factor for password sign-in: a six digit code from an authenticator app, with one time recovery codes as a fallback."
      />
      <PasskeysSection client={authClient} />
      <h2 className="text-sm font-medium text-text-strong">
        Authenticator app
      </h2>
      {error === null ? null : (
        <p
          role="alert"
          className="rounded-md border border-danger-line bg-danger-soft px-3 py-2 text-sm text-danger"
        >
          {error}
        </p>
      )}
      {notice === null ? null : (
        <p
          role="status"
          className="rounded-md border border-line bg-accent-soft px-3 py-2 text-sm text-text-strong"
        >
          {notice}
        </p>
      )}
      <p data-testid="factor-status" className="text-sm text-text-muted">
        {status}
      </p>
      {step.kind === 'codes' ? (
        <RecoveryCodes codes={step.codes} onConfirm={totp.acknowledgeCodes} />
      ) : step.kind === 'scanning' ? (
        <div className="space-y-4">
          <ProvisioningQr uri={step.provisioningUri} secret={step.secret} />
          <CodePrompt
            title="Confirm the app"
            hint="Enter the code the app shows now. This turns the factor on and issues recovery codes."
            submitLabel="Turn on"
            busy={busy}
            code={code}
            onCodeChange={setCode}
            onSubmit={() => {
              settle(totp.activate);
            }}
            onCancel={totp.reset}
          />
        </div>
      ) : prompt === 'disable' ? (
        <CodePrompt
          title="Turn off the authenticator app"
          hint="Enter a current app code or a recovery code. Every recovery code is voided too."
          submitLabel="Turn off"
          busy={busy}
          code={code}
          onCodeChange={setCode}
          onSubmit={() => {
            settle(totp.disable);
          }}
          onCancel={totp.reset}
        />
      ) : prompt === 'regenerate' ? (
        <CodePrompt
          title="Generate new recovery codes"
          hint="Enter a current app code or a remaining recovery code. The new set replaces the old one."
          submitLabel="Generate"
          busy={busy}
          code={code}
          onCodeChange={setCode}
          onSubmit={() => {
            settle(totp.regenerate);
          }}
          onCancel={totp.reset}
        />
      ) : (
        <div className="flex flex-wrap gap-2">
          <Button
            busyLabel="Working"
            variant="primary"
            loading={busy}
            onClick={() => {
              settle(totp.enrol);
            }}
          >
            Set up an authenticator app
          </Button>
          <Button
            variant="outline"
            onClick={() => {
              totp.ask('regenerate');
            }}
            disabled={busy}
          >
            New recovery codes
          </Button>
          <Button
            variant="destructive-outline"
            onClick={() => {
              totp.ask('disable');
            }}
            disabled={busy}
          >
            Turn off
          </Button>
        </div>
      )}
    </div>
  );
}
