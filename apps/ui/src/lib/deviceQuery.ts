// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The rules a device query must meet, for the form editor.
 *
 * They mirror `parse_target_query` (apps/api/services/flow_interface/target_queries.py)
 * and the device field's settings checks; the cases in
 * `e2e/fixtures/form-rule-cases.json` hold both sides to the same verdicts.
 * The server stays authoritative: it checks again when the flow is saved and
 * when a run starts.
 */

export const TAG_PREFIX = 'tag.';
/** Mirrors `NULL_FILTER_VALUE` in apps/api/services/flow_interface/base.py. */
const NULL_VALUE = '__null__';
const MAX_FILTERS = 20;
const MAX_FILTER_VALUES = 100;

export const SCALAR_FILTERS = [
  'site_id',
  'provider_id',
  'platform',
  'maintenance_state',
  'sync_status',
] as const;
export const MAINTENANCE_STATES = ['active', 'maintenance', 'disabled'];
export const SYNC_STATUSES = ['active', 'stale'];

export interface DeviceQueryIssue {
  /** The filter key as stored, or null when the whole query is at fault. */
  filter: string | null;
  message: string;
}

/** Whether a device field's value is meant as a query, well-formed or not
 * (`is_query_value` on the server). */
export function hasQueryKey(value: unknown): value is { query: unknown } {
  return value != null && typeof value === 'object' && !Array.isArray(value) && 'query' in value;
}

/** The stored filters, in order; none when `query` is not a mapping. */
export function queryFilters(value: unknown): [string, unknown][] {
  if (!hasQueryKey(value)) return [];
  const { query } = value;
  return query != null && typeof query === 'object' && !Array.isArray(query)
    ? Object.entries(query)
    : [];
}

/** Every reason the server would refuse this query; empty when it is valid. */
export function deviceQueryIssues(value: { query: unknown }): DeviceQueryIssue[] {
  const issues: DeviceQueryIssue[] = [];
  const extra = Object.keys(value).filter((key) => key !== 'query');
  if (extra.length > 0) {
    issues.push({
      filter: null,
      message: `Only "query" is allowed here, not ${extra.join(', ')}. Changing a filter removes it.`,
    });
  }
  const filters = queryFilters(value);
  if (filters.length === 0) {
    issues.push({ filter: null, message: 'Add at least one filter.' });
  }
  if (filters.length > MAX_FILTERS) {
    issues.push({ filter: null, message: `A query has at most ${MAX_FILTERS} filters.` });
  }
  for (const [key, filterValue] of filters) {
    const message = filterIssue(key.trim(), filterValue);
    if (message) issues.push({ filter: key, message });
  }
  return issues;
}

function filterIssue(name: string, value: unknown): string | null {
  if (name === '') return 'Choose what to filter by.';
  if (name === 'tag' || name === TAG_PREFIX) return 'Enter the name of the tag.';
  if (!(SCALAR_FILTERS as readonly string[]).includes(name) && !name.startsWith(TAG_PREFIX)) {
    return `"${name}" is not a device filter. Remove it.`;
  }
  const inList = Array.isArray(value);
  const items: unknown[] = inList ? value : [value];
  if (items.length === 0) return 'Add at least one value.';
  if (items.length > MAX_FILTER_VALUES) {
    return `A filter has at most ${MAX_FILTER_VALUES} values.`;
  }
  for (const item of items) {
    if (typeof item !== 'string' || item.trim() === '') return 'Values must be non-empty text.';
    const message = valueIssue(name, item.trim(), inList);
    if (message) return message;
  }
  return null;
}

function valueIssue(name: string, text: string, inList: boolean): string | null {
  if (text === NULL_VALUE) {
    if (name !== 'site_id') return `"${NULL_VALUE}" works only for the site filter.`;
    return inList ? '"No site" must be the only value, not part of a list.' : null;
  }
  if (name === 'site_id' && !isUuid(text)) return `"${text}" is not a site id.`;
  if (name === 'maintenance_state' && !MAINTENANCE_STATES.includes(text)) {
    return `"${text}" is not one of: ${MAINTENANCE_STATES.join(', ')}.`;
  }
  if (name === 'sync_status' && !SYNC_STATUSES.includes(text)) {
    return `"${text}" is not one of: ${SYNC_STATUSES.join(', ')}.`;
  }
  return null;
}

/** The spellings Python's `UUID()` takes: hyphens, braces and a urn prefix are optional. */
function isUuid(text: string): boolean {
  const hex = text
    .replace('urn:', '')
    .replace('uuid:', '')
    .replace(/^[{}]+|[{}]+$/g, '')
    .replace(/-/g, '');
  return /^[0-9a-f]{32}$/i.test(hex);
}

/** What is wrong with a device field's `allow_query` and `query_max_devices`. */
export function deviceQuerySettingsIssues(
  config: Record<string, unknown>,
  defaultValue: unknown,
): { allowQuery: string | null; maxDevices: string | null } {
  const allow = config.allow_query;
  const max = config.query_max_devices;
  return {
    allowQuery:
      allow !== undefined && typeof allow !== 'boolean'
        ? 'The stored "allow_query" must be true or false. Use the switch to set it.'
        : hasQueryKey(defaultValue) && allow !== true
          ? 'The default is a query, so queries must be allowed.'
          : null,
    maxDevices:
      max != null && !(typeof max === 'number' && Number.isInteger(max) && max >= 1)
        ? 'Enter a whole number of at least 1, or leave it empty.'
        : null,
  };
}
