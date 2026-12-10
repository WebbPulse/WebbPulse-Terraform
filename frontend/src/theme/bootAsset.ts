/** The head boot script as a same-origin file, so the CSP needs no inline script. */

import { themeBootScript } from '@webbpulse/app-shell/theme';

import { THEME_OPTIONS } from './themeOptions';

/** The boot script's source and the content-hashed path it is served at. */
export interface ThemeBootAsset {
  /** The path under the build output, without a leading slash. */
  fileName: string;
  /** The script body. */
  source: string;
}

/**
 * A 32-bit FNV-1a digest as eight hex digits, enough to bust the immutable
 * asset cache whenever the script changes.
 *
 * @param text - The text to digest.
 * @returns The digest in lowercase hex.
 */
function fnv1a(text: string): string {
  let hash = 0x811c9dc5;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return (hash >>> 0).toString(16).padStart(8, '0');
}

/**
 * Builds the boot script from {@link THEME_OPTIONS} and names it by its
 * content, under `assets/` where the deploy caches files as immutable.
 *
 * @returns The script and its file name.
 */
export function themeBootAsset(): ThemeBootAsset {
  const source = `${themeBootScript(THEME_OPTIONS)}\n`;
  return { fileName: `assets/theme-boot-${fnv1a(source)}.js`, source };
}
