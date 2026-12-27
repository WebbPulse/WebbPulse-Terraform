/** The end of an infinite list: the sentinel that reads the next page, or a failure to retry. */

import type { InfiniteListResult } from '@webbpulse/api-client/react';
import { Button, Spinner } from '@webbpulse/ui';

import { ErrorNotice } from './ErrorNotice';

/** Props for {@link ListFoot}. */
export interface ListFootProps {
  /** The list the foot ends, as `useInfiniteList` returns it. */
  list: Pick<
    InfiniteListResult<unknown>,
    'error' | 'hasMore' | 'isFetchingNext' | 'retry' | 'sentinelRef'
  >;
  /** What a read in flight says, such as `Loading more runs`. */
  loadingLabel: string;
}

/**
 * Reads the next page as the reader nears the end of the list. A failed read
 * shows its error and waits for the reader to try again.
 *
 * @returns The foot, or nothing once every page is read.
 */
export function ListFoot({
  list,
  loadingLabel,
}: ListFootProps): React.ReactElement | null {
  if (list.error !== null) {
    return (
      <div className="space-y-2">
        <ErrorNotice error={list.error} />
        <div className="flex justify-center">
          <Button
            variant="ghost"
            size="sm"
            loading={list.isFetchingNext}
            busyLabel={loadingLabel}
            onClick={list.retry}
          >
            Try again
          </Button>
        </div>
      </div>
    );
  }
  if (!list.hasMore) {
    return null;
  }
  return (
    <div
      ref={list.sentinelRef}
      className="flex min-h-8 items-center justify-center gap-2 text-sm text-text-faint"
    >
      {list.isFetchingNext ? (
        <>
          <Spinner label={loadingLabel} size="sm" />
          {loadingLabel}
        </>
      ) : null}
    </div>
  );
}
