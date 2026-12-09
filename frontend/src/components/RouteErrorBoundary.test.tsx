import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Link, MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { RouteErrorBoundary, RouteErrorFallback } from './RouteErrorBoundary';

/**
 * A page that throws while rendering.
 *
 * @returns Never; it always throws.
 */
function Broken(): React.ReactElement {
  throw new Error('render failed');
}

describe('RouteErrorBoundary', () => {
  beforeEach(() => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('draws the fallback and recovers on navigation', async () => {
    render(
      <MemoryRouter initialEntries={['/broken']}>
        <Link to="/fine">Go</Link>
        <RouteErrorBoundary>
          <Routes>
            <Route path="/broken" element={<Broken />} />
            <Route path="/fine" element={<p>Fine page</p>} />
          </Routes>
        </RouteErrorBoundary>
      </MemoryRouter>
    );

    expect(screen.getByRole('alert')).toHaveTextContent('Something went wrong');
    expect(screen.getByRole('button', { name: 'Try again' })).toBeVisible();

    await userEvent.click(screen.getByRole('link', { name: 'Go' }));

    expect(screen.getByText('Fine page')).toBeVisible();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('RouteErrorFallback', () => {
  it('shows a loading screen while a chunk reload is on its way', () => {
    render(
      <RouteErrorFallback
        error={new Error('chunk')}
        retry={vi.fn()}
        isChunkError
        reloading
      />
    );

    expect(
      screen.getByRole('status', { name: 'Loading the latest version' })
    ).toBeVisible();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('offers a reload for a chunk error that could not reload itself', async () => {
    const retry = vi.fn();
    render(
      <RouteErrorFallback
        error={new Error('chunk')}
        retry={retry}
        isChunkError
        reloading={false}
      />
    );

    expect(screen.getByRole('alert')).toHaveTextContent(
      'A new version is available'
    );
    await userEvent.click(screen.getByRole('button', { name: 'Reload' }));
    expect(retry).toHaveBeenCalledTimes(1);
  });
});
