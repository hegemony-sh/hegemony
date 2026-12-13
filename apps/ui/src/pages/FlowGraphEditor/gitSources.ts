// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** A step's ``sources`` list (the ``git-sources`` widget), as the step plugins read it. */

/** What a source reads: a registered Git repository, or a File Repository. */
export type SourceKind = 'git' | 'file';

/** How a File Repository source reaches the step: a read-only copy, or download links. */
export type SourceDelivery = 'copy' | 'link';

/** One entry of a step's ``sources`` list, as the step plugins read it. */
export interface GitSourceEntry {
  kind: SourceKind;
  repository: string;
  /** Git only: a branch, tag or commit. */
  ref?: string;
  path?: string;
  mount?: string;
  /** File Repository only; absent means a copy. */
  delivery?: SourceDelivery;
}

/** The entries of a stored value; anything that is not a list reads as none. */
export function readGitSources(value: unknown): GitSourceEntry[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .map((item) => {
      // An entry keeps its kind, so editing a step never turns one kind into the other.
      const kind: SourceKind = item.kind === 'file' ? 'file' : 'git';
      const entry: GitSourceEntry = {
        kind,
        repository: typeof item.repository === 'string' ? item.repository : '',
      };
      for (const key of ['ref', 'path', 'mount'] as const) {
        if (typeof item[key] === 'string' && item[key]) entry[key] = item[key] as string;
      }
      if (kind === 'file') {
        delete entry.ref;
        if (item.delivery === 'link') entry.delivery = 'link';
      }
      return entry;
    });
}

/** The value to store: blank optional parts are left out, and no rows is unset. */
export function toStoredSources(entries: GitSourceEntry[]): GitSourceEntry[] | undefined {
  if (entries.length === 0) return undefined;
  return entries.map((entry) => {
    const out: GitSourceEntry = {
      kind: entry.kind,
      repository: entry.repository,
    };
    const keys =
      entry.kind === 'file' ? (['path', 'mount'] as const) : (['ref', 'path', 'mount'] as const);
    for (const key of keys) {
      const part = entry[key];
      if (part) out[key] = part;
    }
    if (entry.kind === 'file' && entry.delivery === 'link') out.delivery = 'link';
    return out;
  });
}

/** One line for a read-only view: ``repository@ref:path → mount``, and how a file source arrives. */
export function describeSource(entry: GitSourceEntry): string {
  const ref = entry.kind === 'git' && entry.ref ? `@${entry.ref}` : '';
  const path = entry.path ? `:${entry.path}` : '';
  const mount = entry.mount ?? `/sources/${entry.repository}`;
  if (entry.kind === 'file') {
    const how = entry.delivery === 'link' ? 'by link' : 'copied';
    return `File Repository ${entry.repository}${path} → ${mount} (${how})`;
  }
  return `${entry.repository}${ref}${path} → ${mount}`;
}
