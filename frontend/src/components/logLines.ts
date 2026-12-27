/** Addressing single lines of a run's raw log, shared by the log viewer and its callers. */

import type { RunPhase } from '../api';

/** How many extra pages the viewer reads to reach a target line before giving up. */
export const TARGET_PAGE_LIMIT = 50;

/**
 * The element id of one line of a phase's log, stable across polls.
 *
 * @param phase - The phase whose log the line is in.
 * @param line - The 1-based line number.
 * @returns The id the viewer gives that line.
 */
export function logLineId(phase: RunPhase, line: number): string {
  return `run-log-${phase}-line-${String(line)}`;
}

/** A line the viewer is asked to bring into view and highlight. */
export interface LogLineTarget {
  /** The 1-based line number in the phase's log. */
  line: number;
  /** Changes on every request, so asking for the same line again scrolls again. */
  seq: number;
}
