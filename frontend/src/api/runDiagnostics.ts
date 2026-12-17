/**
 * The errors the engine reported for a failed run, read off the run itself.
 *
 * The backend adds `diagnostics` to the run ahead of the generated contract,
 * and older responses carry none, so the field is checked here entry by entry
 * rather than trusted. An entry of the wrong shape is dropped, never thrown on:
 * the banner falls back to the run's `error`, which still says why it failed.
 */

import { isRecord } from './contract';
import type { RunPhase } from './types';

/** One error the engine printed, with where it was and where the log shows it. */
export interface RunDiagnostic {
  /** The phase whose log printed the error. */
  phase: RunPhase;
  /** The error's one-line summary, the text after `Error:`. */
  summary: string;
  /** The engine's explanation under the summary, possibly several lines. */
  detail: string;
  /** The resource address the error is about, when it names one. */
  address: string | null;
  /** The configuration file the error points at, when it names one. */
  filename: string | null;
  /** The line in that file, when it names one. */
  line: number | null;
  /** The 1-based line of the `Error:` line in the phase's raw log. */
  log_line: number;
}

/**
 * Whether a value is a string or null.
 *
 * @param value - Any value.
 * @returns True for a string or null.
 */
function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === 'string';
}

/**
 * Whether a value is a positive whole number.
 *
 * @param value - Any value.
 * @returns True for an integer of at least one.
 */
function isLineNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 1;
}

/**
 * Reads one diagnostic from an untrusted value.
 *
 * @param value - One entry of the run's `diagnostics`.
 * @returns The diagnostic, or null when the entry does not have its shape.
 */
export function parseRunDiagnostic(value: unknown): RunDiagnostic | null {
  if (!isRecord(value)) {
    return null;
  }
  const {
    phase,
    summary,
    detail,
    address = null,
    filename = null,
    line = null,
    log_line: logLine,
  } = value;
  if (
    (phase !== 'plan' && phase !== 'apply') ||
    typeof summary !== 'string' ||
    typeof detail !== 'string' ||
    !isNullableString(address) ||
    !isNullableString(filename) ||
    !(line === null || isLineNumber(line)) ||
    !isLineNumber(logLine)
  ) {
    return null;
  }
  return {
    phase,
    summary,
    detail,
    address,
    filename,
    line,
    log_line: logLine,
  };
}

/**
 * The run's diagnostics, in the order the backend listed them.
 *
 * @param run - The run as the API returned it, read as untrusted input.
 * @returns Every well formed diagnostic, or an empty list when the run has
 *   none or the response predates the field.
 */
export function runDiagnostics(run: {
  readonly diagnostics?: unknown;
}): RunDiagnostic[] {
  const { diagnostics } = run;
  if (!Array.isArray(diagnostics)) {
    return [];
  }
  const entries: readonly unknown[] = diagnostics;
  return entries
    .map(parseRunDiagnostic)
    .filter((entry): entry is RunDiagnostic => entry !== null);
}

/**
 * The sentence the run's banner shows for its diagnostics.
 *
 * @param diagnostics - The run's diagnostics.
 * @returns The first error's summary, followed by how many more there are, or
 *   null when there are none.
 */
export function diagnosticsHeadline(
  diagnostics: readonly RunDiagnostic[]
): string | null {
  const [first, ...rest] = diagnostics;
  if (first === undefined) {
    return null;
  }
  return rest.length === 0
    ? first.summary
    : `${first.summary} and ${String(rest.length)} more`;
}

/**
 * Where a diagnostic points in the configuration, as `file:line`.
 *
 * @param diagnostic - The diagnostic.
 * @returns `file:line`, the file alone when there is no line, or null when
 *   the diagnostic names no file.
 */
export function diagnosticLocation(diagnostic: RunDiagnostic): string | null {
  if (diagnostic.filename === null || diagnostic.filename === '') {
    return null;
  }
  return diagnostic.line === null
    ? diagnostic.filename
    : `${diagnostic.filename}:${String(diagnostic.line)}`;
}
