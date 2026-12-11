/** The error boundary around the routes, reset by navigating away. */

import { Spinner } from '@webbpulse/ui';
import type { ReactNode } from 'react';
import { useLocation } from 'react-router-dom';
import { ErrorBoundary, type ErrorFallbackProps } from '@webbpulse/app-shell';

import { Button } from './Button';

/** Props for {@link RouteErrorBoundary}. */
export interface RouteErrorBoundaryProps {
  children: ReactNode;
}

/**
 * Catches what a page throws while rendering and draws a fallback in its
 * place, keyed to the pathname so moving to another page recovers. A chunk
 * that a deploy pruned reloads the page once instead.
 *
 * @param props - The routes to guard.
 * @returns The children, or the fallback after they threw.
 */
export function RouteErrorBoundary({
  children,
}: RouteErrorBoundaryProps): React.ReactElement {
  const { pathname } = useLocation();
  return (
    <ErrorBoundary resetKey={pathname} fallback={RouteErrorFallback}>
      {children}
    </ErrorBoundary>
  );
}

/**
 * The page drawn in place of one that threw: a loading screen while a chunk
 * reload is on its way, otherwise the failure and a way to try again.
 *
 * @param props - The caught error and how to recover from it.
 * @returns The fallback page.
 */
export function RouteErrorFallback({
  retry,
  isChunkError,
  reloading,
}: ErrorFallbackProps): React.ReactElement {
  if (reloading) {
    return (
      <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3 text-center">
        <Spinner label="Loading the latest version" />
        <p className="text-sm text-text-muted">Loading the latest version.</p>
      </div>
    );
  }
  return (
    <div
      role="alert"
      className="flex min-h-[60vh] flex-col items-center justify-center text-center"
    >
      <h1 className="text-lg font-semibold text-text-strong">
        {isChunkError ? 'A new version is available' : 'Something went wrong'}
      </h1>
      <p className="mt-1 text-sm text-text-muted">
        {isChunkError
          ? 'Reload to pick up the latest version of the page.'
          : 'This page failed to load. Try again, or go to another page.'}
      </p>
      <Button className="mt-6" onClick={retry}>
        {isChunkError ? 'Reload' : 'Try again'}
      </Button>
    </div>
  );
}
