// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Authoring-time helpers for dynamic option sources: the filter keys each
 * built-in source understands, and a best-effort client-side preview of a CSV
 * attachment (columns + per-column values) so pickers and filter editors can
 * offer real data instead of free text.
 */

import { useEffect, useState } from 'react';
import { getFlowAttachment } from '../../api/client';

/** Sentinel a fixed filter carries for "explicitly unset" (e.g. `parent_id:
 * null` = root sites only). Mirrors `NULL_FILTER_VALUE` in
 * `apps/api/services/flow_interface/base.py`. */
export const NULL_FILTER_VALUE = '__null__';

/** Filter keys understood by each built-in dynamic source (CSV sources accept
 * any column name — resolved from the file's header instead). `tag.` is a
 * prefix, completed by the author. */
export const KNOWN_FILTER_KEYS: Record<string, string[]> = {
  'inventory.devices': ['site_id', 'provider_id', 'platform', 'tag.'],
  'inventory.sites': ['parent_id', 'provider_id', 'tag.'],
  'inventory.providers': ['provider_type', 'enabled_only'],
  'inventory.objects': ['provider_id', 'sync_status', 'attr.'],
};

/** Effective CSV delimiter for an authored `attachment.csv` config.
 *
 *  Anything that isn't a single character falls back to a comma — the same
 *  rule the backend's ``coerce_delimiter`` applies, so the builder preview and
 *  the served options can't disagree about how a file is split.
 */
export function csvDelimiter(config: Record<string, unknown> | undefined): string {
  const raw = config?.delimiter;
  return typeof raw === 'string' && raw.length === 1 ? raw : ',';
}

/** Whether an authored `attachment.csv` config treats row 1 as a header.
 *  Header-on is the default; only an explicit `false` turns it off. */
export function csvHasHeader(config: Record<string, unknown> | undefined): boolean {
  return config?.has_header !== false;
}

export interface CsvPreview {
  /** Header column names ([] when unknown / no header). */
  columns: string[];
  /** Distinct values per column, in file order, capped for display. */
  valuesByColumn: Record<string, string[]>;
  /** First few rows keyed by column name, for option previews. */
  rows: Record<string, string>[];
}

const EMPTY_PREVIEW: CsvPreview = { columns: [], valuesByColumn: {}, rows: [] };
const MAX_PREVIEW_ROWS = 500;
const MAX_DISTINCT_VALUES = 50;

/** Naive delimited parse (no quoted-delimiter handling) — a display-only
 * convenience mirroring the header preview the column pickers already used;
 * the server does the authoritative CSV parsing. */
export function parseCsvPreview(
  content: string,
  delimiter: string,
  hasHeader: boolean,
): CsvPreview {
  const lines = content.split(/\r?\n/).filter((l) => l.trim() !== '');
  if (lines.length === 0 || !hasHeader) return EMPTY_PREVIEW;
  const strip = (cell: string) => cell.trim().replace(/^"|"$/g, '');
  const columns = lines[0]
    .split(delimiter)
    .map(strip)
    .filter((c) => c !== '');
  if (columns.length === 0) return EMPTY_PREVIEW;

  const rows: Record<string, string>[] = [];
  const distinct: Record<string, string[]> = Object.fromEntries(columns.map((c) => [c, []]));
  for (const line of lines.slice(1, 1 + MAX_PREVIEW_ROWS)) {
    const cells = line.split(delimiter).map(strip);
    const row: Record<string, string> = {};
    columns.forEach((col, i) => {
      const cell = cells[i] ?? '';
      row[col] = cell;
      const seen = distinct[col];
      if (cell !== '' && seen.length < MAX_DISTINCT_VALUES && !seen.includes(cell)) {
        seen.push(cell);
      }
    });
    rows.push(row);
  }
  return { columns, valuesByColumn: distinct, rows };
}

/** Load + parse a CSV attachment for authoring previews. Best-effort: resolves
 * to an empty preview when the file is missing/unreadable or has no header,
 * so callers can fall back to free-text inputs. */
export function useCsvAttachmentPreview(
  flowId: string | undefined,
  attachmentId: string | undefined,
  delimiter: string,
  hasHeader: boolean,
): CsvPreview {
  const [preview, setPreview] = useState<CsvPreview>(EMPTY_PREVIEW);

  useEffect(() => {
    let cancelled = false;
    setPreview(EMPTY_PREVIEW);
    if (!flowId || !attachmentId || !hasHeader) return;
    getFlowAttachment(flowId, attachmentId)
      .then((detail) => {
        if (cancelled) return;
        setPreview(parseCsvPreview(detail.content ?? '', delimiter, hasHeader));
      })
      .catch(() => {
        // Preview is a convenience — leave the empty fallback in place.
      });
    return () => {
      cancelled = true;
    };
  }, [flowId, attachmentId, delimiter, hasHeader]);

  return preview;
}
