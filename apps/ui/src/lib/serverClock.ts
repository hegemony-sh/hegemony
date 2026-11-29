// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Server-clock offset tracking.
 *
 * Live durations (a running run's elapsed time) must not depend on the
 * browser's clock — if it drifts from the server's clock, the displayed
 * elapsed is wrong (while a finished run, computed from two server
 * timestamps, stays correct). We keep the offset between the two clocks,
 * refreshed from the HTTP `Date` header of same-origin API responses, and
 * expose {@link serverNow} for anything that needs "now" against a
 * server-stamped timestamp.
 *
 * Estimating the offset needs care, because every error term in a naive
 * `Date.now() - Date.parse(header)` is *one-signed* — each makes the offset
 * too large, i.e. makes `serverNow()` run behind the real server clock,
 * which renders a just-started run as a negative duration:
 *
 * - **Header truncation.** `Date` has whole-second granularity, so the
 *   parsed value is the send time floored — up to a second early. Servers
 *   that cache the formatted header (uvicorn refreshes it on a timer) can
 *   lag further.
 * - **Network latency.** `Date.now()` is sampled after the response has
 *   crossed the network, so it is later than the send time by the response
 *   leg of the round trip.
 *
 * So we correct rather than accept: subtract half the measured round trip,
 * add back half the truncation quantum, and — since the residue is still
 * one-signed — keep the *minimum* offset seen in a sliding window instead of
 * the latest. Taking the minimum also makes the estimate stable between
 * renders, which matters as much as accuracy: an offset resampled per
 * response makes a live timer tick backwards whenever a slow request lands.
 */

/** Samples kept for the running minimum. Small: the browser clock can drift
 *  genuinely, and an over-long window would keep a stale offset alive. */
const WINDOW_SIZE = 8;

/** `Date` header granularity; the true send time is somewhere inside the
 *  second it names, so the midpoint is the unbiased estimate. */
const HEADER_QUANTUM_MS = 1000;

/** Samples whose round trip is this much worse than the best seen are
 *  dropped: their latency correction is the least trustworthy, and they are
 *  what makes a naive estimate jump. */
const RTT_OUTLIER_FACTOR = 4;

/** Floor under the "best round trip" the outlier test is measured against.
 *  `Date.now()` has millisecond granularity, so a same-host response can
 *  measure 0–1 ms; scaling the threshold straight off that would discard
 *  every genuinely-measured sample on a real network. A 100 ms round trip
 *  (the floor times the factor) contributes at most 50 ms of residual error,
 *  far inside the second-wide header quantum we are already correcting for,
 *  so keeping those samples costs nothing. */
const RTT_FLOOR_MS = 25;

/** offsetMs = browserNow - serverNow; positive means the browser is ahead.
 *  `rttMs` is null when the caller supplied no request-start timestamp: the
 *  round trip is then *unknown*, not zero, and must not set the bar the
 *  other samples are judged against. Such a sample is still kept — it got no
 *  latency correction, so its offset is inflated, and the running minimum
 *  below discards it on its own whenever a measured sample exists. */
let samples: { offsetMs: number; rttMs: number | null }[] = [];
let offsetMs = 0;
let synced = false;

function recompute(): void {
  if (samples.length === 0) {
    offsetMs = 0;
    synced = false;
    return;
  }
  const measured = samples.filter((s) => s.rttMs !== null).map((s) => s.rttMs as number);
  const threshold = measured.length
    ? Math.max(Math.min(...measured), RTT_FLOOR_MS) * RTT_OUTLIER_FACTOR
    : Infinity;
  const usable = samples.filter((s) => s.rttMs === null || s.rttMs <= threshold);
  // Every residual error inflates the offset, so the smallest sample is the
  // closest to truth — and using it consistently keeps serverNow() from
  // jumping between renders.
  offsetMs = Math.min(...(usable.length ? usable : samples).map((s) => s.offsetMs));
  synced = true;
}

/**
 * Record one observation of the server's clock.
 *
 * @param dateHeader - the response's `Date` header (ignored if unparsable)
 * @param requestStartedAt - `Date.now()` captured *before* the request went
 *   out; enables the latency correction. Omitted means no correction.
 * @param responseReceivedAt - `Date.now()` captured when the response landed.
 */
export function recordServerDate(
  dateHeader: string | null | undefined,
  requestStartedAt?: number,
  responseReceivedAt?: number,
): void {
  if (!dateHeader) return;
  const serverMs = Date.parse(dateHeader);
  if (Number.isNaN(serverMs)) return;

  const received = responseReceivedAt ?? Date.now();
  const rttMs = requestStartedAt === undefined ? null : Math.max(0, received - requestStartedAt);
  // The header names the second the response was sent, so the true send
  // instant is on average half a quantum later; the response then took about
  // half the round trip to reach us.
  const estimatedServerNowAtReceipt = serverMs + HEADER_QUANTUM_MS / 2 + (rttMs ?? 0) / 2;

  samples.push({ offsetMs: received - estimatedServerNowAtReceipt, rttMs });
  if (samples.length > WINDOW_SIZE) samples.shift();
  recompute();
}

/** Current server time in epoch ms, corrected for browser clock skew. */
export function serverNow(): number {
  return Date.now() - offsetMs;
}

/** Whether at least one server `Date` header has been observed. */
export function isServerClockSynced(): boolean {
  return synced;
}

/** Test seam: reset the tracked offset. */
export function __resetServerClock(): void {
  samples = [];
  offsetMs = 0;
  synced = false;
}

/**
 * Whether a fetched URL is this app's own API, i.e. same origin *and* under
 * `/api`.
 *
 * A substring test on `/api` is not enough. It matches a third-party URL
 * whose path merely contains the token (`https://cdn.example/apiary.js`), and
 * more importantly it matches any cross-origin `…/api/…` — a host that opts
 * its `Date` header into CORS with `Access-Control-Expose-Headers` would then
 * steer this app's clock. Resolving against the document origin settles both.
 */
function isOwnApiUrl(url: string): boolean {
  if (!url) return false;
  try {
    const resolved = new URL(url, window.location.href);
    if (resolved.origin !== window.location.origin) return false;
    return resolved.pathname === '/api' || resolved.pathname.startsWith('/api/');
  } catch {
    return false;
  }
}

/**
 * Wrap the global `fetch` once so API responses refresh the offset.
 * Same-origin only (the API is proxied under `/api`), where the `Date`
 * header is readable; cross-origin responses (where it is not CORS-exposed)
 * simply leave the offset unchanged. Idempotent.
 */
export function installServerClockSync(): void {
  if (typeof window === 'undefined') return;
  const current = window.fetch as typeof window.fetch & { __serverClockWrapped?: boolean };
  if (current.__serverClockWrapped) return;

  const wrapped = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const startedAt = Date.now();
    const response = await current(input, init);
    const receivedAt = Date.now();
    try {
      const url =
        typeof input === 'string'
          ? input
          : input instanceof URL
            ? input.href
            : input instanceof Request
              ? input.url
              : '';
      // Only trust our own API server's clock.
      if (isOwnApiUrl(url)) {
        recordServerDate(response.headers.get('date'), startedAt, receivedAt);
      }
    } catch {
      // Header not accessible (cross-origin) — keep the last offset.
    }
    return response;
  }) as typeof window.fetch & { __serverClockWrapped?: boolean };
  wrapped.__serverClockWrapped = true;
  window.fetch = wrapped;
}
