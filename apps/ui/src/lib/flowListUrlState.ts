// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * URL encoding for the flow list's view state.
 *
 * Same contract as the run list (`runListUrlState`): the query string is the
 * source of truth, so a searched or grouped view can be linked and bookmarked.
 *
 * Defaults are never written. A bare `/flows` must stay bare: e2e navigation
 * waits on that exact URL, and a page that rewrites its own URL on mount also
 * makes the browser Back button useless.
 */

import {
  isFlowGroupMode,
  isFlowSortMode,
  type FlowGroupMode,
  type FlowSortMode,
} from './flowListView';

/** Which set of flows the list is showing: live ones, or soft-deleted ones. */
export type FlowsTab = 'active' | 'deleted';

/**
 * Library for browsing and launching flows, table for administering them.
 *
 * Library is the default: the list's everyday job is "find the flow I want
 * and start it", and the table is the denser view for bulk work.
 */
export type FlowsView = 'library' | 'table';

/** Everything about the list's current view that a link should carry. */
export interface FlowsUrlState {
  tab: FlowsTab;
  /** Free-text search across name, description, tags and git location. */
  search: string;
  group: FlowGroupMode;
  view: FlowsView;
  /** Card order within each library shelf; the table sorts by its columns. */
  sort: FlowSortMode;
}

/** Read the view state out of the query string, falling back to defaults. */
export function parseFlowsUrlState(params: URLSearchParams): FlowsUrlState {
  const group = params.get('group');
  return {
    tab: params.get('tab') === 'deleted' ? 'deleted' : 'active',
    search: params.get('q') ?? '',
    group: isFlowGroupMode(group) ? group : 'none',
    view: params.get('view') === 'table' ? 'table' : 'library',
    sort: isFlowSortMode(params.get('sort')) ? (params.get('sort') as FlowSortMode) : 'name',
  };
}

/**
 * Serialize view state back into the query string, dropping anything at its
 * default and preserving unrelated params.
 */
export function writeFlowsUrlState(
  current: URLSearchParams,
  state: FlowsUrlState,
): URLSearchParams {
  const next = new URLSearchParams(current);

  const setOrDelete = (key: string, value: string | null) => {
    if (value === null) next.delete(key);
    else next.set(key, value);
  };

  setOrDelete('tab', state.tab === 'active' ? null : state.tab);
  // An empty search box leaves no trace: `?q=` would survive a reload and
  // make a cleared search look active.
  setOrDelete('q', state.search.trim() === '' ? null : state.search);
  setOrDelete('group', state.group === 'none' ? null : state.group);
  setOrDelete('view', state.view === 'library' ? null : state.view);
  setOrDelete('sort', state.sort === 'name' ? null : state.sort);

  return next;
}
