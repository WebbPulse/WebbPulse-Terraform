/** The vertical list of stages a run passes through. */

import type { Run, RunDecision } from '../../api';
import { RelativeTime } from '../RelativeTime';
import { runStages, type StageStatus } from './runTimelineModel';

/** Props for {@link RunTimeline}. */
export interface RunTimelineProps {
  run: Run;
  className?: string;
}

/** The classes for each stage status: the marker, its ring and its label. */
const STATUS_CLASSES: Record<
  StageStatus,
  { marker: string; label: string; line: string }
> = {
  done: {
    marker: 'border-success bg-success text-accent-contrast',
    label: 'text-text',
    line: 'bg-success/40',
  },
  current: {
    marker: 'border-running bg-running-soft text-running',
    label: 'font-medium text-text-strong',
    line: 'bg-line',
  },
  upcoming: {
    marker: 'border-line-strong bg-panel text-text-faint',
    label: 'text-text-faint',
    line: 'bg-line',
  },
  errored: {
    marker: 'border-danger bg-danger-soft text-danger',
    label: 'font-medium text-danger',
    line: 'bg-line',
  },
  skipped: {
    marker: 'border-line bg-panel text-text-faint',
    label: 'text-text-faint line-through decoration-line-strong',
    line: 'bg-line',
  },
};

/**
 * The run's stages, the one it is in picked out.
 *
 * An ordered list rather than a row of icons, so a screen reader reads the
 * stages in order with each one's state named beside it.
 *
 * @returns The run's stages, the one it is in picked out.
 */
export function RunTimeline({
  run,
  className = '',
}: RunTimelineProps): React.ReactElement {
  const stages = runStages(run);
  const decision = run.decision ?? null;
  const decisionStage =
    decision === null
      ? null
      : (stages.find((stage) => stage.id === 'awaiting_confirmation')?.id ??
        stages[stages.length - 1]?.id ??
        null);
  return (
    <ol
      aria-label="Run progress"
      data-testid="run-timeline"
      className={`space-y-0 ${className}`}
    >
      {stages.map((stage, index) => {
        const classes = STATUS_CLASSES[stage.status];
        const last = index === stages.length - 1;
        return (
          <li
            key={stage.id}
            data-stage={stage.id}
            data-status={stage.status}
            aria-current={stage.status === 'current' ? 'step' : undefined}
            className="flex gap-3"
          >
            <div className="flex shrink-0 flex-col items-center">
              <span
                aria-hidden="true"
                className={`flex size-5 items-center justify-center rounded-full border text-[10px] ${classes.marker} ${
                  stage.status === 'current' ? 'animate-pulse' : ''
                }`}
              >
                {stage.status === 'done' ? (
                  <Tick />
                ) : stage.status === 'errored' ? (
                  '!'
                ) : (
                  <span className="size-1.5 rounded-full bg-current" />
                )}
              </span>
              {last ? null : (
                <span
                  aria-hidden="true"
                  className={`w-px flex-1 ${classes.line}`}
                />
              )}
            </div>
            <div className="min-w-0 pb-4">
              <span className={`text-sm ${classes.label}`}>
                {stage.label}
                <span className="sr-only">{`, ${statusWords(stage.status)}`}</span>
              </span>
              {decision !== null && stage.id === decisionStage ? (
                <DecisionNote decision={decision} />
              ) : null}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

/** The system actor the control plane confirms an auto-applied run as. */
const AUTO_APPLY_ACTOR_ID = 'auto-apply';

/**
 * Who confirmed or discarded the plan, when, and the comment they left.
 *
 * @returns Who confirmed or discarded the plan, when, and the comment they left.
 */
function DecisionNote({
  decision,
}: {
  decision: RunDecision;
}): React.ReactElement {
  const actor = decision.actor;
  const who =
    actor === undefined || actor === null
      ? 'someone'
      : actor.display_name !== undefined &&
          actor.display_name !== null &&
          actor.display_name !== ''
        ? actor.display_name
        : actor.id;
  const comment = decision.comment ?? '';
  const autoApplied =
    decision.action === 'confirmed' &&
    actor?.kind === 'system' &&
    actor.id === AUTO_APPLY_ACTOR_ID;
  return (
    <div data-testid="run-decision" className="mt-1 space-y-1 text-xs">
      {autoApplied ? (
        <p className="text-text-muted">
          <span className="font-medium text-text">Auto-applied</span>{' '}
          <RelativeTime iso={decision.at} />
        </p>
      ) : (
        <p className="text-text-muted">
          {decision.action === 'confirmed' ? 'Confirmed' : 'Discarded'} by{' '}
          <span className="font-medium text-text">{who}</span>{' '}
          <RelativeTime iso={decision.at} />
        </p>
      )}
      {comment === '' ? null : (
        <p
          data-testid="run-decision-comment"
          className="rounded-md border border-line bg-raised px-2 py-1.5 break-words whitespace-pre-wrap text-text"
        >
          {comment}
        </p>
      )}
    </div>
  );
}

/**
 * The words a screen reader hears for a stage's status.
 *
 * @param status - The status.
 * @returns The words a screen reader hears for a stage's status.
 */
function statusWords(status: StageStatus): string {
  switch (status) {
    case 'done':
      return 'finished';
    case 'current':
      return 'in progress';
    case 'upcoming':
      return 'not started';
    case 'errored':
      return 'errored';
    case 'skipped':
      return 'not reached';
  }
}

/**
 * The tick inside a finished stage's marker.
 *
 * @returns The tick inside a finished stage's marker.
 */
function Tick(): React.ReactElement {
  return (
    <svg viewBox="0 0 12 12" aria-hidden="true" className="size-3" fill="none">
      <path
        d="m2.5 6.25 2.25 2.25L9.5 3.75"
        stroke="currentColor"
        strokeWidth="1.75"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}
