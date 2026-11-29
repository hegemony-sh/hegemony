// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * useRunEventHistory — pages a run's stored event history over REST.
 *
 * Both run detail tabs follow the same model: a *live* window fed by the
 * SSE stream, and the *history* behind it, which only the REST endpoint can
 * supply. This hook is that second half, shared so the two tabs cannot drift
 * apart on cursor handling — the part that has proven easy to get wrong.
 *
 * The `output` filter means each caller downloads only the half of the feed
 * it renders: the Events tab never pays for container output, and the Logs
 * tab never pays for milestones.
 *
 * Direction differs by what the caller is for. The Events tab pages
 * `forward` from the run's first event, because milestones are few and it
 * shows all of them. The Logs tab pages `backward` from the newest, because
 * output is unbounded and what you want on opening a log is its tail.
 */
import { useEffect, useRef, useState } from 'react';
import { listRunEvents } from '../api/client';
import type { RunEvent } from '../api/contract';

/** Endpoint's maximum page size — fewer round trips to walk the history. */
export const EVENT_PAGE_SIZE = 200;

export interface UseRunEventHistoryOptions {
  runId: string | undefined;
  /**
   * Which half of the feed to page in.
   *
   * Must be constant for the lifetime of the hook: changing it means the
   * loaded history describes a different feed, so it is discarded. Both
   * callers pass a literal.
   */
  output: 'include' | 'exclude' | 'only';
  /**
   * 'forward' walks from the run's first event; 'backward' from its last.
   * Constant for the hook's lifetime, for the same reason as `output`.
   */
  direction: 'forward' | 'backward';
  /**
   * Forward only. Newest seq the live source knows about; rises as the run
   * produces events and is what re-arms the catch-up.
   */
  newestKnownSeq?: number;
  /**
   * Forward only. Oldest seq the live source still holds. While the cursor
   * reaches back to it the two sources are gapless — no integer fits between
   * them — so no fetch is needed.
   */
  oldestKnownSeq?: number;
  /**
   * Backward only. The live source's lowest retained seq. History is paged in
   * below it, *including* that seq itself: the live source may hold only part
   * of that event, and the caller de-duplicates the overlap.
   *
   * Undefined means "not needed yet" and nothing is fetched.
   */
  beforeSeq?: number;
  /** Backward only. Cap on events fetched per pass and retained overall. */
  maxEvents?: number;
}

export interface UseRunEventHistoryResult {
  /** Loaded history, ascending by seq. */
  history: RunEvent[];
  /** True only while the first pass for a run is in flight. */
  backfilling: boolean;
  /** Older events exist that this hook is not holding. */
  truncated: boolean;
}

export function useRunEventHistory({
  runId,
  output,
  direction,
  newestKnownSeq,
  oldestKnownSeq,
  beforeSeq,
  maxEvents,
}: UseRunEventHistoryOptions): UseRunEventHistoryResult {
  const [history, setHistory] = useState<RunEvent[]>([]);
  // Mirrors `history` so a pass can inspect what it has accumulated without
  // reading state inside an updater — updaters must stay side-effect free,
  // and StrictMode may invoke them twice.
  const historyRef = useRef<RunEvent[]>([]);
  const [backfilling, setBackfilling] = useState(false);
  const [truncated, setTruncated] = useState(false);

  // Forward paging cursor: the highest seq pulled in so far.
  const loadedThroughSeq = useRef<number | undefined>(undefined);
  // Backward mode holds a *coverage interval*: history spans
  // [coveredFromSeq, coveredThroughSeq). Tracking both ends is what keeps a
  // live source that keeps trimming from re-fetching what is already held.
  const coveredFromSeq = useRef<number | undefined>(undefined);
  const coveredThroughSeq = useRef<number | undefined>(undefined);
  const fetchingRef = useRef(false);
  // Only the first pass for a run drives the indicator. Later passes catch up
  // underneath a list already on screen; toggling an indicator for each one
  // makes the view flicker on every arriving event.
  const backfilledRef = useRef(false);
  // Bumped when the run changes, so an in-flight pass can tell it has gone
  // stale. Deliberately not tied to the live window: an event arriving
  // mid-backfill must not truncate the pass, since nothing would schedule a
  // successor and the history would keep a hole.
  const generationRef = useRef(0);

  const applyHistory = (next: (prev: RunEvent[]) => RunEvent[]) => {
    historyRef.current = next(historyRef.current);
    setHistory(historyRef.current);
  };

  useEffect(() => {
    generationRef.current += 1;
    historyRef.current = [];
    setHistory([]);
    setBackfilling(false);
    setTruncated(false);
    loadedThroughSeq.current = undefined;
    coveredFromSeq.current = undefined;
    coveredThroughSeq.current = undefined;
    fetchingRef.current = false;
    backfilledRef.current = false;
  }, [runId, output, direction]);

  useEffect(() => {
    if (!runId) return;
    if (fetchingRef.current) return;

    // Exclusive upper bound the caller needs covered. beforeSeq + 1 rather
    // than beforeSeq: the live buffer trims individual lines, so it can hold
    // the tail of a multi-line event whose earlier lines are already gone.
    // Re-fetching that event is how those lines come back.
    const wantCoveredThrough = beforeSeq == null ? undefined : beforeSeq + 1;
    let topUpFrom: number | undefined;

    if (direction === 'forward') {
      if (newestKnownSeq == null) return;
      const cursor = loadedThroughSeq.current;
      if (cursor != null && oldestKnownSeq != null && cursor >= oldestKnownSeq - 1) return;
    } else {
      if (wantCoveredThrough == null) return;
      const covered = coveredThroughSeq.current;
      if (covered == null) {
        // First activation: walk down from the live source's low-water mark.
        coveredFromSeq.current = wantCoveredThrough;
        coveredThroughSeq.current = wantCoveredThrough;
      } else if (wantCoveredThrough > covered) {
        // The live source trimmed further. Only the newly exposed interval
        // [covered, wantCoveredThrough) is missing — re-walking the whole
        // tail again would re-fetch everything already held, on every
        // arriving line once the buffer is full.
        topUpFrom = covered - 1;
      } else {
        return;
      }
    }

    const generation = generationRef.current;
    const isStale = () => generationRef.current !== generation;
    const ownsIndicator = !backfilledRef.current;
    fetchingRef.current = true;
    if (ownsIndicator) setBackfilling(true);

    (async () => {
      try {
        let loaded = 0;
        let cursor = topUpFrom;
        for (;;) {
          const paging =
            direction === 'forward'
              ? { after_seq: loadedThroughSeq.current }
              : topUpFrom != null
                ? { after_seq: cursor }
                : { before_seq: coveredFromSeq.current };
          const response = await listRunEvents(runId, {
            output,
            limit: EVENT_PAGE_SIZE,
            ...paging,
          });
          if (isStale()) return;
          const page = response.events;
          if (page.length === 0) break;

          const highest = Math.max(...page.map((e) => e.seq));
          const lowest = Math.min(...page.map((e) => e.seq));

          if (direction === 'forward') {
            // A page that fails to advance the cursor would loop forever
            if (loadedThroughSeq.current != null && highest <= loadedThroughSeq.current) break;
            loadedThroughSeq.current = highest;
            applyHistory((prev) => [...prev, ...page]);
          } else if (topUpFrom != null) {
            if (cursor != null && highest <= cursor) break;
            cursor = highest;
            // Anything at or above the caller's bound is still in the live
            // source; keeping it would double-store what the merge dedupes.
            const gapFill = page.filter((e) => e.seq < wantCoveredThrough!);
            if (gapFill.length > 0) applyHistory((prev) => [...prev, ...gapFill]);
            if (highest >= wantCoveredThrough! - 1) break;
          } else {
            if (coveredFromSeq.current != null && lowest >= coveredFromSeq.current) break;
            coveredFromSeq.current = lowest;
            applyHistory((prev) => [...page, ...prev]);
          }

          loaded += page.length;
          if (!response.has_more) break;
          if (direction === 'backward' && maxEvents != null && loaded >= maxEvents) {
            // Stop at the caller's budget, but say so: silently showing a
            // prefix of a log reads as the whole log.
            setTruncated(true);
            break;
          }
        }

        if (direction === 'backward') {
          coveredThroughSeq.current = wantCoveredThrough;
          // Retained history is bounded too, not just each pass: a run that
          // keeps trimming would otherwise accumulate its whole output here.
          if (maxEvents != null && historyRef.current.length > maxEvents) {
            const kept = historyRef.current.slice(-maxEvents);
            coveredFromSeq.current = kept[0]?.seq ?? coveredFromSeq.current;
            applyHistory(() => kept);
            setTruncated(true);
          }
        }
      } catch {
        // Leave what loaded in place; the next event re-runs this effect
      } finally {
        // A stale pass owns none of this any more — the run-change reset
        // already cleared it and a successor may hold it, so releasing here
        // would let two passes run at once.
        if (!isStale()) {
          fetchingRef.current = false;
          // Released even when this pass threw: a later pass fills any hole
          // silently, and a stuck indicator is worse than an early one.
          if (ownsIndicator) {
            backfilledRef.current = true;
            setBackfilling(false);
          }
        }
      }
    })();
  }, [runId, output, direction, newestKnownSeq, oldestKnownSeq, beforeSeq, maxEvents]);

  return { history, backfilling, truncated };
}
