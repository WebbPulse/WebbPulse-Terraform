/** Runs in the environment, read a page at a time from the cross-workspace list. */

import type { PagedResponse } from '@webbpulse/api-client';
import type { PageFetchContext } from '@webbpulse/api-client/react';

import { api } from './client';
import { uncountedPage } from './pagedResponse';
import type { Run } from './types';

/** How many runs one page holds: enough to fill the screen on the first request. */
export const RUN_HISTORY_PAGE_SIZE = 50;

/**
 * One page of runs across every workspace, newest first.
 *
 * @param cursor - The previous page's cursor, or undefined for the first page.
 * @param context - Carries the signal that cancels the request.
 * @returns The page's runs and the cursor for the page after it.
 */
export async function readRunHistoryPage(
  cursor: string | undefined,
  { signal }: PageFetchContext
): Promise<PagedResponse<Run>> {
  const page = await api.listRuns(
    {
      limit: RUN_HISTORY_PAGE_SIZE,
      ...(cursor === undefined ? {} : { cursor }),
    },
    { signal }
  );
  return uncountedPage(page);
}
