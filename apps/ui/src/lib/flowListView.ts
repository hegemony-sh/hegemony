// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Search and grouping for the flows list.
 *
 * A flow carries no grouping field of its own, so every mode here derives its
 * groups from what the list response already returns: git linkage, the flow
 * name, or the draft/commit state. Adding a real grouping field (tags) later
 * means adding a mode here, not reworking the page.
 */
import type { Flow } from '../api/contract';
import type { TableRowGroup } from '../components/DataTable';

/**
 * `tag:<key>` groups by the value of one tag key; the rest are derived modes.
 */
export type FlowGroupMode = 'none' | 'source' | 'prefix' | 'state' | `tag:${string}`;

/** Prefix marking a group mode as "by the value of this tag key". */
export const TAG_GROUP_PREFIX = 'tag:';

/** The fixed group modes, in the order the selector offers them. */
export const FLOW_GROUP_MODES: { value: FlowGroupMode; label: string }[] = [
  { value: 'none', label: 'No grouping' },
  { value: 'source', label: 'Source' },
  { value: 'prefix', label: 'Name prefix' },
  { value: 'state', label: 'State' },
];

/** Whether a raw string (a query-string value, say) names a group mode. */
export function isFlowGroupMode(value: string | null | undefined): value is FlowGroupMode {
  if (typeof value === 'string' && value.startsWith(TAG_GROUP_PREFIX)) {
    return value.length > TAG_GROUP_PREFIX.length;
  }
  return FLOW_GROUP_MODES.some((mode) => mode.value === value);
}

/** The tag key a mode groups by, or null for the fixed modes. */
export function groupModeTagKey(mode: FlowGroupMode): string | null {
  return mode.startsWith(TAG_GROUP_PREFIX) ? mode.slice(TAG_GROUP_PREFIX.length) : null;
}

/** Tag keys present across the given flows, sorted, for the group-by selector. */
export function flowTagKeys(flows: Flow[]): string[] {
  const keys = new Set<string>();
  for (const flow of flows) {
    for (const key of Object.keys(flow.tags ?? {})) keys.add(key);
  }
  return [...keys].sort((a, b) => a.localeCompare(b));
}

/**
 * True when the flow has a built run form (the Form Interface Builder graph).
 *
 * These are the flows an operator opens and fills in rather than reads, which
 * is worth calling out in a catalogue of otherwise similar-looking entries.
 */
export function hasRunForm(flow: Flow): boolean {
  const nodes = flow.definition_json?.form?.nodes;
  return Array.isArray(nodes) && nodes.length > 0;
}

/** A flow's tags as `key=value` text, for search and filter values. */
export function flowTagText(flow: Flow): string {
  return Object.entries(flow.tags ?? {})
    .map(([key, value]) => `${key}=${String(value)}`)
    .join(' ');
}

/** Version suffix shown after a flow name, e.g. "v3" or "draft". */
export function flowVersionLabel(flow: Flow): string {
  return flow.committed_version == null ? 'draft' : `v${flow.committed_version}`;
}

/** Directory part of a git path: "flows/backup/config.yaml" -> "flows/backup". */
function gitFolder(path: string | null | undefined): string {
  if (!path) return '';
  const lastSlash = path.lastIndexOf('/');
  return lastSlash <= 0 ? '' : path.slice(0, lastSlash);
}

/**
 * Where the flow lives: a git repository folder, this org, or the shared org.
 *
 * Ranks keep the git folders first (they are the ones with real structure),
 * then local flows, then the read-only shared ones.
 */
function sourceGroup(flow: Flow): TableRowGroup {
  if (flow.shared) {
    return { key: 'shared', label: 'Shared templates', hint: 'read-only', rank: 3 };
  }
  const repo = flow.git?.git_repo_name;
  if (!repo) {
    return { key: 'local', label: 'Local', hint: 'not in git', rank: 2 };
  }
  const folder = gitFolder(flow.git?.git_path);
  return {
    key: `git:${repo}:${folder}`,
    label: repo,
    hint: folder || undefined,
    rank: 1,
  };
}

/**
 * Leading path-like segment of the name: "network/backup" groups under
 * "network". Names without a separator land in one trailing group, so the
 * convention can be adopted flow by flow instead of all at once.
 */
function prefixGroup(flow: Flow): TableRowGroup {
  const separator = flow.name.search(/[/:]/);
  const prefix = separator > 0 ? flow.name.slice(0, separator).trim() : '';
  if (prefix === '') {
    return { key: 'no-prefix', label: 'No prefix', rank: 1 };
  }
  return { key: prefix, label: prefix, rank: 0 };
}

/** Draft/commit state, with the flows needing attention ranked first. */
function stateGroup(flow: Flow): TableRowGroup {
  if (flow.committed_version == null) {
    return { key: 'draft', label: 'Draft', hint: 'never committed', rank: 0 };
  }
  if (flow.has_draft_changes) {
    return { key: 'dirty', label: 'Uncommitted changes', rank: 1 };
  }
  return { key: 'committed', label: 'Committed', rank: 2 };
}

/**
 * Value of one tag key. Flows missing the key collect in one trailing group,
 * so a half-tagged list still reads as "these are done, these are not".
 */
function tagGroup(flow: Flow, key: string): TableRowGroup {
  const value = flow.tags?.[key];
  if (value === undefined || value === null || String(value) === '') {
    return { key: `${TAG_GROUP_PREFIX}${key}:`, label: `No ${key} tag`, rank: 1 };
  }
  const text = String(value);
  return { key: `${TAG_GROUP_PREFIX}${key}:${text}`, label: text, hint: key, rank: 0 };
}

/** The group a flow belongs to under the given mode. */
export function flowGroup(flow: Flow, mode: Exclude<FlowGroupMode, 'none'>): TableRowGroup {
  const tagKey = groupModeTagKey(mode);
  if (tagKey !== null) return tagGroup(flow, tagKey);
  switch (mode) {
    case 'source':
      return sourceGroup(flow);
    case 'prefix':
      return prefixGroup(flow);
    case 'state':
      return stateGroup(flow);
    default:
      // Unreachable for the fixed modes; keeps an unknown `tag:`-less mode
      // from silently grouping everything under `undefined`.
      return { key: 'all', label: 'All flows' };
  }
}

/** Split a search box value into the terms a flow must match (all of them). */
export function flowSearchTerms(search: string): string[] {
  return search.toLowerCase().split(/\s+/).filter(Boolean);
}

/**
 * Match a flow against search terms, across everything the list shows plus the
 * git location — searching for a repository or folder name is how someone
 * finds "that flow in the backup folder" without knowing its name.
 */
export function flowMatchesSearch(flow: Flow, terms: string[]): boolean {
  if (terms.length === 0) return true;
  const haystack = [
    flow.name,
    flow.description ?? '',
    flow.git?.git_repo_name ?? '',
    flow.git?.git_path ?? '',
    flowTagText(flow),
    flowVersionLabel(flow),
    flow.has_draft_changes ? 'uncommitted' : '',
    flow.shared ? 'shared' : '',
  ]
    .join(' ')
    .toLowerCase();
  return terms.every((term) => haystack.includes(term));
}

/** How the library orders cards inside each shelf. */
export type FlowSortMode = 'name' | 'created' | 'updated';

/** The sort options the library offers, in the order the control lists them. */
export const FLOW_SORT_MODES: { value: FlowSortMode; label: string }[] = [
  { value: 'name', label: 'Name' },
  { value: 'created', label: 'Newest' },
  { value: 'updated', label: 'Recently updated' },
];

/** Narrow an untrusted query-string value to a sort mode. */
export function isFlowSortMode(value: string | null): value is FlowSortMode {
  return value === 'name' || value === 'created' || value === 'updated';
}

/** Milliseconds for a timestamp field, or 0 when the flow has none. */
function timeOf(value: string | null | undefined): number {
  if (!value) return 0;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? 0 : parsed;
}

/**
 * Order flows for the library, newest first for the two date modes.
 *
 * Ties fall back to the name so the order is total: two flows created in the
 * same second must not swap places between renders. `updated` reads
 * `updated_at` and falls back to `created_at`, because a flow nobody has
 * edited since it was made was last "updated" when it was created.
 */
export function sortFlows<T extends Flow>(flows: T[], mode: FlowSortMode): T[] {
  const byName = (a: T, b: T) => a.name.localeCompare(b.name);
  return [...flows].sort((a, b) => {
    if (mode === 'name') return byName(a, b);
    const left = mode === 'created' ? timeOf(a.created_at) : timeOf(a.updated_at ?? a.created_at);
    const right = mode === 'created' ? timeOf(b.created_at) : timeOf(b.updated_at ?? b.created_at);
    return right === left ? byName(a, b) : right - left;
  });
}
