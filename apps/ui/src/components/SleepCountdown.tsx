// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SleepCountdown — live time left on a running general.sleep step.
 *
 * The worker stamps the timer's end (`waiting_until`) and length
 * (`sleep_seconds`) on the step run when the timer starts. The bar fills as
 * the wait passes, so a long sleep reads as progress instead of a stall.
 * The compact variant is sized for graph nodes; the full variant adds the
 * wake-up time for the step detail panel.
 */
import { Hourglass } from 'lucide-react';
import { formatCountdown, useCountdownSeconds } from '@/lib/useCountdown';

export interface SleepCountdownProps {
  /** ISO timestamp the timer fires at (server clock) */
  until: string;
  /** Length of the whole sleep in seconds */
  totalSeconds?: number;
  /** Compact variant for graph nodes */
  compact?: boolean;
}

export function SleepCountdown({ until, totalSeconds, compact = false }: SleepCountdownProps) {
  const remaining = useCountdownSeconds(until, totalSeconds);
  if (remaining == null) return null;

  const pct =
    totalSeconds && totalSeconds > 0
      ? Math.min(100, Math.max(0, ((totalSeconds - remaining) / totalSeconds) * 100))
      : null;
  const left = formatCountdown(remaining);
  const wakeAt = new Date(until).toLocaleTimeString('en-US', { hour12: false });

  return (
    <div className={compact ? 'space-y-0.5' : 'space-y-1'} data-testid="sleep-countdown">
      <div className="flex items-center gap-1.5">
        <Hourglass
          className={`${compact ? 'h-3 w-3' : 'h-3.5 w-3.5'} shrink-0 text-amber-600 dark:text-amber-400`}
        />
        <span
          className={`${compact ? 'text-[11px]' : 'text-sm'} font-semibold tabular-nums text-amber-700 dark:text-amber-300`}
        >
          {left}
        </span>
        <span className={`${compact ? 'text-[10px]' : 'text-xs'} text-muted-foreground`}>left</span>
        {!compact && totalSeconds != null && (
          <span className="ml-auto text-xs text-muted-foreground tabular-nums">
            of {formatCountdown(totalSeconds)}
          </span>
        )}
      </div>
      <div
        className={`${compact ? 'h-1' : 'h-1.5'} rounded-full bg-amber-100 dark:bg-amber-950 overflow-hidden`}
        role="progressbar"
        aria-label="Sleep progress"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={pct == null ? undefined : Math.round(pct)}
        aria-valuetext={`${left} left`}
      >
        <div
          className="h-full rounded-full bg-amber-500 transition-[width] duration-1000 ease-linear"
          style={{ width: `${pct ?? 0}%` }}
        />
      </div>
      {!compact && <div className="text-[11px] text-muted-foreground">Wakes up at {wakeAt}</div>}
    </div>
  );
}
