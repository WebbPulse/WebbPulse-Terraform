/** Copy and storage keys the step-up prompt shares with its tests. */

/** The localStorage key the last typed factor is remembered under, per browser. */
export const STEP_UP_FACTOR_KEY = 'webbpulse-terraform.step-up-factor';

/**
 * How long a confirmation lasts, in words, from the challenge's `max_age`.
 *
 * @param maxAge - The challenge's `max_age` in seconds, or null when it named none.
 * @returns The window, such as `15 minutes`.
 */
export function confirmationWindow(maxAge: number | null): string {
  if (maxAge === null || maxAge <= 0) {
    return 'a few minutes';
  }
  const minutes = Math.max(1, Math.round(maxAge / 60));
  return minutes === 1 ? '1 minute' : `${String(minutes)} minutes`;
}
