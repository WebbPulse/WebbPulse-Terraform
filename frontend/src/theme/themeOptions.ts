/** The one set of theme options the store and the head boot script share. */

import type { ThemeStoreOptions } from '@webbpulse/app-shell/theme';

/**
 * Dark by default and light as a stored opt-in, under the key earlier builds
 * already wrote, so a stored `light` or `dark` carries over unchanged.
 */
export const THEME_OPTIONS: ThemeStoreOptions = {
  storageKey: 'webbpulse-terraform-theme',
  defaultPreference: 'dark',
};
