// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Child runs in the grouped Runs list: the tree below a top-level run, and the
 * "Runs inside" summary its row shows.
 *
 * A parent flow's `flow.run` step starts a child run, which may start more.
 * The grouped list shows top-level runs only; each row summarizes every run
 * below it (from `RunListItem.descendants`) and opens into the tree that
 * `GET /runs/{run_id}/tree` returns. Everything here is pure, so the rules
 * are unit-tested without a browser (`e2e/run-tree.spec.ts`).
 */

import type { RunDescendantSummary, RunTreeNode } from '@/api/contract';

/** A run in the tree, with the runs it started. */
export interface RunTreeItem {
  node: RunTreeNode;
  children: RunTreeItem[];
  /** Every run below this one, however deep, that the tree holds. */
  descendantCount: number;
}

/**
 * Nest the endpoint's flat list under the root run `rootId`.
 *
 * The endpoint lists runs depth first with siblings oldest first, and that
 * order is kept. A run whose parent is not in the list (only possible if the
 * list was cut) is shown at the top level rather than dropped.
 */
export function buildRunTree(rootId: string, nodes: readonly RunTreeNode[]): RunTreeItem[] {
  const items = new Map<string, RunTreeItem>();
  for (const node of nodes) {
    items.set(node.id, { node, children: [], descendantCount: 0 });
  }
  const top: RunTreeItem[] = [];
  for (const node of nodes) {
    const item = items.get(node.id) as RunTreeItem;
    const parent = node.parent_run_id === rootId ? undefined : items.get(node.parent_run_id);
    if (parent && parent !== item) {
      parent.children.push(item);
    } else {
      top.push(item);
    }
  }
  const count = (item: RunTreeItem): number => {
    item.descendantCount = item.children.reduce((sum, child) => sum + 1 + count(child), 0);
    return item.descendantCount;
  };
  top.forEach(count);
  return top;
}

/** One row of an open group, with what its tree connectors need. */
export interface RunTreeRow {
  item: RunTreeItem;
  /** 1 for a direct child of the top-level run. */
  depth: number;
  /**
   * One entry per level above this row: whether that level's vertical line
   * carries on past this row (the ancestor there has siblings still to come).
   */
  guides: boolean[];
  /** The last of its siblings: its connector stops at the row's middle. */
  isLast: boolean;
  /** Has children and they are showing. */
  expanded: boolean;
}

/**
 * The rows an open group shows, top to bottom. Every run with children is
 * open unless its id is in `collapsed`, so a group opens fully expanded and
 * each nested run folds away on its own.
 */
export function visibleTreeRows(
  items: readonly RunTreeItem[],
  collapsed: ReadonlySet<string>,
): RunTreeRow[] {
  const rows: RunTreeRow[] = [];
  const walk = (level: readonly RunTreeItem[], guides: boolean[]) => {
    level.forEach((item, index) => {
      const isLast = index === level.length - 1;
      const expanded = item.children.length > 0 && !collapsed.has(item.node.id);
      rows.push({ item, depth: guides.length + 1, guides, isLast, expanded });
      if (expanded) walk(item.children, [...guides, !isLast]);
    });
  };
  walk(items, []);
  return rows;
}

/** Ids of every run in the tree that has children: what "Collapse all" folds. */
export function treeParentIds(items: readonly RunTreeItem[]): string[] {
  const ids: string[] = [];
  const walk = (level: readonly RunTreeItem[]) => {
    for (const item of level) {
      if (item.children.length > 0) {
        ids.push(item.node.id);
        walk(item.children);
      }
    }
  };
  walk(items);
  return ids;
}

/** "1 child run", "16 child runs". */
export function childRunsLabel(count: number): string {
  return `${count} child run${count === 1 ? '' : 's'}`;
}

/** The colour family a segment of the status bar takes. */
export type DescendantTone = 'success' | 'failed' | 'running' | 'waiting' | 'other';

/** A run status's place in the summary: its phrase and the bar colour it takes. */
const STATUS_PARTS: ReadonlyArray<{ status: string; phrase: string; tone: DescendantTone }> = [
  { status: 'FAILED', phrase: 'failed', tone: 'failed' },
  { status: 'CANCELLED', phrase: 'cancelled', tone: 'other' },
  { status: 'RUNNING', phrase: 'running', tone: 'running' },
  { status: 'WAITING_APPROVAL', phrase: 'waiting for approval', tone: 'waiting' },
  { status: 'WAITING_WINDOW', phrase: 'waiting for maintenance window', tone: 'waiting' },
  { status: 'PAUSED', phrase: 'paused', tone: 'waiting' },
  { status: 'PENDING', phrase: 'pending', tone: 'other' },
];

/** Bar segments, left to right: what went well first, then what needs a look. */
const TONE_ORDER: readonly DescendantTone[] = ['success', 'failed', 'running', 'waiting', 'other'];

export interface DescendantNote {
  tone: 'failed' | 'waiting';
  text: string;
  /** Set on the note about the run's own maintenance window (its details show on hover). */
  window?: boolean;
}

/** What a top-level row's "Runs inside" cell says. */
export interface DescendantSummaryView {
  total: number;
  /** "16 child runs · all succeeded", "9 child runs · 1 failed", "No child runs". */
  text: string;
  /** Status bar segments in a fixed order; empty when there are no child runs. */
  segments: Array<{ tone: DescendantTone; count: number }>;
  /** Where it failed, and what waits for an approval, when either applies. */
  notes: DescendantNote[];
}

/**
 * Describe the runs below a top-level run for its row.
 *
 * `runStatus` is the top-level run's own status: a run that is itself
 * waiting for an approval says so even with nothing below it.
 */
export function describeDescendants(
  summary: RunDescendantSummary | null | undefined,
  runStatus: string,
  hasWindowWait = false,
): DescendantSummaryView {
  const total = summary?.total ?? 0;
  const counts = summary?.status_counts ?? {};
  const notes: DescendantNote[] = [];

  const failure = summary?.first_failure;
  if (failure) {
    notes.push({
      tone: 'failed',
      text: failure.failed_step_name
        ? `Failed in ${failure.flow_name} › ${failure.failed_step_name}`
        : `Failed in ${failure.flow_name}`,
    });
  }
  if (runStatus === 'WAITING_WINDOW') {
    notes.push({ tone: 'waiting', text: 'Waiting for maintenance window', window: true });
  } else if (runStatus === 'WAITING_APPROVAL') {
    notes.push({ tone: 'waiting', text: 'Waiting for approval' });
  } else if (summary?.first_waiting_approval) {
    notes.push({
      tone: 'waiting',
      text: `Waiting for approval in ${summary.first_waiting_approval.flow_name}`,
    });
  } else if (hasWindowWait) {
    // Other branches of the run still work; one waits for its window.
    notes.push({
      tone: 'waiting',
      text: 'A branch waits for its maintenance window',
      window: true,
    });
  }

  if (total === 0) {
    return { total, text: 'No child runs', segments: [], notes };
  }

  const known = new Set(STATUS_PARTS.map((part) => part.status));
  const succeeded = counts.SUCCESS ?? 0;
  const parts = STATUS_PARTS.filter((part) => (counts[part.status] ?? 0) > 0).map(
    (part) => `${counts[part.status]} ${part.phrase}`,
  );
  // A status this UI does not know yet still counts, rather than vanishing.
  const unknown = Object.entries(counts)
    .filter(([status]) => status !== 'SUCCESS' && !known.has(status))
    .reduce((sum, [, count]) => sum + count, 0);
  if (unknown > 0) parts.push(`${unknown} other`);

  const byTone = new Map<DescendantTone, number>();
  byTone.set('success', succeeded);
  for (const part of STATUS_PARTS) {
    byTone.set(part.tone, (byTone.get(part.tone) ?? 0) + (counts[part.status] ?? 0));
  }
  byTone.set('other', (byTone.get('other') ?? 0) + unknown);
  const segments = TONE_ORDER.map((tone) => ({ tone, count: byTone.get(tone) ?? 0 })).filter(
    (segment) => segment.count > 0,
  );

  const outcome =
    succeeded === total ? 'all succeeded' : parts.length > 0 ? parts.join(', ') : 'none finished';
  return { total, text: `${childRunsLabel(total)} · ${outcome}`, segments, notes };
}

function parseInstant(value: string): number {
  // The API sends offsets; a bare timestamp is UTC, as calculateDuration reads it.
  return Date.parse(/(Z|[+-]\d{2}:\d{2})$/.test(value) ? value : `${value}Z`);
}

/**
 * When a child run started, relative to the top-level run's start: "+0:42",
 * "+12:05", "+1:02:09". Falls back to creation times for runs that have not
 * started; "—" when either time is missing.
 */
export function formatStartOffset(
  rootStart: string | null | undefined,
  childStart: string | null | undefined,
): string {
  if (!rootStart || !childStart) return '—';
  const seconds = Math.max(
    0,
    Math.round((parseInstant(childStart) - parseInstant(rootStart)) / 1000),
  );
  if (!Number.isFinite(seconds)) return '—';
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const secs = String(seconds % 60).padStart(2, '0');
  return hours > 0
    ? `+${hours}:${String(minutes).padStart(2, '0')}:${secs}`
    : `+${minutes}:${secs}`;
}
