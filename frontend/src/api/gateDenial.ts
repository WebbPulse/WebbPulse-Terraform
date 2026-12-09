/**
 * Reads the access gate's authorizer denial as the lost session it usually is.
 *
 * Staging and production sit behind the access gate's HTTP API REQUEST
 * authorizer with simple responses, which can only deny with a 403 whose body
 * is exactly `{"message":"Forbidden"}`. It denies for a missing, invalid or
 * expired bearer token, which means what a 401 means, but the shared
 * `@webbpulse/api-client` refreshes and replays on a 401 alone. It also denies
 * the same way when the gate's own cookies have expired, which no refresh can
 * fix, so a denial is refreshed and replayed exactly once, and a replay that is
 * still denied hands the page to the gate's sign-in.
 *
 * The backend's own 403s always carry the WebbPulse error envelope, so they
 * never match and pass through untouched.
 *
 * This is a local stopgap until the shared fix in PLAT-163 ships, at which
 * point this module is deleted in favour of it.
 */

import {
  ApiClient,
  ApiError,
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

/** The message the gateway's authorizer denial carries and nothing else. */
const GATEWAY_DENIAL_MESSAGE = 'Forbidden';

/** Reads a body that may still be JSON text into a value. */
function parsedBody(body: unknown): unknown {
  if (typeof body !== 'string') {
    return body;
  }
  try {
    const parsed: unknown = JSON.parse(body);
    return parsed;
  } catch {
    return undefined;
  }
}

/**
 * Whether a thrown error is the gateway authorizer's bare 403 denial.
 *
 * @param error - Anything a request rejected with.
 * @returns True only for a 403 whose body is exactly `{"message":"Forbidden"}`.
 */
export function isAuthorizerDenial(error: unknown): error is ApiError {
  if (!(error instanceof ApiError) || error.status !== 403) {
    return false;
  }
  const body = parsedBody(error.body);
  if (body === null || typeof body !== 'object' || Array.isArray(body)) {
    return false;
  }
  const entries = Object.entries(body);
  const only = entries.length === 1 ? entries[0] : undefined;
  return (
    only !== undefined &&
    only[0] === 'message' &&
    only[1] === GATEWAY_DENIAL_MESSAGE
  );
}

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
export interface GateAwareApiClientOptions extends ApiClientOptions {
  /** The token source refreshed when the gateway denies a request. */
  auth: AuthTokenProvider;
  /** Called when a refreshed replay is still denied: the gate session ended. */
  onGateSessionEnded: () => void;
}

/**
 * The shared API client, also refreshing and replaying once on an authorizer
 * denial.
 */
export class GateAwareApiClient extends ApiClient {
  private readonly tokens: AuthTokenProvider;

  private readonly onGateSessionEnded: () => void;

  /**
   * @param options - The shared client's options, plus the gate handler.
   */
  constructor(options: GateAwareApiClientOptions) {
    super(options);
    this.tokens = options.auth;
    this.onGateSessionEnded = options.onGateSessionEnded;
  }

  /**
   * Sends a request through the shared client, then on an authorizer denial
   * refreshes once and replays once. A replay that is denied again calls
   * `onGateSessionEnded` and rejects with that denial.
   *
   * @param method - The HTTP method.
   * @param path - The path, resolved against the base URL.
   * @param options - The per request options.
   * @returns The response of the original request or of its one replay.
   * @throws {ApiError} The denial when the refresh finds no session or the
   *   replay is denied again, and any other failure unchanged.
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
        !isAuthorizerDenial(error) ||
        options.skipAuthRetry === true ||
        options.skipUnauthorizedHandling === true ||
        options.signal?.aborted === true
      ) {
        throw error;
      }
      const token = await this.tokens.refresh();
      if (token === null) {
        throw error;
      }
      try {
        return await super.request<T>(method, path, {
          ...options,
          skipAuthRetry: true,
        });
      } catch (replayError) {
        if (isAuthorizerDenial(replayError)) {
          this.onGateSessionEnded();
        }
        throw replayError;
      }
    }
  }
}
