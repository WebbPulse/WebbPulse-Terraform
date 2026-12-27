/** A run's raw log, with a tab per phase so the plan survives the apply. */

import { useEffect, useState } from 'react';

import { applyPhaseStatus, type Run, type RunPhase } from '../api';
import { type LogLineTarget } from './logLines';
import { RunLogViewer } from './RunLogViewer';
import { SegmentedControl, type Segment } from './SegmentedControl';

/** A request to show one line of one phase's log, such as an error's line. */
export interface RunLogJump extends LogLineTarget {
  /** The phase whose log holds the line. */
  phase: RunPhase;
}

/** Props for {@link RunLogs}. */
export interface RunLogsProps {
  run: Run;
  /** A line to switch to, scroll to and highlight. */
  jump?: RunLogJump | null;
}

/**
 * Whether the apply phase has a log to read yet.
 *
 * @param run - The run.
 * @returns Whether the apply phase has a log to read yet.
 */
function applyStarted(run: Run): boolean {
  const apply = applyPhaseStatus(run);
  return apply !== null && apply !== 'pending' && apply !== 'discarded';
}

/**
 * Whether a phase is still writing its log.
 *
 * @param run - The run.
 * @param phase - The phase.
 * @returns Whether a phase is still writing its log.
 */
function phaseLive(run: Run, phase: RunPhase): boolean {
  if (phase === 'apply') {
    return run.status === 'applying';
  }
  return run.status === 'pending' || run.status === 'planning';
}

/**
 * The raw log of each phase a run reached.
 *
 * Opens on the latest phase and follows the run into its apply until a phase is
 * picked by hand. The plan tab stays readable once the apply has started, since
 * the plan's transcript is what the apply was confirmed against. A `jump`
 * picks its phase as if by hand and hands its line to the viewer.
 *
 * @returns The raw log of each phase a run reached.
 */
export function RunLogs({
  run,
  jump = null,
}: RunLogsProps): React.ReactElement {
  const [picked, setPicked] = useState<RunPhase | null>(jump?.phase ?? null);

  useEffect(() => {
    if (jump !== null) {
      setPicked(jump.phase);
    }
  }, [jump]);

  const hasApply = applyStarted(run);
  const latest: RunPhase = hasApply ? 'apply' : 'plan';
  const phase: RunPhase = hasApply ? (picked ?? latest) : 'plan';
  const segments: Segment<RunPhase>[] = hasApply
    ? [
        { id: 'plan', label: 'Plan log' },
        { id: 'apply', label: 'Apply log' },
      ]
    : [{ id: 'plan', label: 'Plan log' }];

  return (
    <div data-testid="run-log-phases" data-phase={phase}>
      <RunLogViewer
        runId={run.run_id}
        phase={phase}
        live={phaseLive(run, phase)}
        target={jump !== null && jump.phase === phase ? jump : null}
        controls={
          <SegmentedControl<RunPhase>
            label="Log phase"
            segments={segments}
            value={phase}
            onChange={setPicked}
          />
        }
      />
    </div>
  );
}
