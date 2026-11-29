// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Live countdowns against a server-stamped deadline: a loop waiting between
 * iterations and a general.sleep step waiting for its timer.
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { serverNow } from '@/lib/serverClock';

/**
 * Remaining whole seconds until `until` (ISO timestamp), ticking once a
 * second; null when absent, unparsable, or already elapsed.
 *
 * Clock-skew guard: the deadline is stamped with the SERVER clock, so it is
 * compared against the skew-corrected {@link serverNow}. If it is still not
 * in the future when it first arrives (offset not yet observed, residual
 * drift), fall back to counting down `fallbackSeconds` from first sight —
 * the badge clears when the server-side wait ends and the next status
 * update removes the deadline.
 */
export function useCountdownSeconds(
  until: string | undefined,
  fallbackSeconds?: number,
): number | null {
  const target = useMemo(() => {
    if (!until) return null;
    const ts = Date.parse(until);
    if (Number.isNaN(ts)) return null;
    if (ts <= serverNow() && fallbackSeconds && fallbackSeconds > 0) {
      return serverNow() + fallbackSeconds * 1000;
    }
    return ts;
  }, [until, fallbackSeconds]);

  const remainingFor = useCallback(
    () => (target != null ? Math.ceil((target - serverNow()) / 1000) : null),
    [target],
  );

  const [remaining, setRemaining] = useState<number | null>(remainingFor);

  useEffect(() => {
    setRemaining(remainingFor());
    if (target == null) return;
    const timer = window.setInterval(() => {
      const next = remainingFor();
      setRemaining(next);
      if (next == null || next <= 0) window.clearInterval(timer);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [target, remainingFor]);

  return remaining != null && remaining > 0 ? remaining : null;
}

/**
 * A countdown as a clock: "45s", "4:05", "1:02:05".
 */
export function formatCountdown(seconds: number): string {
  const total = Math.max(0, Math.ceil(seconds));
  if (total < 60) return `${total}s`;
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, '0');
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`;
}
