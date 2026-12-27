/** Turns the control plane's cursor pages into the shape the infinite list reads. */

import type { PagedResponse } from '@webbpulse/api-client';

/** A cursor page as the control plane sends it, with no count of the whole list. */
export interface UncountedPage<T> {
  /** The rows on this page, in order. */
  items: readonly T[];
  /** The cursor for the page after this one, absent or null at the end. */
  next_cursor?: string | null;
}

/**
 * A control plane page as a paged response whose total is unknown, so a count
 * of the list shows as a lower bound until its last page is read.
 *
 * @param page - The page the control plane sent.
 * @returns The page with a null total.
 */
export function uncountedPage<T>(page: UncountedPage<T>): PagedResponse<T> {
  return {
    items: page.items,
    next_cursor: page.next_cursor ?? null,
    total: null,
    total_is_lower_bound: false,
  };
}
