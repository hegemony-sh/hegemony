// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Recently chosen step handlers, per browser.
 *
 * A convenience for the step editor's handler browser only: it lists the
 * handlers this viewer picked last, so a flow author who keeps reaching for
 * the same few finds them at the top. It is not shared and not durable -
 * storage can be blocked or cleared at any time, and every read and write
 * falls back to "no recent handlers" when it is.
 */

const STORAGE_KEY = 'hegemony.recentStepHandlers';
const MAX_RECENT = 6;

/** The handler IDs chosen most recently, newest first. */
export function readRecentHandlers(): string[] {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    return Array.isArray(parsed)
      ? parsed.filter((item): item is string => typeof item === 'string').slice(0, MAX_RECENT)
      : [];
  } catch {
    return [];
  }
}

/** Put a handler first in the recent list; silently does nothing without storage. */
export function rememberRecentHandler(handlerId: string): void {
  try {
    const next = [handlerId, ...readRecentHandlers().filter((id) => id !== handlerId)].slice(
      0,
      MAX_RECENT,
    );
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
  } catch {
    // Storage unavailable (private window, blocked site data): nothing to remember.
  }
}
