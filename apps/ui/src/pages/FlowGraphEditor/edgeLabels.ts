// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Edge-label rules that do not need React.
 *
 * Branch and decision edges show a default label (the case or option name,
 * or "Else" / "Expired"). The default is worked out when the edge is drawn
 * and is never stored: an edge's `label` holds only text the user typed, or
 * `""` when they cleared the default on purpose. So saving a flow never adds
 * labels nobody wrote, and renaming a case shows the new name at once.
 */

/** The parts of a node that decide its edges' default labels. */
export interface LabelSource {
  type?: string;
  cases?: ReadonlyArray<{ id: string; label: string }> | null;
  options?: ReadonlyArray<{ id: string; label: string }> | null;
}

/**
 * Default label for an edge leaving `source` on `outcome`, or undefined when
 * the edge has none. Only branch and decision edges have one: `case:<id>`
 * shows the case or option name, a branch's `else` shows "Else", and a
 * decision's `expired` shows "Expired".
 */
export function defaultEdgeLabel(
  source: LabelSource | undefined,
  outcome: string | null | undefined,
): string | undefined {
  if (!source || !outcome) return undefined;
  if (source.type !== 'branch' && source.type !== 'decision') return undefined;
  if (outcome.startsWith('case:')) {
    const id = outcome.slice('case:'.length);
    const named = source.type === 'branch' ? source.cases : source.options;
    return named?.find((c) => c.id === id)?.label || id;
  }
  if (source.type === 'branch' && outcome === 'else') return 'Else';
  if (source.type === 'decision' && outcome === 'expired') return 'Expired';
  return undefined;
}

/** The text an edge shows: its stored label, else its default. */
export function shownEdgeLabel(
  stored: string | undefined,
  fallback: string | undefined,
): string | undefined {
  return stored !== undefined ? stored : fallback;
}

/**
 * The stored label after the user finishes editing.
 *
 * `draft` is what they typed, `shown` what the edge showed before and
 * `fallback` its default label. Returns `{ changed: false }` when nothing
 * changes. Typing the default, or clearing a plain edge, stores nothing;
 * clearing a branch or decision edge stores `""` so its default stays hidden.
 */
export function labelAfterEdit(
  draft: string,
  shown: string | undefined,
  fallback: string | undefined,
): { changed: false } | { changed: true; label: string | undefined } {
  // Untouched text is no edit, even when the stored label ends in whitespace
  // (e.g. written in YAML); compare before trimming so it is kept as-is.
  if (draft === (shown ?? '')) return { changed: false };
  const value = draft.replace(/\s+$/, '');
  if (value === (shown ?? '')) return { changed: false };
  if (value === '') return { changed: true, label: fallback ? '' : undefined };
  if (value === fallback) return { changed: true, label: undefined };
  return { changed: true, label: value };
}

/**
 * The stored label after its case/option was renamed from `oldName` to
 * `newName`.
 *
 * When the name really changed, a stored label equal to the old name (older
 * flows stored the name) is dropped, so the edge shows its default, which is
 * now the new name. A label the user typed, or cleared on purpose, is kept,
 * and nothing changes when the name stayed the same.
 */
export function labelAfterCaseRename(
  current: string | undefined,
  oldName: string | undefined,
  newName: string | undefined,
): string | undefined {
  if (oldName === newName) return current;
  return current !== undefined && current === oldName ? undefined : current;
}

/** The API accepts label_offset coordinates only within ±100,000 (EdgeWaypoint). */
const MAX_LABEL_OFFSET = 100_000;

/** Keep a dragged label offset inside the range the API accepts, so saving never fails. */
export function clampOffset(value: number): number {
  return Math.max(-MAX_LABEL_OFFSET, Math.min(MAX_LABEL_OFFSET, value));
}

/** `case:<id>` handle -> display name, for a branch's cases or a decision's options. */
export function namesByHandle(
  items: ReadonlyArray<{ id: string; label: string }> | null | undefined,
): Map<string, string> {
  return new Map((items ?? []).map((item) => [`case:${item.id}`, item.label]));
}
