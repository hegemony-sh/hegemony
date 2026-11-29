// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';

import { listConfigExchangeResourceFamilies } from '@/api/client';
import type { PlatformSyncResourceFamily } from '@/api/contract';
import type { MultiSelectOption } from '@/components/ui/multi-select';

import { buildFamilyOptions, familyLabel, resourceFamilyValues } from './platformSyncOptions';

/**
 * Resolves the supported platform-sync resource families from the backend so the
 * UI stays in sync with the serialization adapter registry (single source of truth).
 * Falls back to the static contract-derived list until the query resolves.
 */
export function useResourceFamilies(): {
  values: PlatformSyncResourceFamily[];
  options: MultiSelectOption[];
} {
  const query = useQuery({
    queryKey: ['config-exchange', 'resource-families'],
    queryFn: listConfigExchangeResourceFamilies,
    staleTime: 5 * 60 * 1000,
  });

  return useMemo(() => {
    const families = query.data?.families ?? [];
    if (families.length === 0) {
      return { values: resourceFamilyValues, options: buildFamilyOptions(resourceFamilyValues) };
    }
    const values = families.map((family) => family.value as PlatformSyncResourceFamily);
    const options = families.map((family) => ({
      value: family.value,
      label: family.label || familyLabel(family.value),
    }));
    return { values, options };
  }, [query.data]);
}
