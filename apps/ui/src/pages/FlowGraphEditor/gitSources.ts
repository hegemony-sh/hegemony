// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** A step's ``sources`` list (the ``git-sources`` widget), as the step plugins read it. */

/** One entry of a step's ``sources`` list, as the step plugins read it. */
export interface GitSourceEntry {
  kind: 'git';
  repository: string;
  ref?: string;
  path?: string;
  mount?: string;
}

/** The entries of a stored value; anything that is not a list reads as none. */
export function readGitSources(value: unknown): GitSourceEntry[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .map((item) => {
      const entry: GitSourceEntry = {
        kind: 'git',
        repository: typeof item.repository === 'string' ? item.repository : '',
      };
      for (const key of ['ref', 'path', 'mount'] as const) {
        if (typeof item[key] === 'string' && item[key]) entry[key] = item[key] as string;
      }
      return entry;
    });
}
