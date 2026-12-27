import { render, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import {
  apiClientModuleMock,
  apiMock,
  resetApiMock,
} from '../test-helpers/apiMock';
import { TARGET_PAGE_LIMIT, logLineId } from './logLines';

vi.mock('../api/client', () => apiClientModuleMock());

const { RunLogViewer } = await import('./RunLogViewer');

/** One page of plan log lines starting at `first`, with the cursor `next`. */
function aPage(
  first: number,
  count: number,
  next: string | null
): {
  run_id: string;
  phase: 'plan';
  events: { timestamp: number; message: string }[];
  next_after: string | null;
} {
  return {
    run_id: 'run-1',
    phase: 'plan',
    events: Array.from({ length: count }, (_, offset) => ({
      timestamp: first + offset,
      message: `line ${String(first + offset)}`,
    })),
    next_after: next,
  };
}

describe('RunLogViewer', () => {
  beforeEach(() => {
    resetApiMock();
  });

  it('gives every line a stable id by phase and number', async () => {
    apiMock.getRunLogs.mockResolvedValue(aPage(1, 2, 'tok-1'));

    render(<RunLogViewer runId="run-1" phase="plan" live={false} />);

    await waitFor(() => {
      expect(document.getElementById(logLineId('plan', 2))).toHaveTextContent(
        'line 2'
      );
    });
    expect(logLineId('apply', 7)).toBe('run-log-apply-line-7');
  });

  it('stops reading once the log ends short of the target line', async () => {
    apiMock.getRunLogs.mockImplementation(
      (_runId: string, query: { after?: string | null }) =>
        Promise.resolve(
          query.after === 'tok-1' ? aPage(4, 0, 'tok-1') : aPage(1, 3, 'tok-1')
        )
    );

    render(
      <RunLogViewer
        runId="run-1"
        phase="plan"
        live={false}
        target={{ line: 99, seq: 1 }}
      />
    );

    await waitFor(() => {
      expect(apiMock.getRunLogs).toHaveBeenCalledTimes(2);
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(apiMock.getRunLogs).toHaveBeenCalledTimes(2);
    expect(
      document.querySelector('[data-highlighted="true"]')
    ).not.toBeInTheDocument();
  });

  it('reads at most the page limit while looking for the target line', async () => {
    let page = 0;
    apiMock.getRunLogs.mockImplementation(() => {
      page += 1;
      return Promise.resolve(aPage(page, 1, `tok-${String(page)}`));
    });

    render(
      <RunLogViewer
        runId="run-1"
        phase="plan"
        live={false}
        target={{ line: 10_000, seq: 1 }}
      />
    );

    await waitFor(() => {
      expect(apiMock.getRunLogs).toHaveBeenCalledTimes(TARGET_PAGE_LIMIT + 1);
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(apiMock.getRunLogs).toHaveBeenCalledTimes(TARGET_PAGE_LIMIT + 1);
  });
});
