/** The one "Confirm it is you" prompt every step-up gated action goes through. */

import { Button, Dialog, Field } from '@webbpulse/ui';
import { useEffect, useState, type ReactNode } from 'react';
import { passkeysSupported } from '@webbpulse/auth';
import {
  useStepUp,
  useStepUpDialog,
  type StepUpDialogState,
  type StepUpFactor,
} from '@webbpulse/auth/react';

import { api as defaultApi, type TerraformApi } from '../api';
import { INPUT_CLASS } from './inputClass';
import { SegmentedControl, type Segment } from './SegmentedControl';
import { STEP_UP_FACTOR_KEY, confirmationWindow } from './stepUp';

/** Props for {@link StepUpBoundary}. */
export interface StepUpBoundaryProps {
  children: ReactNode;
  /** The API whose gated calls prompt here. Injected for tests. */
  api?: TerraformApi;
}

/**
 * Mounts the step-up gate for the whole signed-in app.
 *
 * Sensitive actions (API keys, terraform login approval, deleting a workspace, its AWS
 * connection and sensitive variables, run token scopes, turning on auto-apply, GitHub App
 * settings and the module registry) need a sign-in from the last few minutes. Confirming a
 * run does not. When the server refuses one with `STEP_UP_REQUIRED`, the call is parked,
 * this prompt asks for a passkey, an authenticator code or the password, and the call is
 * sent once more. Nobody leaves the page. Cancelling rejects the call, so the page that made
 * it shows that nothing changed.
 *
 * @returns The children, with the step-up gate mounted.
 */
export function StepUpBoundary({
  children,
  api = defaultApi,
}: StepUpBoundaryProps): React.ReactElement {
  const gate = useStepUp();
  const { withStepUp } = gate;
  const dialog = useStepUpDialog(gate, {
    rememberFactorKey: STEP_UP_FACTOR_KEY,
    defaultFactor: 'code',
  });

  useEffect(() => api.setStepUpGate(withStepUp), [api, withStepUp]);

  return (
    <>
      {children}
      {gate.open ? (
        <ConfirmIdentityDialog
          dialog={dialog}
          maxAge={gate.maxAge}
          passkey={passkeysSupported()}
        />
      ) : null}
    </>
  );
}

const FACTORS: readonly Segment<StepUpFactor>[] = [
  { id: 'code', label: 'Authenticator code' },
  { id: 'password', label: 'Password' },
];

/** Props for {@link ConfirmIdentityDialog}. */
export interface ConfirmIdentityDialogProps {
  /** The state and callbacks from `useStepUpDialog`. */
  dialog: StepUpDialogState;
  /** The challenge's `max_age` in seconds, or null when it named none. */
  maxAge: number | null;
  /** Whether this browser can confirm with a passkey. */
  passkey: boolean;
}

/**
 * The prompt itself: a passkey first where the browser has one, then an authenticator
 * or recovery code, or the password, with a cancel and a confirm.
 *
 * @param props - The dialog state, the confirmation window and passkey support.
 * @returns The dialog.
 */
export function ConfirmIdentityDialog({
  dialog,
  maxAge,
  passkey,
}: ConfirmIdentityDialogProps): React.ReactElement {
  const { factor, busy, message } = dialog;
  const [value, setValue] = useState('');

  const submit = async (): Promise<void> => {
    const ok = await dialog.submit(value);
    if (!ok) {
      setValue('');
    }
  };

  const isCode = factor === 'code';

  return (
    <Dialog
      open
      hideClose
      onOpenChange={(next) => {
        if (!next) {
          if (!busy) {
            dialog.cancel();
          }
        }
      }}
      title="Confirm it is you"
      description={`This action needs a recent sign-in. You will not be asked again for ${confirmationWindow(maxAge)}.`}
    >
      <div className="space-y-4">
        {passkey ? (
          <>
            <Button
              variant="primary"
              className="w-full"
              disabled={busy}
              onClick={() => void dialog.submitPasskey()}
            >
              Use a passkey
            </Button>
            <div
              aria-hidden="true"
              className="flex items-center gap-3 text-xs text-text-faint"
            >
              <span className="h-px flex-1 bg-line" />
              or
              <span className="h-px flex-1 bg-line" />
            </div>
          </>
        ) : null}
        <SegmentedControl
          label="Confirm with"
          segments={FACTORS}
          value={factor}
          onChange={(next) => {
            dialog.setFactor(next);
            setValue('');
          }}
        />
        <form
          aria-label="Confirm it is you"
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            if (value.trim() !== '') {
              void submit();
            }
          }}
        >
          <Field
            label={isCode ? 'Authenticator code' : 'Password'}
            hint={
              isCode
                ? 'The 6 digit code from your authenticator app, or a recovery code.'
                : undefined
            }
            error={message}
          >
            {(control) => (
              <input
                {...control}
                key={factor}
                type={isCode ? 'text' : 'password'}
                name={isCode ? 'code' : 'password'}
                autoComplete={isCode ? 'one-time-code' : 'current-password'}
                inputMode={isCode ? 'numeric' : undefined}
                spellCheck={false}
                autoFocus={!passkey}
                required
                value={value}
                onChange={(event) => {
                  setValue(event.target.value);
                }}
                className={INPUT_CLASS}
              />
            )}
          </Field>
          <div className="flex items-center justify-end gap-2 pt-1">
            <Button variant="ghost" disabled={busy} onClick={dialog.cancel}>
              Cancel
            </Button>
            <Button
              type="submit"
              variant={passkey ? 'outline' : 'primary'}
              loading={busy}
              busyLabel={
                isCode ? 'Checking your code' : 'Confirming your password'
              }
              disabled={value.trim() === '' || dialog.lockedUntil !== null}
            >
              {isCode ? 'Confirm code' : 'Confirm password'}
            </Button>
          </div>
        </form>
      </div>
    </Dialog>
  );
}
