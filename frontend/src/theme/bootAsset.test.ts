import { themeBootScript } from '@webbpulse/app-shell/theme';
import { describe, expect, it } from 'vitest';

import { themeBootAsset } from './bootAsset';
import { THEME_OPTIONS } from './themeOptions';

describe('themeBootAsset', () => {
  it('serves the boot script built from the store options', () => {
    const { source } = themeBootAsset();

    expect(source).toBe(`${themeBootScript(THEME_OPTIONS)}\n`);
    expect(source).toContain('webbpulse-terraform-theme');
  });

  it('names the file by its content under the immutable assets path', () => {
    const first = themeBootAsset();
    const second = themeBootAsset();

    expect(first.fileName).toMatch(/^assets\/theme-boot-[0-9a-f]{8}\.js$/);
    expect(second.fileName).toBe(first.fileName);
  });
});
