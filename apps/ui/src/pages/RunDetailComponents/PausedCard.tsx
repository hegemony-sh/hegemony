// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * PausedCard - Compact banner shown while the run is paused
 * Shows the pause-step message (when the pause came from a control.pause node)
 * and an inline Resume button.
 */
import { useEffect, useState } from 'react';
import { PauseCircle } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { serverNow } from '@/lib/serverClock';

export interface PausedCardProps {
  /** Pause-step message, or null for a user-initiated pause */
  message: string | null;
  /** Optional pause-step timeout (seconds) */
  timeoutSeconds: number | null;
  /** When the pause began (pause step start / run paused_at), ISO timestamp */
  pausedAt: string | null;
  resuming: boolean;
  onResume: () => void;
}

// Calculate remaining time until the pause step times out
function getRemainingTimeout(
  pausedAt: string | null,
  timeoutSeconds: number | null,
): { label: string; seconds: number } | null {
  if (!timeoutSeconds || !pausedAt) return null;

  const startedAt = new Date(pausedAt).getTime();
  const expiresAt = startedAt + timeoutSeconds * 1000;
  const remaining = Math.floor((expiresAt - serverNow()) / 1000);

  if (remaining <= 0) return { label: 'Expired', seconds: 0 };
  if (remaining < 60) return { label: `${remaining}s`, seconds: remaining };
  if (remaining < 3600) return { label: `${Math.floor(remaining / 60)}m`, seconds: remaining };
  return {
    label: `${Math.floor(remaining / 3600)}h ${Math.floor((remaining % 3600) / 60)}m`,
    seconds: remaining,
  };
}

export function PausedCard({
  message,
  timeoutSeconds,
  pausedAt,
  resuming,
  onResume,
}: PausedCardProps) {
  const [, setTick] = useState(0);

  useEffect(() => {
    if (!timeoutSeconds || !pausedAt) return;

    const intervalId = window.setInterval(() => {
      setTick((tick) => tick + 1);
    }, 1000);

    return () => window.clearInterval(intervalId);
  }, [pausedAt, timeoutSeconds]);

  const remaining = getRemainingTimeout(pausedAt, timeoutSeconds);
  const isUrgent = remaining !== null && remaining.seconds < 10 * 60;

  return (
    <Card className="border-primary/50 bg-primary/10">
      <CardContent className="pt-4 pb-4">
        <div className="flex items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <PauseCircle className="h-5 w-5 text-primary" />
            <div>
              <p className="font-medium text-foreground">Run paused</p>
              <p className="text-sm text-muted-foreground whitespace-pre-wrap break-words">
                {message || 'Waiting for a user to resume the run.'}
              </p>
            </div>
          </div>
          <div className="flex items-center gap-3">
            {remaining && (
              <span
                className={`text-sm ${isUrgent ? 'text-destructive font-medium' : 'text-muted-foreground'}`}
              >
                ⏱️ {remaining.label}
              </span>
            )}
            <Button aria-label="Resume paused run" onClick={onResume} disabled={resuming} size="sm">
              {resuming ? 'Resuming...' : 'Resume'}
            </Button>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
