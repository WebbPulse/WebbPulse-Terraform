/** Body cell classes for shared Table columns. */

/**
 * The `cellClassName` of a column whose body cells all carry the same classes,
 * leaving its header cell alone.
 *
 * @param classes - The classes every body cell in the column carries.
 * @returns A `cellClassName` that returns `classes` for every row.
 */
export function cellClass(classes: string): () => string {
  return () => classes;
}
