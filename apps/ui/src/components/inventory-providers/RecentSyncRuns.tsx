// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RecentSyncRuns - a provider's sync runs, newest first, with runs that changed
 * nothing folded into one expandable line.
 */

import { Fragment, useState } from 'react';

import type { InventorySyncHistoryItem } from '@/api/contract';
import { StatusBadge } from '@/components/StatusBadge';
import { Button } from '@/components/ui/button';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { formatDateWithOffset } from '@/lib/formatters';
import { describeSyncRunChanges, foldQuietSyncRuns } from '@/lib/inventorySync';

function runBadge(status: string): 'success' | 'error' | 'partial' | 'running' {
  if (status === 'ok') return 'success';
  if (status === 'error') return 'error';
  if (status === 'partial') return 'partial';
  return 'running';
}

const SHORT = new Intl.DateTimeFormat('en-US', {
  month: 'short',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
  timeZone: 'UTC',
});
const TIME = new Intl.DateTimeFormat('en-US', {
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
  timeZone: 'UTC',
});

/** "Dec 16, 13:19 UTC"; the full timestamp with the local offset goes in a tooltip. */
function shortDate(iso: string): string {
  return `${SHORT.format(new Date(iso))} UTC`;
}

/** "Dec 16, 08:49 – 13:19 UTC", or both dates in full when the stretch spans midnight. */
function shortRange(fromIso: string, toIso: string): string {
  const from = new Date(fromIso);
  const to = new Date(toIso);
  if (from.toISOString().slice(0, 10) === to.toISOString().slice(0, 10)) {
    return `${SHORT.format(from)} – ${TIME.format(to)} UTC`;
  }
  return `${SHORT.format(from)} – ${SHORT.format(to)} UTC`;
}

function seconds(ms: number | null | undefined): string {
  return typeof ms === 'number' ? `${(ms / 1000).toFixed(1)} s` : '—';
}

function RunRow({ run }: { run: InventorySyncHistoryItem }) {
  const changes = describeSyncRunChanges(run);
  return (
    <TableRow>
      <TableCell className="whitespace-nowrap" title={formatDateWithOffset(run.started_at)}>
        {shortDate(run.started_at)}
      </TableCell>
      <TableCell className="text-muted-foreground">{run.trigger_source}</TableCell>
      <TableCell>
        <StatusBadge status={runBadge(run.status)} showDot>
          {run.status}
        </StatusBadge>
      </TableCell>
      <TableCell>
        {run.error_message ? (
          <span className="text-destructive">{run.error_message}</span>
        ) : changes.length ? (
          <span className="font-medium">{changes.join(' · ')}</span>
        ) : (
          <span className="text-muted-foreground">No changes</span>
        )}
      </TableCell>
      <TableCell className="text-right whitespace-nowrap text-muted-foreground">
        {seconds(run.duration_ms)}
      </TableCell>
    </TableRow>
  );
}

export function RecentSyncRuns({
  runs,
  fold = true,
}: {
  runs: InventorySyncHistoryItem[];
  fold?: boolean;
}) {
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const entries = fold
    ? foldQuietSyncRuns(runs)
    : runs.map((run) => ({ kind: 'run' as const, run }));

  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Started</TableHead>
          <TableHead>Trigger</TableHead>
          <TableHead>Status</TableHead>
          <TableHead>Changes</TableHead>
          <TableHead className="text-right">Duration</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {entries.map((entry) => {
          if (entry.kind === 'run') return <RunRow key={entry.run.id} run={entry.run} />;
          const key = entry.runs[0].id;
          const open = expanded.has(key);
          const durations = entry.runs.map((run) => run.duration_ms ?? 0);
          const newest = entry.runs[0];
          const oldest = entry.runs[entry.runs.length - 1];
          return (
            <Fragment key={key}>
              <TableRow className="bg-muted/40 hover:bg-muted/60">
                <TableCell className="whitespace-nowrap text-muted-foreground">
                  {shortRange(oldest.started_at, newest.started_at)}
                </TableCell>
                <TableCell />
                <TableCell>
                  <StatusBadge status="success" showDot>
                    ok
                  </StatusBadge>
                </TableCell>
                <TableCell>
                  <span className="text-muted-foreground">
                    {entry.runs.length} runs with no changes
                  </span>{' '}
                  <Button
                    variant="link"
                    size="sm"
                    className="h-auto p-0"
                    onClick={() =>
                      setExpanded((current) => {
                        const next = new Set(current);
                        if (open) next.delete(key);
                        else next.add(key);
                        return next;
                      })
                    }
                  >
                    {open ? 'Collapse' : 'Show'}
                  </Button>
                </TableCell>
                <TableCell className="text-right whitespace-nowrap text-muted-foreground">
                  {seconds(Math.min(...durations))} – {seconds(Math.max(...durations))}
                </TableCell>
              </TableRow>
              {open && entry.runs.map((run) => <RunRow key={run.id} run={run} />)}
            </Fragment>
          );
        })}
      </TableBody>
    </Table>
  );
}
