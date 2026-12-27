/** The run state badge, coloured by the gating module's tone. */

import { Badge, type BadgeVariant } from '@webbpulse/ui';

import {
  isActive,
  runStateLabel,
  runTone,
  type RunState,
  type RunTone,
} from '../api';

/** The shared badge variant each run tone takes. */
const TONE_VARIANTS: Record<RunTone, BadgeVariant> = {
  neutral: 'neutral',
  running: 'info',
  attention: 'warning',
  success: 'success',
  danger: 'destructive',
};

/** Props for {@link StateBadge}. */
export interface StateBadgeProps {
  state: RunState;
  className?: string;
}

/**
 * A pill showing a run's state, with a pulsing dot while it is moving.
 *
 * @returns A pill showing a run's state, with a pulsing dot while it is moving.
 */
export function StateBadge({
  state,
  className = '',
}: StateBadgeProps): React.ReactElement {
  return (
    <Badge
      variant={TONE_VARIANTS[runTone(state)]}
      data-testid="run-state-badge"
      data-state={state}
      className={`gap-1.5 ${className}`}
    >
      <span
        aria-hidden="true"
        className={`size-1.5 rounded-full bg-current ${
          isActive(state) ? 'animate-pulse' : ''
        }`}
      />
      {runStateLabel(state)}
    </Badge>
  );
}
