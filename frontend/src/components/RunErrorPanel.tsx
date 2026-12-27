/** The errors a failed run's engine printed, one card each, above its tabs. */

import { Button } from '@webbpulse/ui';

import { diagnosticLocation, type RunDiagnostic } from '../api';

/** Props for {@link RunErrorPanel}. */
export interface RunErrorPanelProps {
  /** The run's diagnostics, in the order the engine printed them. */
  diagnostics: readonly RunDiagnostic[];
  /** Called when a card's jump control asks for its line in the raw log. */
  onJump: (diagnostic: RunDiagnostic) => void;
}

/**
 * Every error the engine reported, so a failed run says what broke without
 * reading the log.
 *
 * Each card carries the summary, the resource address and `file:line` when the
 * engine named them, the engine's explanation, and a control that opens the
 * raw log on the line the error was printed at. Renders nothing when there are
 * no diagnostics.
 *
 * @returns Every error the engine reported, so a failed run says what broke without reading the log.
 */
export function RunErrorPanel({
  diagnostics,
  onJump,
}: RunErrorPanelProps): React.ReactElement | null {
  if (diagnostics.length === 0) {
    return null;
  }
  const heading =
    diagnostics.length === 1
      ? 'The engine reported an error'
      : `The engine reported ${String(diagnostics.length)} errors`;
  return (
    <section
      data-testid="run-error-panel"
      aria-labelledby="run-errors"
      className="space-y-3"
    >
      <h3 id="run-errors" className="text-sm font-semibold text-text-strong">
        {heading}
      </h3>
      <ol className="space-y-3">
        {diagnostics.map((diagnostic, index) => (
          <DiagnosticCard
            key={`${diagnostic.phase}-${String(diagnostic.log_line)}-${String(index)}`}
            diagnostic={diagnostic}
            onJump={onJump}
          />
        ))}
      </ol>
    </section>
  );
}

/**
 * One diagnostic: what failed, where, the engine's words and a log link.
 *
 * @returns One diagnostic: what failed, where, the engine's words and a log link.
 */
function DiagnosticCard({
  diagnostic,
  onJump,
}: {
  diagnostic: RunDiagnostic;
  onJump: (diagnostic: RunDiagnostic) => void;
}): React.ReactElement {
  const location = diagnosticLocation(diagnostic);
  const phaseLabel = diagnostic.phase === 'apply' ? 'Apply' : 'Plan';
  return (
    <li
      data-testid="run-diagnostic"
      className="rounded-lg border border-danger-line bg-danger-soft p-4"
    >
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-1">
          <h4 className="text-sm font-semibold break-words text-danger">
            {diagnostic.summary}
          </h4>
          <p className="flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-text-muted">
            <span>{phaseLabel}</span>
            {diagnostic.address === null || diagnostic.address === '' ? null : (
              <span
                data-testid="run-diagnostic-address"
                className="font-mono break-all"
              >
                {diagnostic.address}
              </span>
            )}
            {location === null ? null : (
              <span
                data-testid="run-diagnostic-location"
                className="font-mono break-all"
              >
                {location}
              </span>
            )}
          </p>
        </div>
        <Button
          size="sm"
          variant="outline"
          className="shrink-0"
          onClick={() => {
            onJump(diagnostic);
          }}
        >
          Jump to raw log line {diagnostic.log_line}
        </Button>
      </div>
      {diagnostic.detail === '' ? null : (
        <pre
          data-testid="run-diagnostic-detail"
          className="mt-3 max-h-64 overflow-auto rounded-md border border-code-line bg-code p-3 font-mono text-xs leading-relaxed break-words whitespace-pre-wrap text-code-text"
        >
          {diagnostic.detail}
        </pre>
      )}
    </li>
  );
}
