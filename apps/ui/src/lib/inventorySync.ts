// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type {
  InventoryObjectTypeManifest,
  InventoryProviderConfigRead,
  InventorySyncHistoryItem,
} from '@/api/contract';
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
    return {
      text: 'Manual only',
      title: 'Automatic sync is off for this provider; use Sync Now',
    };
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

export interface ProviderHealth {
  badge: 'success' | 'error' | 'partial' | 'running' | 'inactive' | 'default';
  label: string;
  /** Whether the provider needs an operator: failing, partial or broken config. */
  attention: boolean;
}

/**
 * One word for a provider's state, folding enabled, config validity and the last
 * sync outcome together: the list and the detail header both lead with it.
 */
export function describeProviderHealth(
  provider: Pick<
    InventoryProviderConfigRead,
    'enabled' | 'config_valid' | 'last_sync_status' | 'last_sync_at'
  >,
): ProviderHealth {
  if (!provider.enabled) return { badge: 'inactive', label: 'Disabled', attention: false };
  if (provider.config_valid === false) {
    return { badge: 'error', label: 'Invalid config', attention: true };
  }
  switch (provider.last_sync_status) {
    case 'error':
      return { badge: 'error', label: 'Failing', attention: true };
    case 'partial':
      return { badge: 'partial', label: 'Partial', attention: true };
    case 'running':
      return { badge: 'running', label: 'Syncing', attention: false };
    case 'ok':
      return { badge: 'success', label: 'Healthy', attention: false };
    default:
      return { badge: 'default', label: 'Never synced', attention: false };
  }
}

/** A connection test older than this is shown as stale. */
export const CONNECTION_TEST_STALE_MS = 24 * 60 * 60 * 1000;

/** Whether the last connection test is old enough that its result no longer says much. */
export function isConnectionTestStale(lastTestedAt: string | null | undefined): boolean {
  if (!lastTestedAt) return false;
  return serverNow() - new Date(lastTestedAt).getTime() > CONNECTION_TEST_STALE_MS;
}

/** How often the scheduler runs a provider, in words: "every 30 min", "manual only". */
export function describeSyncInterval(seconds: number | null | undefined): string {
  const value = seconds ?? 0;
  if (value <= 0) return 'Manual only';
  if (value < 3600) return `Every ${Math.round(value / 60)} min`;
  if (value % 3600 === 0) return `Every ${value / 3600} h`;
  return `Every ${Math.round(value / 60)} min`;
}

/** Whether a sync run changed anything: rows or sites added, updated, gone stale or back. */
export function syncRunChanged(run: InventorySyncHistoryItem): boolean {
  return (
    (run.items_added ?? 0) +
      (run.items_updated ?? 0) +
      (run.items_stale ?? 0) +
      (run.items_restored ?? 0) +
      (run.sites_added ?? 0) +
      (run.sites_updated ?? 0) +
      (run.sites_stale ?? 0) +
      (run.sites_restored ?? 0) >
    0
  );
}

/** A sync run's changes as short parts ("+14 added", "2 stale"); empty when it changed nothing. */
export function describeSyncRunChanges(run: InventorySyncHistoryItem): string[] {
  const parts: string[] = [];
  if (run.items_added) parts.push(`+${run.items_added} added`);
  if (run.items_updated) parts.push(`${run.items_updated} updated`);
  if (run.items_stale) parts.push(`${run.items_stale} stale`);
  if (run.items_restored) parts.push(`${run.items_restored} restored`);
  const sites =
    (run.sites_added ?? 0) +
    (run.sites_updated ?? 0) +
    (run.sites_stale ?? 0) +
    (run.sites_restored ?? 0);
  if (sites) parts.push(`${sites} site change${sites === 1 ? '' : 's'}`);
  return parts;
}

/** Either one run, or a stretch of consecutive successful runs that changed nothing. */
export type SyncRunEntry =
  | { kind: 'run'; run: InventorySyncHistoryItem }
  | { kind: 'quiet'; runs: InventorySyncHistoryItem[] };

/**
 * Folds consecutive successful no-change runs into one entry, so a history of
 * "0 added, 0 updated" every half hour reads as one line and the runs that did
 * something stand out. A failed run is never folded.
 */
export function foldQuietSyncRuns(runs: InventorySyncHistoryItem[]): SyncRunEntry[] {
  const entries: SyncRunEntry[] = [];
  for (const run of runs) {
    const quiet = run.status === 'ok' && !syncRunChanged(run);
    const last = entries[entries.length - 1];
    if (quiet && last?.kind === 'quiet') {
      last.runs.push(run);
    } else if (quiet) {
      entries.push({ kind: 'quiet', runs: [run] });
    } else {
      entries.push({ kind: 'run', run });
    }
  }
  // A stretch of one is just a run.
  return entries.map((entry) =>
    entry.kind === 'quiet' && entry.runs.length === 1 ? { kind: 'run', run: entry.runs[0] } : entry,
  );
}

const GROUP_ACRONYMS = new Set(['dcim', 'ipam', 'vpn']);

/** A manifest group id as a heading: "dcim" -> "DCIM", "custom_objects" -> "Custom objects". */
export function objectTypeGroupLabel(group: string | null | undefined): string {
  if (!group) return 'Other';
  if (GROUP_ACRONYMS.has(group)) return group.toUpperCase();
  const words = group.replace(/_/g, ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export interface ObjectTypeGroup {
  group: string;
  label: string;
  types: InventoryObjectTypeManifest[];
}

/** Object types grouped by their manifest group, groups and types sorted by label. */
export function groupObjectTypes(types: InventoryObjectTypeManifest[]): ObjectTypeGroup[] {
  const byGroup = new Map<string, InventoryObjectTypeManifest[]>();
  for (const type of types) {
    const group = type.group ?? '';
    byGroup.set(group, [...(byGroup.get(group) ?? []), type]);
  }
  return [...byGroup.entries()]
    .map(([group, members]) => ({
      group,
      label: objectTypeGroupLabel(group),
      types: [...members].sort((a, b) => a.display_name.localeCompare(b.display_name)),
    }))
    .sort((a, b) => a.label.localeCompare(b.label));
}
