// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SyncTimeline - a provider's recent sync runs as bars, oldest on the left.
 *
 * Height is the run's duration, colour its outcome, so a slow run, a failure or
 * the one run that changed something stands out from a row of quiet ones.
 */

import type { InventorySyncHistoryItem } from '@/api/contract';
import { formatDateWithOffset } from '@/lib/formatters';
import { describeSyncRunChanges, syncRunChanged } from '@/lib/inventorySync';
import { cn } from '@/lib/utils';

function barTone(run: InventorySyncHistoryItem): string {
  if (run.status === 'error') return 'bg-destructive';
  if (run.status === 'partial') return 'bg-warning';
  if (run.status === 'running') return 'bg-muted-foreground';
  return syncRunChanged(run) ? 'bg-success' : 'bg-success/40';
}

export function SyncTimeline({ runs }: { runs: InventorySyncHistoryItem[] }) {
  const ordered = [...runs].reverse();
  const longest = Math.max(1, ...ordered.map((run) => run.duration_ms ?? 0));

  return (
    <div className="space-y-2">
      <div className="flex h-24 items-end gap-1 border-b border-border pb-px" aria-hidden="true">
        {ordered.map((run) => {
          const changes = describeSyncRunChanges(run);
          const height = Math.max(8, Math.round(((run.duration_ms ?? 0) / longest) * 100));
          return (
            <div
              key={run.id}
              className={cn('min-w-1 flex-1 rounded-t-sm', barTone(run))}
              style={{ height: `${height}%` }}
              title={`${formatDateWithOffset(run.started_at)} · ${run.status} · ${
                changes.length ? changes.join(', ') : 'no changes'
              }${typeof run.duration_ms === 'number' ? ` · ${(run.duration_ms / 1000).toFixed(1)} s` : ''}`}
            />
          );
        })}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <span>{ordered.length > 0 ? formatDateWithOffset(ordered[0].started_at) : ''}</span>
        <span className="flex items-center gap-3">
          <span className="flex items-center gap-1">
            <span className="h-2 w-2 rounded-sm bg-success/40" /> no changes
          </span>
          <span className="flex items-center gap-1">
            <span className="h-2 w-2 rounded-sm bg-success" /> changes
          </span>
          <span className="flex items-center gap-1">
            <span className="h-2 w-2 rounded-sm bg-warning" /> partial
          </span>
          <span className="flex items-center gap-1">
            <span className="h-2 w-2 rounded-sm bg-destructive" /> failed
          </span>
          <span>· bar height = duration</span>
        </span>
        <span>latest</span>
      </div>
    </div>
  );
}
