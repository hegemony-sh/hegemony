// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { InventoryProviderConfigRead } from '@/api/contract';
import { formatDateWithOffset, formatRelativeTime } from './formatters';
import { serverNow } from './serverClock';

type ScheduleFields = Pick<
  InventoryProviderConfigRead,
  'sync_interval_seconds' | 'next_sync_at' | 'last_sync_status'
>;

export interface NextSyncDescription {
  /** Short enough for a table cell: "in 4 min", "Due now", "Manual only". */
  text: string;
  /** The full timestamp or the reason, for a tooltip. */
  title: string;
}

/** When the scheduler will run this provider next, in words a list cell can hold. */
export function describeNextSync(provider: ScheduleFields): NextSyncDescription {
  if ((provider.sync_interval_seconds ?? 0) <= 0) {
    return { text: 'Manual only', title: 'Automatic sync is off for this provider; use Sync Now' };
  }
  if (provider.last_sync_status === 'running') {
    return { text: 'Running now', title: 'A sync is in progress' };
  }
  if (!provider.next_sync_at) {
    return { text: 'Due now', title: 'Runs on the next scheduler tick' };
  }
  const scheduled = formatDateWithOffset(provider.next_sync_at);
  if (new Date(provider.next_sync_at).getTime() <= serverNow()) {
    return {
      text: 'Due now',
      title: `Scheduled for ${scheduled}; runs on the next scheduler tick`,
    };
  }
  return { text: formatRelativeTime(provider.next_sync_at), title: scheduled };
}

export interface SyncStatusPresentation {
  badge: 'success' | 'error' | 'partial' | 'running' | 'default';
  label: string;
}

/** The last sync's outcome as a badge; a provider that never synced is not an error. */
export function describeSyncStatus(
  status: InventoryProviderConfigRead['last_sync_status'] | undefined,
): SyncStatusPresentation {
  switch (status) {
    case 'ok':
      return { badge: 'success', label: 'OK' };
    case 'error':
      return { badge: 'error', label: 'Error' };
    case 'partial':
      return { badge: 'partial', label: 'Partial' };
    case 'running':
      return { badge: 'running', label: 'Running' };
    default:
      return { badge: 'default', label: 'Never synced' };
  }
}
