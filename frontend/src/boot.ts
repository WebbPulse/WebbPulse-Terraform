/** What runs once before the first render. */

import {
  installChunkRecovery,
  type ChunkReloadOptions,
} from '@webbpulse/app-shell';

import { themeStore } from './theme';

/**
 * Paints the stored theme and starts reloading once for a stale chunk, so a
 * tab opened before a deploy picks up the new build instead of failing.
 *
 * @param options - Chunk reload overrides, for tests.
 * @returns A function that removes the chunk recovery listener.
 */
export function bootApp(options?: ChunkReloadOptions): () => void {
  themeStore.apply();
  return installChunkRecovery(options);
}
