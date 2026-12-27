/** The routed application, inside the one `AuthProvider` the API client shares. */

import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import { AuthProvider } from '@webbpulse/auth/react';

import { api } from './api';
import {
  Layout,
  LegalAcceptancePrompt,
  RequireAuth,
  RequireGuest,
  RouteErrorBoundary,
  StepUpBoundary,
} from './components';
import {
  ApiKeys,
  Audit,
  ConnectModule,
  ConnectProvider,
  GitHubCreated,
  GitHubSettings,
  GitHubSetup,
  ModuleDetail,
  NewWorkspace,
  NotFound,
  Privacy,
  ProjectDetail,
  Projects,
  ProviderDetail,
  Registry,
  RunDetail,
  Runs,
  Security,
  SignIn,
  TerraformLogin,
  Terms,
  Workspaces,
  workspaceRoutes,
} from './pages';
import './styles/globals.css';

/**
 * The routes, so a test can mount them inside its own router, behind an error
 * boundary that a navigation resets.
 *
 * @returns The route tree.
 */
export function AppRoutes(): React.ReactElement {
  return (
    <RouteErrorBoundary>
      <Routes>
        <Route
          path="/sign-in"
          element={
            <RequireGuest>
              <SignIn />
            </RequireGuest>
          }
        />
        <Route path="/terms" element={<Terms />} />
        <Route path="/privacy" element={<Privacy />} />
        <Route
          path="/oauth/authorize"
          element={
            <RequireAuth>
              <TerraformLogin />
            </RequireAuth>
          }
        />
        <Route
          element={
            <RequireAuth>
              <Layout banner={<LegalAcceptancePrompt />} />
            </RequireAuth>
          }
        >
          <Route path="/" element={<Navigate to="/workspaces" replace />} />
          <Route path="/workspaces" element={<Workspaces />} />
          <Route path="/workspaces/new" element={<NewWorkspace />} />
          {workspaceRoutes()}
          <Route path="/projects" element={<Projects />} />
          <Route path="/projects/:projectId" element={<ProjectDetail />} />
          <Route path="/runs" element={<Runs />} />
          <Route path="/runs/:runId" element={<RunDetail />} />
          <Route path="/registry" element={<Registry />} />
          <Route path="/registry/new" element={<ConnectModule />} />
          <Route path="/registry/providers/new" element={<ConnectProvider />} />
          <Route
            path="/registry/providers/:namespace/:type"
            element={<ProviderDetail />}
          />
          <Route
            path="/registry/:namespace/:name/:provider"
            element={<ModuleDetail />}
          />
          <Route path="/settings/api-keys" element={<ApiKeys />} />
          <Route path="/settings/security" element={<Security />} />
          <Route path="/settings/audit" element={<Audit />} />
          <Route path="/settings/github" element={<GitHubSettings />} />
          <Route path="/settings/github/created" element={<GitHubCreated />} />
          <Route path="/settings/github/setup" element={<GitHubSetup />} />
        </Route>
        <Route path="*" element={<NotFound />} />
      </Routes>
    </RouteErrorBoundary>
  );
}

/**
 * The application.
 *
 * `AuthProvider` is given the API's own auth client, so the session the guards
 * read is the one the API client refreshes through rather than a second copy
 * with its own token. `AuthProvider` also mounts the shared
 * `useIdentityCacheClear`, which empties the polled query cache whenever the
 * signed-in identity changes. `StepUpBoundary` inside it owns the one password prompt
 * every step-up gated call goes through. The router commits each navigation synchronously rather
 * inside a transition, so the page on screen always follows the address bar even
 * while polled pages keep rendering. The theme lives in a store outside the
 * tree, because it is a property of the browser rather than of the session and
 * should survive a sign out.
 *
 * @returns The application root.
 */
export function App(): React.ReactElement {
  return (
    <BrowserRouter useTransitions={false}>
      <AuthProvider client={api.getAuthClient()}>
        <StepUpBoundary>
          <AppRoutes />
        </StepUpBoundary>
      </AuthProvider>
    </BrowserRouter>
  );
}

export default App;
