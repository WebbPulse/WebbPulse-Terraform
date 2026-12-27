/** A stand-in for `IntersectionObserver`, which jsdom lacks, driven by the test. */

import { act } from '@testing-library/react';
import { vi } from 'vitest';

/** One observer the page under test created, and what it watches. */
interface FakeObserver {
  callback: IntersectionObserverCallback;
  observer: IntersectionObserver;
  targets: Set<Element>;
}

/** Moves the end of the list on or off screen. */
export interface ListEndControl {
  /** Reports whether every watched sentinel is in view. */
  setInView: (inView: boolean) => void;
  /** How many sentinels are being watched. */
  watchedCount: () => number;
}

/**
 * An intersection entry for one element.
 *
 * @param target - The watched element.
 * @param isIntersecting - Whether it is in view.
 * @returns The entry.
 */
function entryFor(
  target: Element,
  isIntersecting: boolean
): IntersectionObserverEntry {
  const rect = target.getBoundingClientRect();
  return {
    target,
    isIntersecting,
    intersectionRatio: isIntersecting ? 1 : 0,
    boundingClientRect: rect,
    intersectionRect: rect,
    rootBounds: null,
    time: 0,
  };
}

/**
 * Installs the stand-in, with every sentinel out of view until the test says
 * otherwise. Undo it with `vi.unstubAllGlobals`.
 *
 * @returns The control that moves the sentinels.
 */
export function stubListEnd(): ListEndControl {
  const live = new Set<FakeObserver>();
  vi.stubGlobal(
    'IntersectionObserver',
    class implements IntersectionObserver {
      readonly root = null;
      readonly rootMargin = '0px';
      readonly scrollMargin = '0px';
      readonly thresholds = [0];
      private readonly held: FakeObserver;

      constructor(callback: IntersectionObserverCallback) {
        this.held = { callback, observer: this, targets: new Set() };
        live.add(this.held);
      }

      /**
       * Watches an element.
       *
       * @param target - The element to watch.
       */
      observe(target: Element): void {
        this.held.targets.add(target);
      }

      /**
       * Stops watching an element.
       *
       * @param target - The element to let go.
       */
      unobserve(target: Element): void {
        this.held.targets.delete(target);
      }

      /**
       * Stops watching every element.
       */
      disconnect(): void {
        live.delete(this.held);
      }

      /**
       * The entries not yet reported.
       *
       * @returns Nothing, since the test reports every change at once.
       */
      takeRecords(): IntersectionObserverEntry[] {
        return [];
      }
    }
  );
  return {
    setInView: (inView) => {
      act(() => {
        for (const { callback, observer, targets } of [...live]) {
          callback(
            [...targets].map((target) => entryFor(target, inView)),
            observer
          );
        }
      });
    },
    watchedCount: () =>
      [...live].reduce((count, { targets }) => count + targets.size, 0),
  };
}
