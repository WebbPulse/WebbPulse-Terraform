import { describe, expect, it } from 'vitest';

import { cellClass } from './cellClass';

describe('cellClass', () => {
  it('gives every row the same classes', () => {
    const forRow = cellClass('font-mono text-xs');
    expect(forRow()).toBe('font-mono text-xs');
    expect(forRow()).toBe(forRow());
  });
});
