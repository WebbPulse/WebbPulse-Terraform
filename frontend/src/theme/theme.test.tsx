import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { THEME_OPTIONS } from './themeOptions';
import { ThemeToggle } from './ThemeToggle';
import { themeStore, useTheme } from './theme';

const STORAGE_KEY = 'webbpulse-terraform-theme';

/**
 * A component that prints the preference and resolved theme it reads.
 *
 * @returns The readout.
 */
function ThemeReadout(): React.ReactElement {
  const { preference, resolved } = useTheme();
  return (
    <span data-testid="readout">
      {preference}:{resolved}
    </span>
  );
}

/**
 * Stubs `prefers-color-scheme` so it reports the given scheme.
 *
 * @param dark - Whether the browser prefers dark.
 */
function prefersDark(dark: boolean): void {
  vi.stubGlobal(
    'matchMedia',
    vi.fn().mockReturnValue({
      matches: dark,
      media: '(prefers-color-scheme: dark)',
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })
  );
}

describe('themeStore', () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute('data-theme');
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('keeps the storage key earlier builds wrote', () => {
    expect(THEME_OPTIONS.storageKey).toBe(STORAGE_KEY);
  });

  it('defaults to dark with nothing stored', () => {
    themeStore.apply();

    expect(themeStore.getSnapshot()).toEqual({
      preference: 'dark',
      resolved: 'dark',
    });
    expect(document.documentElement).toHaveAttribute('data-theme', 'dark');
  });

  it('reads a raw value an earlier build stored', () => {
    localStorage.setItem(STORAGE_KEY, 'light');

    themeStore.apply();

    expect(themeStore.getSnapshot()).toEqual({
      preference: 'light',
      resolved: 'light',
    });
    expect(document.documentElement).toHaveAttribute('data-theme', 'light');
  });

  it('ignores a stored value that is not a preference', () => {
    localStorage.setItem(STORAGE_KEY, 'sepia');

    expect(themeStore.getSnapshot().resolved).toBe('dark');
  });

  it('stays dark with nothing stored whatever the browser prefers', () => {
    prefersDark(false);

    themeStore.apply();

    expect(document.documentElement).toHaveAttribute('data-theme', 'dark');
  });

  it('paints the resolved theme, never system, for a system preference', () => {
    prefersDark(false);
    themeStore.setPreference('system');

    expect(localStorage.getItem(STORAGE_KEY)).toBe('system');
    expect(themeStore.getSnapshot()).toEqual({
      preference: 'system',
      resolved: 'light',
    });
    expect(document.documentElement).toHaveAttribute('data-theme', 'light');
  });

  it('survives storage that throws', () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('Storage is blocked.');
    });
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('Storage is blocked.');
    });

    expect(themeStore.getSnapshot().resolved).toBe('dark');
    expect(() => {
      themeStore.setPreference('light');
    }).not.toThrow();
    expect(document.documentElement).toHaveAttribute('data-theme', 'light');
    themeStore.setPreference('dark');
  });
});

describe('ThemeToggle', () => {
  beforeEach(() => {
    localStorage.clear();
    themeStore.apply();
  });

  it('switches, stores and paints the theme', async () => {
    render(
      <>
        <ThemeToggle />
        <ThemeReadout />
      </>
    );

    const toggle = screen.getByTestId('theme-toggle');
    expect(toggle).toHaveAttribute('aria-label', 'Switch to the light theme');
    expect(screen.getByTestId('readout')).toHaveTextContent('dark:dark');

    await userEvent.click(toggle);

    expect(document.documentElement).toHaveAttribute('data-theme', 'light');
    expect(screen.getByTestId('readout')).toHaveTextContent('light:light');
    expect(localStorage.getItem(STORAGE_KEY)).toBe('light');
    expect(toggle).toHaveAttribute('aria-label', 'Switch to the dark theme');

    await userEvent.click(toggle);

    expect(document.documentElement).toHaveAttribute('data-theme', 'dark');
    expect(localStorage.getItem(STORAGE_KEY)).toBe('dark');
  });

  it('starts from what a previous visit stored', () => {
    localStorage.setItem(STORAGE_KEY, 'light');

    render(<ThemeToggle />);

    expect(screen.getByTestId('theme-toggle')).toHaveAttribute(
      'data-theme',
      'light'
    );
  });
});
