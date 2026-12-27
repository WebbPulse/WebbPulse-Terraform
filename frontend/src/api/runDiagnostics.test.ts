import { describe, expect, it } from 'vitest';

import { aRun } from '../test-helpers/fixtures';
import {
  diagnosticLocation,
  diagnosticsHeadline,
  parseRunDiagnostic,
  runDiagnostics,
  type RunDiagnostic,
} from './runDiagnostics';

/** A well formed diagnostic, with overrides. */
function aDiagnostic(overrides: Partial<RunDiagnostic> = {}): RunDiagnostic {
  return {
    phase: 'plan',
    summary: 'Invalid reference',
    detail: 'A reference must be followed by an attribute.',
    address: 'aws_s3_bucket.logs',
    filename: 'main.tf',
    line: 12,
    log_line: 40,
    ...overrides,
  };
}

describe('runDiagnostics', () => {
  it('reads nothing from a run that predates the field', () => {
    expect(runDiagnostics(aRun('errored'))).toEqual([]);
  });

  it('reads well formed entries in order and drops malformed ones', () => {
    const run = {
      ...aRun('errored'),
      diagnostics: [
        aDiagnostic(),
        { ...aDiagnostic(), phase: 'refresh' },
        { ...aDiagnostic(), log_line: 0 },
        { ...aDiagnostic(), line: '12' },
        'Error: something',
        aDiagnostic({ phase: 'apply', summary: 'Access denied', log_line: 3 }),
      ],
    };

    expect(runDiagnostics(run).map((entry) => entry.summary)).toEqual([
      'Invalid reference',
      'Access denied',
    ]);
  });

  it('treats a missing address, file and line as absent', () => {
    expect(
      parseRunDiagnostic({
        phase: 'apply',
        summary: 'Boom',
        detail: '',
        log_line: 1,
      })
    ).toEqual({
      phase: 'apply',
      summary: 'Boom',
      detail: '',
      address: null,
      filename: null,
      line: null,
      log_line: 1,
    });
  });

  it('ignores a diagnostics field that is not a list', () => {
    const run = { ...aRun('errored'), diagnostics: null };

    expect(runDiagnostics(run)).toEqual([]);
  });
});

describe('diagnosticsHeadline', () => {
  it('is null without diagnostics', () => {
    expect(diagnosticsHeadline([])).toBeNull();
  });

  it('names one error alone', () => {
    expect(diagnosticsHeadline([aDiagnostic()])).toBe('Invalid reference');
  });

  it('names the first error and counts the rest', () => {
    expect(
      diagnosticsHeadline([aDiagnostic(), aDiagnostic(), aDiagnostic()])
    ).toBe('Invalid reference and 2 more');
  });
});

describe('diagnosticLocation', () => {
  it('joins the file and line', () => {
    expect(diagnosticLocation(aDiagnostic())).toBe('main.tf:12');
  });

  it('shows the file alone without a line', () => {
    expect(diagnosticLocation(aDiagnostic({ line: null }))).toBe('main.tf');
  });

  it('is null without a file', () => {
    expect(diagnosticLocation(aDiagnostic({ filename: null }))).toBeNull();
  });
});
