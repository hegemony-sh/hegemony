// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared visibility rules for run-event lists (Events tab + tab badge).
 *
 * Run events are immutable and append-only, so an "updating in place" pull
 * progress row is a client-side fold: of the pull_progress events per step
 * run only the latest survives, and none once a newer pull_complete closed
 * the pull. Because pull_complete is always newer than the rows it closes
 * while pagination only loads OLDER events, a paginated-in pull_progress
 * always finds its closing pull_complete already in memory — completed pulls
 * can never resurrect.
 */
import type { RunEvent } from '../api/contract';

/**
 * Per-step identity for folding. Both ids are nullable on RunEvent, and a
 * blank string is as identity-less as null — treat them the same so this
 * matches the `||` fallback the event-stream hook folds on. Without an
 * identity there is no step to fold against, so such an event is left alone
 * rather than sharing a catch-all bucket with unrelated pulls.
 */
function pullKey(event: RunEvent): string | undefined {
  return event.step_run_id || event.step_id || undefined;
}

/**
 * The Events tab's two sources as one list: the run payload's live window and
 * the REST history behind it, de-duplicated by `seq` so neither can
 * double-render a row, reduced to what is actually shown.
 *
 * Callers keep this at the page level rather than inside the tab, because the
 * tab bar's count has to agree with the list exactly and the tab is unmounted
 * whenever another tab is open — a count derived down there would sit blank
 * until the tab's first visit.
 */
export function mergeVisibleRunEvents(history: RunEvent[], liveWindow: RunEvent[]): RunEvent[] {
  const bySeq = new Map<number, RunEvent>();
  for (const event of [...history, ...liveWindow]) {
    if (event.seq != null) bySeq.set(event.seq, event);
  }
  return visibleRunEvents([...bySeq.values()].sort((a, b) => a.seq - b.seq));
}

export function visibleRunEvents(events: RunEvent[]): RunEvent[] {
  const latestProgressSeq = new Map<string, number>();
  const latestCompleteSeq = new Map<string, number>();
  for (const event of events) {
    const attrs = event.attrs as Record<string, unknown> | undefined;
    const milestone = attrs?.milestone;
    if (milestone !== 'pull_progress' && milestone !== 'pull_complete') continue;
    const key = pullKey(event);
    if (!key) continue;
    const target = milestone === 'pull_progress' ? latestProgressSeq : latestCompleteSeq;
    if (event.seq > (target.get(key) ?? Number.NEGATIVE_INFINITY)) {
      target.set(key, event.seq);
    }
  }

  return events.filter((event) => {
    const attrs = event.attrs as Record<string, unknown> | undefined;
    const milestone = attrs?.milestone;
    // Container output lines live in the Logs tab / terminal, not the list
    if (milestone === 'output') return false;
    if (milestone !== 'pull_progress') return true;
    const key = pullKey(event);
    if (!key) return true;
    if (event.seq !== latestProgressSeq.get(key)) return false;
    return !((latestCompleteSeq.get(key) ?? Number.NEGATIVE_INFINITY) > event.seq);
  });
}
