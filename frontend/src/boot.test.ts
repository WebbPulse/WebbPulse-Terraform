import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { bootApp } from './boot';

describe('bootApp', () => {
  let stop: (() => void) | undefined;

  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    document.documentElement.removeAttribute('data-theme');
  });

  afterEach(() => {
    stop?.();
    stop = undefined;
  });

  it('paints the stored theme', () => {
    localStorage.setItem('webbpulse-terraform-theme', 'light');

    stop = bootApp({ reload: vi.fn() });

    expect(document.documentElement).toHaveAttribute('data-theme', 'light');
  });

  it('reloads once when Vite reports a failed preload', () => {
    const reload = vi.fn();
    stop = bootApp({ reload });

    window.dispatchEvent(new Event('vite:preloadError'));
    window.dispatchEvent(new Event('vite:preloadError'));

    expect(reload).toHaveBeenCalledTimes(1);
  });
});
