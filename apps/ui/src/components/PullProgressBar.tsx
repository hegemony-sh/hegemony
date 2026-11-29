// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * PullProgressBar — determinate progress bar for container image pulls.
 *
 * Driven by the pull_progress run events of a container.run step
 * (attrs.progress_pct / bytes / layers). pct === null renders an
 * indeterminate pulsing bar for the window where no layer totals are known
 * yet. The compact variant is sized for graph nodes (thin track + percent);
 * the full variant adds a bytes/layers caption for the step detail panel.
 */
import { formatBytes } from '../lib/formatters';

export interface PullProgressBarProps {
  /** Overall percent 0-100; null = indeterminate */
  pct: number | null;
  /** e.g. "Pulling python:3.12" — full variant only */
  label?: string;
  bytesCurrent?: number;
  bytesTotal?: number;
  layersComplete?: number;
  layersTotal?: number;
  /** 'downloading' | 'extracting' */
  phase?: string;
  /** Compact variant for graph nodes */
  compact?: boolean;
}

export function PullProgressBar({
  pct,
  label,
  bytesCurrent,
  bytesTotal,
  layersComplete,
  layersTotal,
  phase,
  compact = false,
}: PullProgressBarProps) {
  const clamped = pct == null ? null : Math.min(100, Math.max(0, pct));

  const captionParts: string[] = [];
  if (bytesTotal != null && bytesCurrent != null) {
    captionParts.push(`${formatBytes(bytesCurrent)} / ${formatBytes(bytesTotal)}`);
  }
  if (layersTotal != null) {
    captionParts.push(`${layersComplete ?? 0}/${layersTotal} layers`);
  }
  if (phase === 'extracting') {
    captionParts.push('extracting');
  }

  return (
    <div className={compact ? 'space-y-0.5' : 'space-y-1'}>
      {!compact && label && <div className="text-xs text-muted-foreground truncate">{label}</div>}
      <div className="flex items-center gap-1.5">
        <div
          className="h-1.5 flex-1 rounded-full bg-muted overflow-hidden"
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={clamped ?? undefined}
          aria-label={label ?? 'Image pull progress'}
        >
          {clamped == null ? (
            <div className="h-full w-1/3 rounded-full bg-primary animate-pulse" />
          ) : (
            <div
              className="h-full rounded-full bg-primary transition-[width] duration-500"
              style={{ width: `${clamped}%` }}
            />
          )}
        </div>
        <span
          className={`${compact ? 'text-[10px]' : 'text-xs'} text-muted-foreground tabular-nums shrink-0`}
        >
          {clamped == null ? '…' : `${Math.round(clamped)}%`}
        </span>
      </div>
      {!compact && captionParts.length > 0 && (
        <div className="text-[10px] text-muted-foreground">{captionParts.join(' · ')}</div>
      )}
    </div>
  );
}
