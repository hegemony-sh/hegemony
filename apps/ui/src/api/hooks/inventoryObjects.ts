// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * React Query hooks for the generic inventory object store.
 *
 * Backed by the schema-driven endpoints: object-type manifests
 * (`GET /inventory/object-types`) and the generic objects of a registered type
 * (`GET /inventory/objects/{object_type}` and `/{object_id}`).
 */
import { useQuery } from '@tanstack/react-query';

import {
  getInventoryObject,
  getInventoryObjectReferencedBy,
  getInventoryObjectTypeCounts,
  listInventoryObjectReferencedBy,
  listInventoryObjects,
  listInventoryObjectTypes,
  resolveInventoryObject,
} from '../client';
import type { InventoryObjectListParams } from '../contract';

export function useInventoryObjectTypes(providerId?: string, providerType?: string) {
  return useQuery({
    queryKey: ['inventory', 'object-types', providerId, providerType],
    queryFn: () => listInventoryObjectTypes(providerId, providerType),
    staleTime: 60_000,
  });
}

/**
 * How many objects of each type exist, so a caller can skip the empty ones.
 *
 * A plugin registers every type it can serve, which is a far longer list than an estate
 * holds: the NetBox plugin declares every family NetBox models, and a provider reads the
 * few its config names. Navigation built from the manifests alone would be mostly empty
 * pages. Pass `providerId` to count only what that provider synced.
 */
export function useInventoryObjectTypeCounts(includeStale = false, providerId?: string) {
  return useQuery({
    queryKey: ['inventory', 'object-type-counts', includeStale, providerId ?? null],
    queryFn: () => getInventoryObjectTypeCounts(includeStale, providerId),
    staleTime: 60_000,
  });
}

export function useInventoryObjects(
  objectType: string | undefined,
  options: InventoryObjectListParams = {},
) {
  return useQuery({
    queryKey: ['inventory', 'objects', objectType, options],
    queryFn: () => listInventoryObjects(objectType as string, options),
    enabled: Boolean(objectType),
  });
}

export function useInventoryObject(objectType: string | undefined, objectId: string | undefined) {
  return useQuery({
    queryKey: ['inventory', 'object', objectType, objectId],
    queryFn: () => getInventoryObject(objectType as string, objectId as string),
    enabled: Boolean(objectType) && Boolean(objectId),
  });
}

/**
 * The object a relationship points at, by exact provider identity.
 *
 * `null` means the target is not in the store (never synced, or since removed): a
 * caller shows a plain label for it rather than an error.
 */
export function useResolvedInventoryObject(
  objectType: string | undefined,
  providerId: string | undefined,
  externalId: string | undefined,
) {
  return useQuery({
    queryKey: ['inventory', 'object-resolve', providerId, objectType, externalId],
    queryFn: () =>
      resolveInventoryObject(objectType as string, providerId as string, externalId as string),
    enabled: Boolean(objectType) && Boolean(providerId) && Boolean(externalId),
  });
}

/** What points at an object: counts by source type and relationship. */
export function useInventoryObjectReferencedBy(
  objectType: string | undefined,
  objectId: string | undefined,
) {
  return useQuery({
    queryKey: ['inventory', 'referenced-by', objectType, objectId],
    queryFn: () => getInventoryObjectReferencedBy(objectType as string, objectId as string),
    enabled: Boolean(objectType) && Boolean(objectId),
  });
}

/** One page of the objects of one type pointing at an object through one relationship. */
export function useInventoryObjectReferencedByPage(
  objectType: string | undefined,
  objectId: string | undefined,
  sourceObjectType: string | undefined,
  options: { rel?: string; page?: number; per_page?: number } = {},
  enabled = true,
) {
  return useQuery({
    queryKey: ['inventory', 'referenced-by', objectType, objectId, sourceObjectType, options],
    queryFn: () =>
      listInventoryObjectReferencedBy(
        objectType as string,
        objectId as string,
        sourceObjectType as string,
        options,
      ),
    enabled: enabled && Boolean(objectType) && Boolean(objectId) && Boolean(sourceObjectType),
  });
}
