import { beforeEach, describe, expect, it, vi } from 'vitest';

import { aRun } from '../test-helpers/fixtures';
import {
  apiClientModuleMock,
  apiMock,
  resetApiMock,
} from '../test-helpers/apiMock';
import { readRunHistoryPage, RUN_HISTORY_PAGE_SIZE } from './runHistory';

vi.mock('./client', () => apiClientModuleMock());

describe('readRunHistoryPage', () => {
  beforeEach(resetApiMock);

  it('reads the first page without a cursor and hands back the next one', async () => {
    apiMock.listRuns.mockResolvedValueOnce({
      items: [aRun('applied', { run_id: 'run-2' })],
      next_cursor: 'run-2',
    });
    const signal = new AbortController().signal;

    const page = await readRunHistoryPage(undefined, { signal });

    expect(page.items.map((run) => run.run_id)).toEqual(['run-2']);
    expect(page.next_cursor).toBe('run-2');
    expect(page.total).toBeNull();
    expect(page.total_is_lower_bound).toBe(false);
    expect(apiMock.listRuns).toHaveBeenCalledTimes(1);
    expect(apiMock.listRuns).toHaveBeenCalledWith(
      { limit: RUN_HISTORY_PAGE_SIZE },
      { signal }
    );
  });

  it('reads one later page from the cursor it is given', async () => {
    apiMock.listRuns.mockResolvedValueOnce({
      items: [aRun('errored', { run_id: 'run-1' })],
      next_cursor: null,
    });
    const signal = new AbortController().signal;

    const page = await readRunHistoryPage('run-2', { signal });

    expect(page.items.map((run) => run.run_id)).toEqual(['run-1']);
    expect(page.next_cursor).toBeNull();
    expect(apiMock.listRuns).toHaveBeenCalledTimes(1);
    expect(apiMock.listRuns).toHaveBeenCalledWith(
      { limit: RUN_HISTORY_PAGE_SIZE, cursor: 'run-2' },
      { signal }
    );
  });
});
