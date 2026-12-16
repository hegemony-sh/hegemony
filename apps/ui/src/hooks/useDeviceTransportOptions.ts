// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Device-transport ids a user can pick: the installed
 * `hegemony.device_transports` plugins, for a device's SSH transport and for
 * a step's transport override.
 */
import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { getInstalledPlugins } from '@/api/client';

/** Shown when the installed-plugins list is empty or still loading. */
const FALLBACK_TRANSPORT_ID = 'netmiko';

/**
 * Where the list came from: `ready` lists installed plugins; otherwise `ids`
 * holds the netmiko fallback (plus `current`) and the caller says why.
 */
export type DeviceTransportCatalogStatus = 'loading' | 'error' | 'empty' | 'ready';

export interface DeviceTransportOptions {
  /** Sorted transport ids; never empty. */
  ids: string[];
  status: DeviceTransportCatalogStatus;
}

/**
 * Sorted transport ids. `current` stays selectable even when its wheel is
 * gone from this install, so editing never silently drops a saved value.
 */
export function useDeviceTransportOptions(current?: string | null): DeviceTransportOptions {
  const {
    data: installedPlugins,
    isPending,
    isError,
  } = useQuery({
    queryKey: ['installed-plugins'],
    queryFn: getInstalledPlugins,
    staleTime: 5 * 60 * 1000,
    retry: false,
  });

  return useMemo(() => {
    const ids = new Set<string>();
    const group = installedPlugins?.groups.find((g) => g.group === 'hegemony.device_transports');
    for (const t of group?.types ?? []) if (t.type_name) ids.add(t.type_name);
    const listed = ids.size > 0;
    if (!listed) ids.add(FALLBACK_TRANSPORT_ID);
    // Radix Select forbids an empty-string item value, so never add ''.
    if (current) ids.add(current);
    const status: DeviceTransportCatalogStatus = isError
      ? 'error'
      : isPending
        ? 'loading'
        : listed
          ? 'ready'
          : 'empty';
    return { ids: [...ids].sort(), status };
  }, [installedPlugins, isPending, isError, current]);
}
