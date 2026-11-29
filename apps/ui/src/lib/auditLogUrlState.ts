// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * URL encoding for the audit log's view state.
 *
 * The query string is the single source of truth for the Audit Log screen,
 * so a filtered view or a single entry can be linked to and bookmarked (a
 * resource page links to its own history; an investigation is shared as a
 * URL). Defaults are never written: a bare `/settings/audit-log` stays bare.
 */

import type { SortState, TableFilterState } from '@/components/DataTable';
import { SINCE_OPTIONS, sinceCutoffIso, type SinceToken } from './runListUrlState';

export { SINCE_OPTIONS, sinceCutoffIso, type SinceToken };

export type AuditSortColumn = 'ts' | 'action' | 'resource_type' | 'actor' | 'outcome';

export interface AuditLogUrlState {
  page: number;
  perPage: number;
  sort: SortState;
  filters: TableFilterState;
  /** Trailing window, or null when `from`/`to` (or nothing) bound the range. */
  since: SinceToken | null;
  /** Absolute lower bound, UTC ISO, or null. */
  from: string | null;
  /** Absolute upper bound, UTC ISO, or null. */
  to: string | null;
  /** Entry opened in the detail dialog, or null. */
  entry: string | null;
}

const PAGE_SIZES = [10, 50, 100];
const DEFAULT_PAGE_SIZE = 10;
export const DEFAULT_SORT: SortState = { columnId: 'ts', direction: 'desc' };

/** Filter keys carrying multiple values, keyed by their column id. */
const MULTI_FILTERS: Record<string, string> = {
  org: 'org',
  action: 'action',
  resource_type: 'resource_type',
  outcome: 'outcome',
  event_type: 'event_type',
};

/** Text filters, keyed by their column id. */
const TEXT_FILTERS: Record<string, string> = {
  actor: 'actor',
  resource: 'resource',
};

const SORTABLE_COLUMNS = new Set<string>(['ts', 'action', 'resource_type', 'actor', 'outcome']);

function isSinceToken(value: string | null): value is SinceToken {
  return value !== null && Object.prototype.hasOwnProperty.call(SINCE_OPTIONS, value);
}

/**
 * The canonical UTC ISO form of a parsable timestamp, or null.
 *
 * `Date.parse` accepts plenty that is not ISO ('5', 'March 5, 2020'), and these
 * values go straight out as the API's `start_date` / `end_date`. Normalizing
 * here means every date leaving this module has one shape, so a hand-edited or
 * truncated shared link cannot reach the API in a form it rejects.
 */
function toIsoDate(value: string | null): string | null {
  if (value === null || value.trim() === '') return null;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : new Date(parsed).toISOString();
}

export function parseAuditLogUrlState(params: URLSearchParams): AuditLogUrlState {
  const filters: TableFilterState = {};
  for (const [param, columnId] of Object.entries(MULTI_FILTERS)) {
    const values = params.getAll(param).filter((value) => value.trim() !== '');
    if (values.length > 0) filters[columnId] = [...values].sort();
  }
  for (const [param, columnId] of Object.entries(TEXT_FILTERS)) {
    const value = params.get(param);
    if (value && value.trim() !== '') filters[columnId] = value;
  }

  const rawSort = params.get('sort');
  let sort = DEFAULT_SORT;
  if (rawSort) {
    const [columnId, direction] = rawSort.split(':');
    if (SORTABLE_COLUMNS.has(columnId)) {
      sort = { columnId, direction: direction === 'asc' ? 'asc' : 'desc' };
    }
  }

  const page = Number(params.get('page'));
  const perPage = Number(params.get('per_page'));
  const since = params.get('since');
  const from = params.get('from');
  const to = params.get('to');
  const entry = params.get('entry');

  return {
    page: Number.isInteger(page) && page > 0 ? page : 1,
    perPage: PAGE_SIZES.includes(perPage) ? perPage : DEFAULT_PAGE_SIZE,
    sort,
    filters,
    since: isSinceToken(since) ? since : null,
    from: toIsoDate(from),
    to: toIsoDate(to),
    entry: entry && entry.trim() !== '' ? entry : null,
  };
}

export function writeAuditLogUrlState(
  current: URLSearchParams,
  state: AuditLogUrlState,
): URLSearchParams {
  const next = new URLSearchParams(current);
  const setOrDelete = (key: string, value: string | null) => {
    if (value === null) next.delete(key);
    else next.set(key, value);
  };

  setOrDelete('page', state.page > 1 ? String(state.page) : null);
  setOrDelete('per_page', state.perPage === DEFAULT_PAGE_SIZE ? null : String(state.perPage));
  setOrDelete('since', state.since);
  setOrDelete('from', state.from);
  setOrDelete('to', state.to);
  setOrDelete('entry', state.entry);

  const isDefaultSort =
    state.sort.columnId === DEFAULT_SORT.columnId &&
    state.sort.direction === DEFAULT_SORT.direction;
  setOrDelete(
    'sort',
    isDefaultSort || !state.sort.columnId ? null : `${state.sort.columnId}:${state.sort.direction}`,
  );

  for (const [param, columnId] of Object.entries(MULTI_FILTERS)) {
    next.delete(param);
    const value = state.filters[columnId];
    if (Array.isArray(value)) {
      for (const item of [...value].sort()) next.append(param, item);
    }
  }
  for (const [param, columnId] of Object.entries(TEXT_FILTERS)) {
    const value = state.filters[columnId];
    setOrDelete(param, typeof value === 'string' && value.trim() !== '' ? value : null);
  }

  return next;
}

/**
 * The `start_date` / `end_date` the API should receive for a view: an
 * absolute range wins over a trailing window; a window alone sets the start.
 */
export function dateRangeForView(
  state: Pick<AuditLogUrlState, 'since' | 'from' | 'to'>,
  now: Date = new Date(),
): { start_date?: string; end_date?: string } {
  if (state.from || state.to) {
    return {
      start_date: state.from ?? undefined,
      end_date: state.to ?? undefined,
    };
  }
  const start = sinceCutoffIso(state.since, now);
  return start ? { start_date: start } : {};
}

/** `datetime-local` input value (local time, minute precision) for a UTC ISO string. */
export function isoToLocalInput(iso: string | null): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/** UTC ISO string for a `datetime-local` input value, or null when empty or invalid. */
export function localInputToIso(value: string): string | null {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
}
