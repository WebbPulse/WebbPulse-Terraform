/**
 * Sends the page to the access gate's sign-in when its authorizer still denies
 * a request after a refresh.
 *
 * Staging and production sit behind the access gate's HTTP API REQUEST
 * authorizer, which can only deny with a bare `403 {"message":"Forbidden"}`.
 * The shared client's `treatGatewayDenialAsUnauthorized` reads that denial as
 * a 401 and refreshes and replays once. A replay that is still denied means
 * the gate's own cookies expired, which no refresh can fix, so the page goes
 * to the gate's sign-in instead.
 */

import {
  ApiClient,
  isGatewayDenial,
  type ApiClientOptions,
  type ApiResponse,
  type AuthTokenProvider,
  type RequestOptions,
} from '@webbpulse/api-client';

/** Where the access gate serves its sign-in, on the site's own origin. */
export const GATE_LOGIN_PATH = '/_auth/login';

/** Session storage key holding when the page last sent the user to the gate. */
export const GATE_REDIRECT_MARK_KEY = 'webbpulse-terraform:gate-redirect-at';

/** How long after one trip to the gate sign-in another is refused. */
export const GATE_REDIRECT_COOLDOWN_MS = 60_000;

/**
 * The gate sign-in URL that returns the user to where they are.
 *
 * @param location - The page's current location.
 * @returns A root relative URL for the gate's login with a `next` parameter.
 */
export function gateSignInUrl(
  location: Pick<Location, 'pathname' | 'search' | 'hash'>
): string {
  const next = `${location.pathname}${location.search}${location.hash}`;
  return `${GATE_LOGIN_PATH}?next=${encodeURIComponent(next)}`;
}

/** What {@link createGateSignIn} needs from the page. */
export interface GateSignInEnvironment {
  /** Performs the full navigation. */
  navigate: (url: string) => void;
  /** The page's current location. */
  location: Pick<Location, 'pathname' | 'search' | 'hash'>;
  /** Where the last trip to the gate is remembered across the reload. */
  storage: Pick<Storage, 'getItem' | 'setItem'>;
  /** The clock, in epoch milliseconds. */
  now: () => number;
}

/**
 * Builds the handler that sends the page to the gate sign-in.
 *
 * A trip is refused within {@link GATE_REDIRECT_COOLDOWN_MS} of the last one,
 * remembered in session storage so it survives the reload, so a denial the gate
 * cannot clear surfaces as an error instead of a redirect loop.
 *
 * @param environment - The navigation, location, storage and clock to use.
 * @returns A function that navigates to the gate sign-in at most once per cooldown.
 */
export function createGateSignIn(
  environment: GateSignInEnvironment
): () => void {
  return () => {
    const now = environment.now();
    const last = Number(environment.storage.getItem(GATE_REDIRECT_MARK_KEY));
    if (Number.isFinite(last) && now - last < GATE_REDIRECT_COOLDOWN_MS) {
      return;
    }
    environment.storage.setItem(GATE_REDIRECT_MARK_KEY, String(now));
    environment.navigate(gateSignInUrl(environment.location));
  };
}

/**
 * The gate sign-in handler for the running browser page.
 *
 * @param navigate - Performs the navigation. Defaults to `location.assign`.
 * @returns A function that sends the page to the gate sign-in.
 */
export function browserGateSignIn(
  navigate: (url: string) => void = (url) => {
    window.location.assign(url);
  }
): () => void {
  return createGateSignIn({
    navigate,
    location: window.location,
    storage: window.sessionStorage,
    now: Date.now,
  });
}

/** Options for {@link GateAwareApiClient}. */
export interface GateAwareApiClientOptions extends Omit<
  ApiClientOptions,
  'treatGatewayDenialAsUnauthorized'
> {
  /** The token source the shared client refreshes on a denial. */
  auth: AuthTokenProvider;
  /** Called when a refreshed replay is still denied: the gate session ended. */
  onGateSessionEnded: () => void;
}

/**
 * The shared API client with gateway denials read as a 401, sending the page
 * to the gate sign-in when the refreshed replay is still denied.
 */
export class GateAwareApiClient extends ApiClient {
  private readonly tokens: AuthTokenProvider;

  private readonly onGateSessionEnded: () => void;

  /**
   * @param options - The shared client's options, plus the gate handler.
   */
  constructor(options: GateAwareApiClientOptions) {
    super({ ...options, treatGatewayDenialAsUnauthorized: true });
    this.tokens = options.auth;
    this.onGateSessionEnded = options.onGateSessionEnded;
  }

  /**
   * Sends a request through the shared client, which refreshes and replays
   * once on a gateway denial. A denial that still reaches here while a token
   * is held came from the replay with a fresh token, so it calls
   * `onGateSessionEnded`. When the refresh found no session the token is
   * already cleared, and the denial passes through for the session guards.
   *
   * @param method - The HTTP method.
   * @param path - The path, resolved against the base URL.
   * @param options - The per request options.
   * @returns The response of the original request or of its one replay.
   * @throws {GatewayDenialError} A denial the refresh did not clear.
   * @throws {ApiError} Any other failure, unchanged.
   */
  override async request<T = unknown>(
    method: string,
    path: string,
    options: RequestOptions = {}
  ): Promise<ApiResponse<T>> {
    try {
      return await super.request<T>(method, path, options);
    } catch (error) {
      if (
        isGatewayDenial(error) &&
        options.skipAuthRetry !== true &&
        options.skipUnauthorizedHandling !== true &&
        options.signal?.aborted !== true &&
        this.tokens.getAccessToken() !== null
      ) {
        this.onGateSessionEnded();
      }
      throw error;
    }
  }
}
