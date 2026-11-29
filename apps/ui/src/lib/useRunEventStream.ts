// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * useRunEventStream — React hook for streaming run events via SSE.
 *
 * Connects to GET /bff/runs/{runId}/events/stream using ticket-based auth.
 * Filters for container output events (attrs.milestone === "output"), splits
 * batch messages into individual lines, and maintains a capped buffer of
 * TerminalLine objects.
 *
 * This is the *live* half of the Logs tab's data. Anything the buffer drops
 * is still stored server-side: `linesTrimmed` says that happened, and the
 * first remaining line's seq is where the REST history has to pick up for
 * the two halves to be gapless.
 */
import { useState, useEffect, useRef, useCallback } from 'react';
import { createRunEventStreamWithAuth } from '../api/client';
import { compareTerminalLines, runEventToTerminalLines } from './terminalLines';
import type { TerminalLine } from './terminalLines';

/** Live line budget when HEGEMONY_UI_MAX_TERMINAL_LINES says nothing. */
const DEFAULT_MAX_LINES = 50000;

/**
 * Live line budget. Rendering is virtualized, so this bounds memory rather
 * than DOM cost; trimming here is a backstop, not the routine path, and what
 * it drops stays recoverable from the REST history.
 *
 * Build-time overridable because the trim is otherwise unreachable in a test:
 * exercising the recovery path means producing 50000 lines, which no mocked
 * stream can do. Lowering it lets the E2E suite drive the real trim and the
 * real backfill. It is a genuine knob either way — a memory-constrained
 * deployment can legitimately want a smaller buffer — so it is read like the
 * other UI build settings rather than smuggled in as a test hook.
 */
const configuredMaxLines = Number(import.meta.env.HEGEMONY_UI_MAX_TERMINAL_LINES);
const MAX_LINES =
  Number.isFinite(configuredMaxLines) && configuredMaxLines > 0
    ? Math.floor(configuredMaxLines)
    : DEFAULT_MAX_LINES;

export type { TerminalLine };

/**
 * Live image-pull state for one container.run step, folded from its
 * pull_start / pull_progress / pull_complete milestone events. Run events are
 * immutable and append-only, so "updating in place" is this client-side fold.
 */
export interface PullProgressInfo {
  stepRunId: string;
  stepId: string;
  image?: string;
  /** 'downloading' | 'extracting' */
  phase?: string;
  /** Overall percent (0-100); null while layer totals are still unknown */
  pct: number | null;
  bytesCurrent?: number;
  bytesTotal?: number;
  layersComplete?: number;
  layersTotal?: number;
  message: string;
  seq: number;
  /** True once pull_complete was seen */
  done: boolean;
}

interface UseRunEventStreamOptions {
  runId: string;
  /** Only stream when enabled (e.g., run is active) */
  enabled?: boolean;
  /** Optional step_run_id filter (server-side) */
  stepRunId?: string;
  /** SSE poll interval in seconds */
  pollInterval?: number;
}

interface UseRunEventStreamResult {
  lines: TerminalLine[];
  connected: boolean;
  completed: boolean;
  error: string | undefined;
  /** Set of unique stepIds seen in the stream */
  activeStepIds: Set<string>;
  /**
   * Sequence number of the most recently received run event (any kind).
   * Consumers can depend on this to refresh derived state (e.g. step_runs)
   * as soon as the backend emits a new event, without polling.
   */
  lastEventSeq: number | undefined;
  /**
   * Latest image-pull state per step run (keyed by step_run_id, falling back
   * to step_id), driving in-place progress displays during long pulls.
   */
  pullProgress: Map<string, PullProgressInfo>;
  /**
   * True once the line budget dropped output the buffer had held. Its cue to
   * the caller is not "warn the user" but "the history below me is missing —
   * page it in", since everything trimmed is still stored server-side.
   */
  linesTrimmed: boolean;
}

export function useRunEventStream({
  runId,
  enabled = true,
  stepRunId,
  pollInterval,
}: UseRunEventStreamOptions): UseRunEventStreamResult {
  const [lines, setLines] = useState<TerminalLine[]>([]);
  const [connected, setConnected] = useState(false);
  const [completed, setCompleted] = useState(false);
  const [error, setError] = useState<string | undefined>();
  const [activeStepIds, setActiveStepIds] = useState<Set<string>>(new Set());
  const [lastEventSeq, setLastEventSeq] = useState<number | undefined>(undefined);
  const [pullProgress, setPullProgress] = useState<Map<string, PullProgressInfo>>(new Map());
  const [linesTrimmed, setLinesTrimmed] = useState(false);
  // Mirrors `lines` so the append path can decide about trimming without
  // reading state inside an updater.
  const linesRef = useRef<TerminalLine[]>([]);

  const lastSeqRef = useRef<number | undefined>(undefined);
  const esRef = useRef<EventSource | null>(null);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const reconnectDelayRef = useRef(1000);
  const mountedRef = useRef(true);
  const completedRef = useRef(completed);
  const prevRunIdRef = useRef(runId);

  // Reset all state when runId changes to prevent cross-run output mixing
  useEffect(() => {
    if (prevRunIdRef.current !== runId) {
      prevRunIdRef.current = runId;
      linesRef.current = [];
      setLines([]);
      setConnected(false);
      setCompleted(false);
      setError(undefined);
      setActiveStepIds(new Set());
      lastSeqRef.current = undefined;
      completedRef.current = false;
      setLastEventSeq(undefined);
      setPullProgress(new Map());
      setLinesTrimmed(false);
    }
  }, [runId]);

  useEffect(() => {
    completedRef.current = completed;
  }, [completed]);

  const cleanup = useCallback(() => {
    if (esRef.current) {
      esRef.current.close();
      esRef.current = null;
    }
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
  }, []);

  const connect = useCallback(async () => {
    if (!mountedRef.current) return;

    cleanup();

    try {
      const es = await createRunEventStreamWithAuth(
        runId,
        stepRunId,
        lastSeqRef.current,
        pollInterval,
      );
      if (!mountedRef.current) {
        es.close();
        return;
      }

      esRef.current = es;

      es.addEventListener('connected', () => {
        if (!mountedRef.current) return;
        setConnected(true);
        setError(undefined);
        reconnectDelayRef.current = 1000; // reset backoff
      });

      es.addEventListener('stream_error', (e: MessageEvent) => {
        if (!mountedRef.current) return;
        try {
          const data = JSON.parse(e.data) as { message?: string; detail?: string };
          setError(
            data.detail
              ? `${data.message || 'Stream error'}: ${data.detail}`
              : data.message || 'Stream error',
          );
        } catch {
          setError('Stream error');
        }
      });

      es.addEventListener('run_event', (e: MessageEvent) => {
        if (!mountedRef.current) return;
        try {
          const data = JSON.parse(e.data);
          const seq = data.seq as number;
          // The reconnect cursor only ever moves forward: it is replayed back
          // to the server as after_seq, so letting an out-of-order event drag
          // it backwards would re-deliver everything in between.
          if (Number.isFinite(seq) && (lastSeqRef.current == null || seq > lastSeqRef.current)) {
            lastSeqRef.current = seq;
            setLastEventSeq(seq);
          }

          const attrs = data.attrs as Record<string, unknown> | undefined;

          // Fold image-pull milestones into per-step pull state
          const milestone = attrs?.milestone;
          if (
            milestone === 'pull_start' ||
            milestone === 'pull_progress' ||
            milestone === 'pull_complete'
          ) {
            const pullStepRunId = (data.step_run_id as string) || '';
            const pullStepId = (data.step_id as string) || '';
            const key = pullStepRunId || pullStepId;
            if (key && attrs) {
              const message = (data.message as string) || '';
              setPullProgress((prev) => {
                const existing = prev.get(key);
                // Reconnect safety: never apply an event older than displayed
                if (existing && seq <= existing.seq) return prev;
                const next = new Map(prev);
                if (milestone === 'pull_start') {
                  next.set(key, {
                    stepRunId: pullStepRunId,
                    stepId: pullStepId,
                    image: typeof attrs.image === 'string' ? attrs.image : undefined,
                    pct: null,
                    message,
                    seq,
                    done: false,
                  });
                } else if (milestone === 'pull_progress') {
                  const rawPct = typeof attrs.progress_pct === 'number' ? attrs.progress_pct : null;
                  next.set(key, {
                    stepRunId: pullStepRunId,
                    stepId: pullStepId,
                    image: typeof attrs.image === 'string' ? attrs.image : existing?.image,
                    phase: typeof attrs.phase === 'string' ? attrs.phase : existing?.phase,
                    // Displayed percent never moves backwards (late layer
                    // totals can shrink the honest value); bytes stay truthful.
                    pct:
                      rawPct == null
                        ? (existing?.pct ?? null)
                        : Math.max(existing?.pct ?? 0, rawPct),
                    // A metric the event does not carry keeps its last known
                    // value rather than blanking the bar's caption — the
                    // emitter omits totals only until layers report them.
                    bytesCurrent:
                      typeof attrs.bytes_current === 'number'
                        ? attrs.bytes_current
                        : existing?.bytesCurrent,
                    bytesTotal:
                      typeof attrs.bytes_total === 'number'
                        ? attrs.bytes_total
                        : existing?.bytesTotal,
                    layersComplete:
                      typeof attrs.layers_complete === 'number'
                        ? attrs.layers_complete
                        : existing?.layersComplete,
                    layersTotal:
                      typeof attrs.layers_total === 'number'
                        ? attrs.layers_total
                        : existing?.layersTotal,
                    message,
                    seq,
                    done: false,
                  });
                } else {
                  next.set(key, {
                    stepRunId: pullStepRunId,
                    stepId: pullStepId,
                    // pull_complete carries the image too, so a client that
                    // joined mid-pull and missed pull_start still names it.
                    image: typeof attrs.image === 'string' ? attrs.image : existing?.image,
                    pct: 100,
                    message,
                    seq,
                    done: true,
                  });
                }
                return next;
              });
            }
            return;
          }

          // Only process container output events
          if (!attrs || attrs.milestone !== 'output') return;

          // Shared with the REST history path so the same event yields the
          // same lines however it reached the client.
          const newLines = runEventToTerminalLines(data);
          const stepId = (data.step_id as string) || '';

          if (newLines.length > 0) {
            // Computed against a ref rather than inside a setLines updater:
            // updaters run when React processes the queue, not at call time,
            // so a flag assigned inside one is still unset on the next line —
            // which silently left linesTrimmed false and the Logs history
            // backfill permanently disarmed.
            const prev = linesRef.current;
            const lastPrev = prev.length > 0 ? prev[prev.length - 1] : null;
            const firstNew = newLines[0];
            // Fast path: SSE events arrive in monotonic seq order, so just
            // append. Only dedupe+sort on reconnect, where overlap is possible.
            const isOrdered =
              !lastPrev ||
              firstNew.seq > lastPrev.seq ||
              (firstNew.seq === lastPrev.seq && firstNew.subIndex > lastPrev.subIndex);

            let combined: TerminalLine[];
            if (isOrdered) {
              combined = [...prev, ...newLines];
            } else {
              const seen = new Set(prev.map((l) => `${l.seq}:${l.subIndex}`));
              const deduped = newLines.filter((l) => !seen.has(`${l.seq}:${l.subIndex}`));
              combined =
                deduped.length === 0 ? prev : [...prev, ...deduped].sort(compareTerminalLines);
            }

            if (combined !== prev) {
              const trimmed = combined.length > MAX_LINES;
              const next = trimmed ? combined.slice(-MAX_LINES) : combined;
              linesRef.current = next;
              setLines(next);
              if (trimmed) setLinesTrimmed(true);
            }

            // Track active step IDs
            setActiveStepIds((prev) => {
              if (prev.has(stepId)) return prev;
              const next = new Set(prev);
              next.add(stepId);
              return next;
            });
          }
        } catch {
          // Ignore malformed events
        }
      });

      es.addEventListener('complete', () => {
        if (!mountedRef.current) return;
        completedRef.current = true;
        setCompleted(true);
        setConnected(false);
        es.close();
        esRef.current = null;
      });

      es.onerror = () => {
        if (!mountedRef.current) return;
        setConnected(false);
        es.close();
        esRef.current = null;

        if (!completedRef.current) {
          // Reconnect with exponential backoff
          const delay = reconnectDelayRef.current;
          reconnectDelayRef.current = Math.min(delay * 2, 10000);
          reconnectTimerRef.current = setTimeout(() => {
            if (mountedRef.current) connect();
          }, delay);
        }
      };
    } catch {
      if (!mountedRef.current) return;
      setError('Failed to connect to event stream');
      setConnected(false);
    }
  }, [runId, stepRunId, pollInterval, cleanup]);

  useEffect(() => {
    mountedRef.current = true;

    if (enabled && !completed) {
      connect();
    }

    return () => {
      mountedRef.current = false;
      completedRef.current = false;
      cleanup();
    };
  }, [enabled, completed, connect, cleanup]);

  return {
    lines,
    connected,
    completed,
    error,
    activeStepIds,
    lastEventSeq,
    pullProgress,
    linesTrimmed,
  };
}
