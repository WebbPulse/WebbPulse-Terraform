/** The size of an infinite list in words, a lower bound while pages remain. */

import { formatCount, type CountState } from '@webbpulse/api-client';

/** Props for {@link ListCount}. */
export interface ListCountProps {
  /** The list to count, as `useInfiniteList` returns it. */
  list: CountState;
  /** The noun for a single row, such as `run`. */
  singular: string;
  /** The noun for any other number of rows, such as `runs`. */
  plural: string;
}

/**
 * The count and its noun, such as `50+ runs`.
 *
 * @returns The count and its noun.
 */
export function ListCount({
  list,
  singular,
  plural,
}: ListCountProps): React.ReactElement {
  const count = formatCount(list);
  return (
    <p className="text-xs text-text-faint tabular-nums">
      {`${count} ${count === '1' ? singular : plural}`}
    </p>
  );
}
