import { ApiError } from '@webbpulse/api-client';
import { describe, expect, it } from 'vitest';

import {
  GATE_REDIRECT_COOLDOWN_MS,
  createGateSignIn,
  isAuthorizerDenial,
} from './gateDenial';

/** An API error with a status and a body, as the shared client throws it. */
function errorWith(status: number, body: unknown): ApiError {
  return new ApiError({
    status,
    statusText: '',
    body,
    url: 'https://api.test/api/v1/workspaces',
    method: 'GET',
  });
}

describe('isAuthorizerDenial', () => {
  it.each([
    ['the parsed gateway body', errorWith(403, { message: 'Forbidden' })],
    ['the gateway body as text', errorWith(403, '{"message":"Forbidden"}')],
  ])('matches %s', (_label, error) => {
    expect(isAuthorizerDenial(error)).toBe(true);
  });

  it.each([
    ['a 401', errorWith(401, { message: 'Forbidden' })],
    [
      'the app envelope',
      errorWith(403, {
        success: false,
        status: 403,
        message: 'Forbidden',
        request_id: 'r-1',
      }),
    ],
    ['another message', errorWith(403, { message: 'Denied' })],
    ['an empty body', errorWith(403, undefined)],
    ['text that is not JSON', errorWith(403, 'Forbidden')],
    ['a plain error', new Error('Forbidden')],
  ])('does not match %s', (_label, error) => {
    expect(isAuthorizerDenial(error)).toBe(false);
  });
});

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
