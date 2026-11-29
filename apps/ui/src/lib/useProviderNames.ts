// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';

import { listInventoryProviders } from '@/api/client';
import { usePermissions } from '@/auth';
import type { ColumnFilterOption } from '@/components/DataTable';
import { providerSourceLabel } from './inventory-source';

/**
 * A source badge should read a name, not an id. Provider ids are
 * `{type}:{name}` in the default organization and `{type}:{name}:{org uuid}`
 * elsewhere, so the raw id is at best noisy and at worst forty characters of
 * UUID. The providers list is admin-only; for everyone else the id is
 * formatted without its org suffix, which is the same text minus the noise.
 */
export function useProviderNames(): (providerId: string | null | undefined) => string {
  const { can } = usePermissions();
  const allowed = can('GET', '/inventory/providers');
  const { data } = useQuery({
    queryKey: ['inventory-providers', 'names'],
    queryFn: () => listInventoryProviders(true),
    enabled: allowed,
    staleTime: 60_000,
  });
  return useMemo(() => {
    const names = new Map<string, string>();
    for (const provider of data ?? []) {
      names.set(provider.id, provider.name);
    }
    return (providerId) => {
      const id = providerId || 'local';
      if (id === 'local') return 'local';
      const name = names.get(id);
      return name ? `${id.split(':')[0]}: ${name}` : providerSourceLabel(id);
    };
  }, [data]);
}

/**
 * Options for a table's Provider select filter: every provider the user may
 * list, plus whichever ids the caller passes in. The second half is what a
 * non-admin gets - they cannot list providers, but the providers that actually
 * appear in the table are still worth filtering by. Callers pass the ids they
 * have seen so far rather than only the current page's, because a provider
 * filter narrows the rows it would otherwise be recomputed from. Deleted
 * providers are left out unless the caller saw their rows.
 */
export function useProviderFilterOptions(seenIds: readonly string[]): ColumnFilterOption[] {
  const { can } = usePermissions();
  const allowed = can('GET', '/inventory/providers');
  const { data } = useQuery({
    queryKey: ['inventory-providers', 'names'],
    queryFn: () => listInventoryProviders(true),
    enabled: allowed,
    staleTime: 60_000,
  });
  const providerName = useProviderNames();
  return useMemo(() => {
    const ids = new Set<string>(seenIds);
    for (const provider of data ?? []) {
      if (!provider.deleted_at) ids.add(provider.id);
    }
    return Array.from(ids)
      .sort()
      .map((id) => ({ value: id, label: providerName(id) }));
  }, [data, providerName, seenIds]);
}
