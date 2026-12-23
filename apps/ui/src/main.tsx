// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ReactQueryDevtools } from '@tanstack/react-query-devtools';

import { apiRateLimitWaitMs } from './api/client';
import { AuthProvider } from './auth';
import { RootLayout, routeChildren } from './App.tsx';
import { orgSwitchLandingPath } from './lib/orgSwitchLanding';
import { installServerClockSync } from './lib/serverClock';
// React Flow styles must be imported BEFORE our CSS for proper cascade
import '@xyflow/react/dist/style.css';
import 'sonner/dist/styles.css';
import './index.css';

const MAX_RETRY_DELAY_MS = 30000;

// Custom retry logic: retry more for network errors (API restart), less for HTTP errors
const shouldRetryQuery = (failureCount: number, error: unknown): boolean => {
  // Network errors (API down, connection refused) - retry up to 5 times
  // Different browsers report network failures differently
  if (
    error instanceof TypeError &&
    (error.message.includes('fetch') ||
      error.message.includes('network') ||
      error.message.includes('Failed to fetch') ||
      error.message === 'Network request failed')
  ) {
    return failureCount < 5;
  }
  // For API errors with status codes, check if it's a server error
  if (error && typeof error === 'object' && 'status' in error) {
    const status = (error as { status: number }).status;
    // Don't retry client errors (4xx) except 408 (timeout) and 429 (rate limit)
    if (status >= 400 && status < 500 && status !== 408 && status !== 429) {
      return false;
    }
    // Asked to wait longer than a page should: show the error, don't retry early
    if (apiRateLimitWaitMs(error) > MAX_RETRY_DELAY_MS) {
      return false;
    }
    // Retry server errors (5xx) up to 3 times
    if (status >= 500) {
      return failureCount < 3;
    }
  }
  // Default: retry once
  return failureCount < 1;
};

// Exponential backoff: 1s, 2s, 4s, 8s, max 30s; longer when a 429's Retry-After asks for it
const retryDelay = (attemptIndex: number, error: unknown): number => {
  const backoff = Math.min(1000 * 2 ** attemptIndex, MAX_RETRY_DELAY_MS);
  return Math.max(backoff, apiRateLimitWaitMs(error));
};

const queryDevtoolsDisabledValues = ['0', 'false', 'no', 'off'];
const queryDevtoolsSetting = import.meta.env.HEGEMONY_UI_QUERY_DEVTOOLS_ENABLED;
const queryDevtoolsEnvValue = queryDevtoolsSetting?.trim().toLowerCase();
const isQueryDevtoolsDisabled = queryDevtoolsDisabledValues.includes(queryDevtoolsEnvValue ?? '');
const showQueryDevtools = import.meta.env.DEV && !isQueryDevtoolsDisabled;

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 5000, // Consider data fresh for 5s
      refetchOnWindowFocus: true, // Refetch when tab regains focus
      retry: shouldRetryQuery,
      retryDelay,
    },
  },
});

const router = createBrowserRouter([
  {
    path: '/',
    element: <RootLayout />,
    children: routeChildren,
  },
]);

// Track the server clock from every API response so live durations don't
// depend on a possibly-drifting browser clock.
installServerClockSync();

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <AuthProvider
        orgSwitchLanding={(pathname) => orgSwitchLandingPath(routeChildren, pathname)}
        // Through the router, so it renders the page it is put on. flushSync
        // commits the new location before the sign-in completes: the router
        // otherwise applies it as a transition, the app renders first at the
        // callback URL (`/`), and its index redirect to /home wins.
        replaceLocation={(to) => router.navigate(to, { replace: true, flushSync: true })}
      >
        <RouterProvider router={router} />
      </AuthProvider>
      {showQueryDevtools ? <ReactQueryDevtools initialIsOpen={false} /> : null}
    </QueryClientProvider>
  </StrictMode>,
);
