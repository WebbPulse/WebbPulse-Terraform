import { describe, expect, it } from 'vitest';

import { GATE_REDIRECT_COOLDOWN_MS, createGateSignIn } from './gateDenial';

describe('createGateSignIn', () => {
  /** A sign-in handler over an in-memory store and a settable clock. */
  function signInAt(start: number): {
    signIn: () => void;
    navigations: string[];
    advance: (ms: number) => void;
  } {
    const store = new Map<string, string>();
    const navigations: string[] = [];
    let now = start;
    const signIn = createGateSignIn({
      navigate: (url) => {
        navigations.push(url);
      },
      location: { pathname: '/workspaces', search: '?page=2', hash: '' },
      storage: {
        getItem: (key) => store.get(key) ?? null,
        setItem: (key, value) => {
          store.set(key, value);
        },
      },
      now: () => now,
    });
    return {
      signIn,
      navigations,
      advance: (ms) => {
        now += ms;
      },
    };
  }

  it('navigates to the gate login with the page as next', () => {
    const { signIn, navigations } = signInAt(1_000_000);
    signIn();
    expect(navigations).toEqual(['/_auth/login?next=%2Fworkspaces%3Fpage%3D2']);
  });

  it('refuses a second trip inside the cooldown and allows one after it', () => {
    const { signIn, navigations, advance } = signInAt(1_000_000);
    signIn();
    advance(GATE_REDIRECT_COOLDOWN_MS - 1);
    signIn();
    expect(navigations).toHaveLength(1);
    advance(1);
    signIn();
    expect(navigations).toHaveLength(2);
  });
});
