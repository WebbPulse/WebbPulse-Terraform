import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { ListCount } from './ListCount';

describe('ListCount', () => {
  it.each([
    [
      'the loaded rows as a floor while pages remain',
      { total: null, totalIsLowerBound: false, loadedCount: 50, hasMore: true },
      '50+ runs',
    ],
    [
      'the loaded rows exactly at the end of the list',
      {
        total: null,
        totalIsLowerBound: false,
        loadedCount: 61,
        hasMore: false,
      },
      '61 runs',
    ],
    [
      'a total the server stopped counting at as a floor',
      { total: 300, totalIsLowerBound: true, loadedCount: 50, hasMore: true },
      '300+ runs',
    ],
    [
      'an exact total over the loaded rows',
      { total: 75, totalIsLowerBound: false, loadedCount: 50, hasMore: true },
      '75 runs',
    ],
    [
      'a single row in the singular',
      { total: null, totalIsLowerBound: false, loadedCount: 1, hasMore: false },
      '1 run',
    ],
  ])('shows %s', (_name, list, text) => {
    render(<ListCount list={list} singular="run" plural="runs" />);
    expect(screen.getByText(text)).toBeInTheDocument();
  });
});
