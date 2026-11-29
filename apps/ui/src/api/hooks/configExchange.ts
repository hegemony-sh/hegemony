// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * React Query hooks for the Configuration Exchange façade.
 *
 * Backed by the projection (`GET /config-exchange/projection`) and the
 * dispatch endpoint (`POST /config-exchange/operations`).
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import {
  buildConfigExchangeTransferBundle,
  dispatchConfigExchangeOperation,
  getConfigExchangeOperation,
  listConfigExchangeProjection,
  listConfigExchangeTransferFlows,
  listOrganizations,
} from '../client';
import type {
  ConfigExchangeOperationRequest,
  ConfigExchangeProjectionFilters,
  ConfigExchangeTransferRequest,
} from '../contract';

const PROJECTION_KEY = ['config-exchange', 'projection'] as const;

export function configExchangeProjectionKey(filters: ConfigExchangeProjectionFilters = {}) {
  return [...PROJECTION_KEY, filters] as const;
}

export function useConfigExchangeProjection(filters: ConfigExchangeProjectionFilters = {}) {
  return useQuery({
    queryKey: configExchangeProjectionKey(filters),
    queryFn: () => listConfigExchangeProjection(filters),
    staleTime: 10_000,
  });
}

export function useConfigExchangeOperation(correlationId: string | null | undefined) {
  return useQuery({
    queryKey: ['config-exchange', 'operation', correlationId],
    queryFn: () => getConfigExchangeOperation(correlationId as string),
    enabled: Boolean(correlationId),
  });
}

export function useDispatchConfigExchangeOperation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (request: ConfigExchangeOperationRequest) =>
      dispatchConfigExchangeOperation(request),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: PROJECTION_KEY });
    },
  });
}

/** Active organizations, as the source and target choices of a transfer. */
export function useConfigExchangeTransferOrganizations() {
  return useQuery({
    queryKey: ['config-exchange', 'transfer', 'organizations'],
    queryFn: () => listOrganizations(),
    staleTime: 30_000,
  });
}

/** Flows of the organization with this slug that can be copied to another one. */
export function useConfigExchangeTransferFlows(organization: string) {
  return useQuery({
    queryKey: ['config-exchange', 'transfer', 'flows', organization],
    queryFn: () => listConfigExchangeTransferFlows(organization),
    enabled: Boolean(organization),
  });
}

/** Builds the bundle that copies flows between organizations; applies nothing. */
export function useBuildConfigExchangeTransferBundle() {
  return useMutation({
    mutationFn: (request: ConfigExchangeTransferRequest) =>
      buildConfigExchangeTransferBundle(request),
  });
}
