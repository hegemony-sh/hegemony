// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * URL encoding for the run list's view state.
 *
 * The query string is the single source of truth for the Runs screen, so a
 * filtered view can be linked to (the Home dashboard does) and bookmarked.
 *
 * Defaults are never written. A bare `/runs` must stay bare: e2e navigation
 * waits on that exact URL, and a page that rewrites its own URL on mount also
 * makes the browser Back button useless.
 */

import type { SortState, TableFilterState } from '@/components/DataTable';

export type RunsTab = 'active' | 'deleted';

/**
 * How the active list shows runs that other runs started (a parent flow's
 * `flow.run` step): under the top-level run that started them, or each on a
 * row of its own as before.
 */
export type ChildRunsMode = 'grouped' | 'flat';

/** Grouped unless the URL or this browser's last choice says otherwise. */
export const DEFAULT_CHILD_RUNS_MODE: ChildRunsMode = 'grouped';

const CHILD_RUNS_STORAGE_KEY = 'hegemony.runs.childRuns';

function isChildRunsMode(value: string | null): value is ChildRunsMode {
  return value === 'grouped' || value === 'flat';
}

/**
 * The child-runs mode this browser last chose. A blocked or unreadable
 * storage (a private window, a locked-down browser) reads as the default.
 */
export function readStoredChildRunsMode(): ChildRunsMode {
  try {
    const stored = window.localStorage.getItem(CHILD_RUNS_STORAGE_KEY);
    return isChildRunsMode(stored) ? stored : DEFAULT_CHILD_RUNS_MODE;
  } catch {
    return DEFAULT_CHILD_RUNS_MODE;
  }
}

/** Remember the child-runs mode for this browser; the URL carries it regardless. */
export function storeChildRunsMode(mode: ChildRunsMode): void {
  try {
    window.localStorage.setItem(CHILD_RUNS_STORAGE_KEY, mode);
  } catch {
    // Storage refused: the choice still holds for this visit through the URL.
  }
}

/** Trailing windows a run list can be limited to, as used by dashboard links. */
export const SINCE_OPTIONS = {
  '24h': { label: 'last 24 hours', hours: 24 },
  '7d': { label: 'last 7 days', hours: 24 * 7 },
  '14d': { label: 'last 14 days', hours: 24 * 14 },
  '30d': { label: 'last 30 days', hours: 24 * 30 },
} as const;

export type SinceToken = keyof typeof SINCE_OPTIONS;

export interface RunsUrlState {
  tab: RunsTab;
  page: number;
  perPage: number;
  sort: SortState;
  filters: TableFilterState;
  /** Trailing window on run completion, or null for "all time". */
  since: SinceToken | null;
  /** Child runs grouped under their top-level run, or flat. The deleted tab is always flat. */
  children: ChildRunsMode;
}

/** Page sizes the table's own selector offers; anything else is ignored. */
const PAGE_SIZES = [10, 50, 100];
const DEFAULT_PAGE_SIZE = 10;

/**
 * Sort defaults differ per tab: unfinished runs sort ahead of every finished
 * one on the active tab, so a run still waiting on an approval stays visible
 * above a wall of fresh successes. Deleted runs have no such concern.
 */
export const DEFAULT_SORT: Record<RunsTab, SortState> = {
  active: { columnId: 'finished_at', direction: 'desc' },
  deleted: { columnId: 'created_at', direction: 'desc' },
};

/** Filter keys that carry multiple values, keyed by their column id. */
const MULTI_FILTERS: Record<string, string> = {
  status: 'status',
  flow: 'flow_name',
  trigger: 'triggered_by',
  // The actor a run was created by. There is no column for it, so like the
  // trailing window it applies as a request bound and shows as a chip.
  by: 'created_by',
};

const SORTABLE_COLUMNS = new Set([
  'created_at',
  'name',
  'status',
  'flow_name',
  'started_at',
  'finished_at',
  'duration',
]);

function isSinceToken(value: string | null): value is SinceToken {
  // hasOwnProperty, not `in`: `in` walks the prototype chain, so a crafted
  // ?since=toString would pass, then read an undefined `hours` and throw
  // RangeError out of toISOString — taking the whole Runs page down.
  return value !== null && Object.prototype.hasOwnProperty.call(SINCE_OPTIONS, value);
}

/**
 * Read the view state out of the query string, falling back to defaults.
 *
 * `preferredChildren` is the child-runs mode to use when the URL names none:
 * this browser's last choice, so a bare `/runs` opens the way the user left
 * it without the page rewriting its own URL.
 */
export function parseRunsUrlState(
  params: URLSearchParams,
  preferredChildren: ChildRunsMode = DEFAULT_CHILD_RUNS_MODE,
): RunsUrlState {
  const tab: RunsTab = params.get('tab') === 'deleted' ? 'deleted' : 'active';

  const filters: TableFilterState = {};
  for (const [param, columnId] of Object.entries(MULTI_FILTERS)) {
    // Sorted so the same selection always produces the same request params
    // and React Query cache key, whatever order the URL listed them in.
    const values = params.getAll(param).filter((value) => value.trim() !== '');
    if (values.length > 0) filters[columnId] = [...values].sort();
  }
  const name = params.get('name');
  if (name && name.trim() !== '') filters.name = name;

  const rawSort = params.get('sort');
  let sort = DEFAULT_SORT[tab];
  if (rawSort) {
    const [columnId, direction] = rawSort.split(':');
    if (SORTABLE_COLUMNS.has(columnId)) {
      sort = { columnId, direction: direction === 'asc' ? 'asc' : 'desc' };
    }
  }

  const page = Number(params.get('page'));
  const perPage = Number(params.get('per_page'));
  const since = params.get('since');

  const rawChildren = params.get('children');
  const triggers = filters.triggered_by;
  // Only child runs are triggered by a subflow, and the grouped list shows
  // none of them on rows of their own, so a link asking for subflow runs
  // (all such links predate grouping) opens flat rather than empty.
  const asksForSubflowRuns = Array.isArray(triggers) && triggers.includes('subflow');
  const children: ChildRunsMode = isChildRunsMode(rawChildren)
    ? rawChildren
    : asksForSubflowRuns
      ? 'flat'
      : preferredChildren;

  return {
    tab,
    page: Number.isInteger(page) && page > 0 ? page : 1,
    perPage: PAGE_SIZES.includes(perPage) ? perPage : DEFAULT_PAGE_SIZE,
    sort,
    filters,
    since: isSinceToken(since) ? since : null,
    children,
  };
}

/**
 * Serialize view state back into the query string, dropping anything at its
 * default and preserving unrelated params.
 */
export function writeRunsUrlState(current: URLSearchParams, state: RunsUrlState): URLSearchParams {
  const next = new URLSearchParams(current);

  const setOrDelete = (key: string, value: string | null) => {
    if (value === null) next.delete(key);
    else next.set(key, value);
  };

  setOrDelete('tab', state.tab === 'active' ? null : state.tab);
  setOrDelete('page', state.page > 1 ? String(state.page) : null);
  setOrDelete('per_page', state.perPage === DEFAULT_PAGE_SIZE ? null : String(state.perPage));
  setOrDelete('since', state.since);
  // Flat is written even when it is this browser's preference, so a flat link
  // opens flat for anyone. Grouped is the default and left out, so a link
  // without `children` opens the way the reader's browser last left the list.
  setOrDelete('children', state.children === DEFAULT_CHILD_RUNS_MODE ? null : state.children);

  const defaultSort = DEFAULT_SORT[state.tab];
  const isDefaultSort =
    state.sort.columnId === defaultSort.columnId && state.sort.direction === defaultSort.direction;
  setOrDelete(
    'sort',
    isDefaultSort || !state.sort.columnId ? null : `${state.sort.columnId}:${state.sort.direction}`,
  );

  for (const [param, columnId] of Object.entries(MULTI_FILTERS)) {
    next.delete(param);
    const value = state.filters[columnId];
    if (Array.isArray(value)) {
      for (const entry of [...value].sort()) next.append(param, entry);
    } else if (typeof value === 'string' && value.trim() !== '') {
      next.append(param, value);
    }
  }

  const name = state.filters.name;
  // An empty string is what the table leaves behind after clearing a text
  // filter; treat it as absent rather than littering the URL with `name=`.
  setOrDelete('name', typeof name === 'string' && name.trim() !== '' ? name : null);

  return next;
}

/**
 * Absolute cutoff for a trailing-window token, for the API's finished_after.
 *
 * Floored to the minute on purpose: this value feeds a React Query key, and a
 * cutoff recomputed to the millisecond on every render would invalidate that
 * key on every render and refetch forever.
 */
export function sinceCutoffIso(
  since: SinceToken | null,
  now: Date = new Date(),
): string | undefined {
  if (since === null) return undefined;
  const cutoffMs = now.getTime() - SINCE_OPTIONS[since].hours * 3600 * 1000;
  return new Date(Math.floor(cutoffMs / 60_000) * 60_000).toISOString();
}
