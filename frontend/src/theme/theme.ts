/** The application's theme store and the hook that reads it. */

import {
  createThemeStore,
  useTheme as useThemeStore,
  type ThemeState,
} from '@webbpulse/app-shell/theme';

import { THEME_OPTIONS } from './themeOptions';

/** The theme store every control reads and writes, painted on `<html>`. */
export const themeStore = createThemeStore(THEME_OPTIONS);

/**
 * The current preference, the resolved theme on the page, and the setters.
 *
 * @returns The theme state from {@link themeStore}.
 */
export function useTheme(): ThemeState {
  return useThemeStore(themeStore);
}
