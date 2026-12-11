// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * PausedCard - Compact banner shown while the run is paused
 * Shows the pause-step message (when the pause came from a control.pause node)
 * and an inline Resume button. In step mode it names the step that runs next
 * and offers Next step (a resume) and Continue to end.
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
  /** Set while the run is in step mode: the resume runs one step. */
  stepMode?: {
    /** The step the run paused before, when the pause was step mode's own */
    nextStepName: string | null;
    continuing: boolean;
    /** Turn step mode off and resume; absent without run:debug */
    onContinue?: () => void;
  };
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
  stepMode,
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
              <p className="font-medium text-foreground">
                {stepMode ? 'Run paused (step mode)' : 'Run paused'}
              </p>
              <p className="text-sm text-muted-foreground whitespace-pre-wrap break-words">
                {stepMode?.nextStepName
                  ? `Next step: ${stepMode.nextStepName}`
                  : message || 'Waiting for a user to resume the run.'}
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
            {stepMode ? (
              <>
                {stepMode.onContinue && (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={stepMode.onContinue}
                    disabled={resuming || stepMode.continuing}
                  >
                    {stepMode.continuing ? 'Continuing...' : 'Continue to end'}
                  </Button>
                )}
                <Button size="sm" onClick={onResume} disabled={resuming || stepMode.continuing}>
                  {resuming ? 'Starting step...' : 'Next step'}
                </Button>
              </>
            ) : (
              <Button
                aria-label="Resume paused run"
                onClick={onResume}
                disabled={resuming}
                size="sm"
              >
                {resuming ? 'Resuming...' : 'Resume'}
              </Button>
            )}
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
