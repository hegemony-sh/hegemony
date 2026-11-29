// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { VersionInfo } from '@/api/contract';

/** The value the build uses when it does not know the commit or date. */
export const UNKNOWN_BUILD_VALUE = 'unknown';

/** Long enough to tell builds apart, short enough to read. */
const SHORT_COMMIT_LENGTH = 12;

/** Release and commit of this UI bundle, fixed at build time (vite.config.ts). */
export const UI_BUILD = {
  version: __HEGEMONY_UI_VERSION__,
  commit: __HEGEMONY_UI_COMMIT__,
} as const;

/** A commit cut to a readable length, or null when the build did not record one. */
export function shortCommit(commit: string): string | null {
  if (!commit || commit === UNKNOWN_BUILD_VALUE) {
    return null;
  }
  return commit.slice(0, SHORT_COMMIT_LENGTH);
}

/**
 * Whether this UI bundle is from another build than the API it talks to.
 *
 * A different release number always counts. Commits count only when both
 * sides recorded one: a local build records none, and it should not warn.
 */
export function isUiFromAnotherBuild(
  api: Pick<VersionInfo, 'version' | 'commit'>,
  ui: { version: string; commit: string } = UI_BUILD,
): boolean {
  if (api.version !== ui.version) {
    return true;
  }
  const apiCommit = shortCommit(api.commit);
  const uiCommit = shortCommit(ui.commit);
  return apiCommit !== null && uiCommit !== null && api.commit !== ui.commit;
}
