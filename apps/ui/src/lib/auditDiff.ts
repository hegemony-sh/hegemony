// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Reading the recorded state out of an audit entry's `details_json`.
 *
 * The API stores redacted `before` / `after` snapshots and, for updates, a
 * `changes` map of exactly the fields that differ. Entries written before
 * `changes` existed only have the snapshots, so the diff is recomputed from
 * them here with the same rule (key union, differing values only).
 */

export type Snapshot = Record<string, unknown>;

export interface FieldChange {
  field: string;
  from: unknown;
  to: unknown;
}

/** A unified diff of a flow definition, in the canonical YAML the flow exports as. */
export interface DefinitionDiff {
  format: string;
  patch: string;
  /** True when the patch was cut at the API's line limit. */
  truncated: boolean;
  /** Lines the full patch would have had, present only when truncated. */
  totalLines: number | null;
}

export interface AuditDetails {
  before: Snapshot | null;
  after: Snapshot | null;
  changes: FieldChange[];
  /** Present when this entry changed a flow definition. */
  definitionDiff: DefinitionDiff | null;
  request: { method: string; path: string } | null;
  truncated: boolean;
  /** Every other key of details_json, for the DETAILS table. */
  extra: Record<string, unknown>;
}

const RESERVED_KEYS = new Set([
  'before',
  'after',
  'changes',
  'definition_diff',
  'request',
  'truncated',
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function stableStringify(value: unknown): string {
  if (isRecord(value)) {
    const sorted: Record<string, unknown> = {};
    for (const key of Object.keys(value).sort()) sorted[key] = value[key];
    return JSON.stringify(sorted, (_key, inner) =>
      isRecord(inner)
        ? Object.keys(inner)
            .sort()
            .reduce<Record<string, unknown>>((acc, k) => {
              acc[k] = inner[k];
              return acc;
            }, {})
        : inner,
    );
  }
  return JSON.stringify(value) ?? 'undefined';
}

/** Field-level diff of two snapshots: the key union, differing values only. */
export function diffRecords(before: Snapshot | null, after: Snapshot | null): FieldChange[] {
  const keys = new Set<string>([...Object.keys(before ?? {}), ...Object.keys(after ?? {})]);
  const changes: FieldChange[] = [];
  for (const field of [...keys].sort()) {
    const from = before ? before[field] : undefined;
    const to = after ? after[field] : undefined;
    if (stableStringify(from) !== stableStringify(to)) changes.push({ field, from, to });
  }
  return changes;
}

/** Read the `definition_diff` patch, or null when this entry has none. */
export function parseDefinitionDiff(value: unknown): DefinitionDiff | null {
  if (!isRecord(value) || typeof value.patch !== 'string' || value.patch === '') return null;
  return {
    format: typeof value.format === 'string' ? value.format : 'unified',
    patch: value.patch,
    truncated: value.truncated === true,
    totalLines: typeof value.total_lines === 'number' ? value.total_lines : null,
  };
}

/** Parse `details_json` into the shape the dialog and the table read. */
export function parseAuditDetails(details: Record<string, unknown> | null): AuditDetails {
  const before = isRecord(details?.before) ? details.before : null;
  const after = isRecord(details?.after) ? details.after : null;

  let changes: FieldChange[] = [];
  if (isRecord(details?.changes)) {
    changes = Object.entries(details.changes)
      .map(([field, value]) => ({
        field,
        from: isRecord(value) ? value.from : undefined,
        to: isRecord(value) ? value.to : undefined,
      }))
      .sort((a, b) => a.field.localeCompare(b.field));
  } else if (before && after) {
    changes = diffRecords(before, after);
  }

  const request =
    isRecord(details?.request) &&
    typeof details.request.method === 'string' &&
    typeof details.request.path === 'string'
      ? { method: details.request.method, path: details.request.path }
      : null;

  const extra: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(details ?? {})) {
    if (!RESERVED_KEYS.has(key)) extra[key] = value;
  }

  return {
    before,
    after,
    changes,
    definitionDiff: parseDefinitionDiff(details?.definition_diff),
    request,
    truncated: details?.truncated === true,
    extra,
  };
}

/** "3 fields: name, hostname, tags", or null when nothing is known to have changed. */
export function summarizeChanges(details: Record<string, unknown> | null): string | null {
  const { changes } = parseAuditDetails(details);
  if (changes.length === 0) return null;
  const names = changes.map((change) => change.field);
  const shown = names.slice(0, 3).join(', ');
  const rest = names.length > 3 ? ` +${names.length - 3}` : '';
  return `${names.length} ${names.length === 1 ? 'field' : 'fields'}: ${shown}${rest}`;
}

/** A value too large to show inline in the diff table. */
export function isLargeValue(value: unknown): boolean {
  if (value === null || value === undefined) return false;
  if (typeof value === 'string') return value.length > 120;
  if (typeof value === 'object') return JSON.stringify(value).length > 120;
  return false;
}

/** A `{sha256, bytes}` digest the API stores in place of a value too large to snapshot. */
export function isDigest(value: unknown): value is { sha256: string; bytes: number } {
  return (
    isRecord(value) &&
    typeof value.sha256 === 'string' &&
    typeof value.bytes === 'number' &&
    Object.keys(value).length === 2
  );
}

/** How a single value reads in the diff table. */
export function formatValue(value: unknown): string {
  if (value === undefined) return '—';
  if (value === null) return 'null';
  if (isDigest(value)) return `digest ${value.sha256.slice(0, 12)}… (${value.bytes} bytes)`;
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return JSON.stringify(value, null, 2);
}
