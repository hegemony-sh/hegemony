// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Turning run events into terminal lines.
 *
 * Output reaches the UI two ways — live over SSE, and as history over REST —
 * and the two must produce byte-identical lines, or the same output would
 * render differently depending on when you opened the tab. That is why this
 * lives apart from either caller.
 */

export interface TerminalLine {
  seq: number;
  subIndex: number;
  ts: string;
  stepId: string;
  stepRunId: string;
  stream: 'stdout' | 'stderr';
  text: string;
  /** Display name from attrs.device_name — set for per-device output (SSH steps) */
  deviceName?: string;
}

/** Sort by emission order, then by position within a batched message. */
export function compareTerminalLines(a: TerminalLine, b: TerminalLine): number {
  if (a.seq !== b.seq) {
    return a.seq - b.seq;
  }
  return a.subIndex - b.subIndex;
}

/**
 * Split one run event into terminal lines, or none if it is not output.
 *
 * The worker batches several lines into a single event's message, so one
 * event commonly yields several lines; `subIndex` preserves their order
 * within the shared seq.
 */
export function runEventToTerminalLines(event: {
  seq?: number | null;
  ts?: string | null;
  message?: string | null;
  step_id?: string | null;
  step_run_id?: string | null;
  attrs?: unknown;
}): TerminalLine[] {
  const attrs = event.attrs as Record<string, unknown> | undefined;
  if (!attrs || attrs.milestone !== 'output') return [];

  const stream = attrs.stream as 'stdout' | 'stderr';
  if (stream !== 'stdout' && stream !== 'stderr') return [];

  const seq = event.seq;
  if (typeof seq !== 'number' || !Number.isFinite(seq)) return [];

  const deviceName =
    typeof attrs.device_name === 'string' && attrs.device_name ? attrs.device_name : undefined;
  const textLines = (event.message ?? '').split('\n');
  const lines: TerminalLine[] = [];
  for (let i = 0; i < textLines.length; i++) {
    const text = textLines[i];
    // Skip the empty trailing element a trailing newline leaves behind
    if (i === textLines.length - 1 && text === '') continue;
    lines.push({
      seq,
      subIndex: i,
      ts: event.ts ?? '',
      stepId: event.step_id ?? '',
      stepRunId: event.step_run_id ?? '',
      stream,
      text,
      deviceName,
    });
  }
  return lines;
}

/**
 * Splice paged history in front of the live tail.
 *
 * Both sides are already ascending, and they overlap only at the seam: the
 * history fetch deliberately re-reads the event the live buffer was trimmed
 * partway through. Cutting history at that point with a binary search keeps
 * this off the render path — a full re-sort would run on every arriving line,
 * over a log that can hold tens of thousands of them.
 */
export function spliceTerminalHistory(
  history: TerminalLine[],
  live: TerminalLine[],
): TerminalLine[] {
  if (history.length === 0) return live;
  if (live.length === 0) return history;

  const firstLive = live[0];
  let low = 0;
  let high = history.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (compareTerminalLines(history[mid], firstLive) < 0) low = mid + 1;
    else high = mid;
  }
  return low === 0 ? live : [...history.slice(0, low), ...live];
}
