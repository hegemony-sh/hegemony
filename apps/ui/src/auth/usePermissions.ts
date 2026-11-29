// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RBAC-driven permission checks for the UI.
 *
 * Instead of hardcoding role names ("requires operator") in components, ask
 * the backend what the current caller can do in their active org via
 * `GET /auth/capabilities`, then gate controls on `can(method, path)`. The
 * decision is computed server-side with the same predicates the middleware
 * enforces, so it stays correct even when route policies or overrides change.
 */
import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { getCapabilities } from '../api/client';
import type { CapabilityItem } from '../api/contract';

export interface PermissionChecker {
  /** True if the caller may call METHOD path (template path, e.g. "/secrets/{secret_id}"). */
  can: (method: string, path: string) => boolean;
  /** The route's required policy name (for messaging), if known. */
  requiredPolicy: (method: string, path: string) => string | undefined;
  /**
   * Which kind of role the route's policy names, if known: an organization
   * membership role on an `org` route, a platform-wide role on a `platform`
   * route (where organization roles do not apply).
   */
  requiredScope: (method: string, path: string) => CapabilityItem['scope'] | undefined;
  isLoading: boolean;
  /**
   * True once the capability fetch has failed and stopped retrying.
   *
   * `can()` fails open, which is right for gating controls the backend
   * re-checks anyway. It is wrong for deciding whether to *make* a request
   * that 403s by design: with no data every route is unknown, so a caller
   * that only waits for `isLoading` fires exactly the call it meant to
   * avoid. Those callers gate on this too and fail closed.
   */
  isError: boolean;
}

export function usePermissions(): PermissionChecker {
  const { data, isLoading, isError } = useQuery({
    queryKey: ['auth', 'capabilities'],
    queryFn: getCapabilities,
    staleTime: 5 * 60 * 1000,
    gcTime: 10 * 60 * 1000,
    // Settle fast on failure: callers fail open (unknown route → allowed, backend
    // still enforces), so a slow retry storm would only keep RequirePermission
    // blank. One quick retry tolerates a transient blip without stalling the UI.
    retry: 1,
    refetchOnWindowFocus: false,
  });

  return useMemo(() => {
    const map = new Map<string, CapabilityItem>();
    for (const item of data ?? []) {
      map.set(`${item.method} ${item.path}`, item);
    }
    const lookup = (method: string, path: string) =>
      map.get(`${method} ${path}`) ?? map.get(`* ${path}`);

    return {
      // Unknown route (not in the policy map) → don't lock the UI; the backend
      // still enforces. Known route → use the server-computed decision.
      can: (method, path) => {
        const item = lookup(method, path);
        return item ? item.allowed : true;
      },
      requiredPolicy: (method, path) => lookup(method, path)?.policy,
      requiredScope: (method, path) => lookup(method, path)?.scope,
      isLoading,
      isError,
    };
  }, [data, isLoading, isError]);
}
