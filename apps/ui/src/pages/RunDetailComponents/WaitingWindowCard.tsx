// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * WaitingWindowCard - banner shown while a run waits for its maintenance window.
 *
 * Shows the window (in its own time zone and in the viewer's), a countdown to
 * its start and the node's message, with two actions: move the window, or
 * start the run now. Cancelling stays in the run header.
 */
import { useEffect, useState } from 'react';
import { CalendarClock } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import type { RunMaintenanceWindow } from '@/api/contract';
import {
  TimeWindowInput,
  timeWindowProblem,
  type TimeWindowValue,
} from '@/components/TimeWindowInput';
import {
  formatWindowTime as formatIn,
  viewerTimeZone,
  windowCountdown as countdown,
} from '@/lib/maintenanceWindow';

/** A window the run waits for, as the API reports it (`RunDetail.maintenance_windows`). */
export type WaitingWindowInfo = RunMaintenanceWindow;

export interface WaitingWindowCardProps {
  window: WaitingWindowInfo;
  /** True while other branches of the run still work (the run is not WAITING_WINDOW). */
  othersWorking: boolean;
  busy: 'move' | 'start' | null;
  onMove: (window: TimeWindowValue) => Promise<void>;
  onStartNow: () => Promise<void>;
}

export function WaitingWindowCard({
  window,
  othersWorking,
  busy,
  onMove,
  onStartNow,
}: WaitingWindowCardProps) {
  const [, setTick] = useState(0);
  const [moveOpen, setMoveOpen] = useState(false);
  const [startOpen, setStartOpen] = useState(false);
  const [draft, setDraft] = useState<Partial<TimeWindowValue> | null>(null);
  const [moveError, setMoveError] = useState<string | null>(null);

  useEffect(() => {
    const id = globalThis.setInterval(() => setTick((t) => t + 1), 30_000);
    return () => globalThis.clearInterval(id);
  }, []);

  const viewerZone = viewerTimeZone();
  const sameZone = viewerZone === window.timezone;
  const opensIn = countdown(window.start);

  const openMove = () => {
    // The stored instants: the input shows them in the window's zone.
    setDraft({ start: window.start, end: window.end, timezone: window.timezone });
    setMoveError(null);
    setMoveOpen(true);
  };

  const submitMove = async () => {
    const problem = timeWindowProblem(draft);
    if (problem || !draft) {
      setMoveError(problem);
      return;
    }
    try {
      await onMove(draft as TimeWindowValue);
      setMoveOpen(false);
    } catch (err) {
      setMoveError(err instanceof Error ? err.message : 'Failed to move the window');
    }
  };

  return (
    <Card className="border-info/50 bg-info/10">
      <CardContent className="pt-4 pb-4">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-start gap-3 min-w-0">
            <CalendarClock className="h-5 w-5 text-info mt-0.5 shrink-0" />
            <div className="min-w-0">
              <p className="font-medium text-foreground">
                {window.start_now
                  ? 'Starting before the maintenance window'
                  : 'Waiting for maintenance window'}
              </p>
              <p className="text-sm text-foreground">
                {formatIn(window.start, window.timezone)} to {formatIn(window.end, window.timezone)}{' '}
                <span className="text-muted-foreground">({window.timezone})</span>
              </p>
              {!sameZone && (
                <p className="text-xs text-muted-foreground">
                  Your time: {formatIn(window.start)} to {formatIn(window.end)}
                </p>
              )}
              {window.message && (
                <p className="text-sm text-muted-foreground whitespace-pre-wrap break-words">
                  {window.message}
                </p>
              )}
              <p className="text-xs text-muted-foreground">
                {othersWorking
                  ? 'This branch continues when the window opens. Other branches of the run keep working meanwhile.'
                  : 'The run continues when the window opens. It holds no slot of the flow\u2019s run limit while it waits.'}
              </p>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            {opensIn && <span className="text-sm text-muted-foreground">{opensIn}</span>}
            <Button
              variant="outline"
              size="sm"
              onClick={openMove}
              disabled={busy !== null || window.start_now}
            >
              {busy === 'move' ? 'Moving...' : 'Move window'}
            </Button>
            <Button
              size="sm"
              onClick={() => setStartOpen(true)}
              disabled={busy !== null || window.start_now}
            >
              {busy === 'start' || window.start_now ? 'Starting...' : 'Start now'}
            </Button>
          </div>
        </div>
      </CardContent>

      <Dialog open={moveOpen} onOpenChange={setMoveOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Move maintenance window</DialogTitle>
            <DialogDescription>
              The run keeps waiting, now for the new window. If the new window has already started,
              the run continues at once.
            </DialogDescription>
          </DialogHeader>
          <TimeWindowInput
            idPrefix="move-window"
            value={draft}
            onChange={(next) => {
              setDraft(next);
              setMoveError(null);
            }}
            disabled={busy === 'move'}
          />
          {moveError && <p className="text-sm text-destructive">{moveError}</p>}
          <DialogFooter>
            <Button variant="outline" onClick={() => setMoveOpen(false)} disabled={busy === 'move'}>
              Cancel
            </Button>
            <Button onClick={() => void submitMove()} disabled={busy === 'move'}>
              {busy === 'move' ? 'Moving...' : 'Move window'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <ConfirmDialog
        open={startOpen}
        onOpenChange={setStartOpen}
        title="Start the run now?"
        description="The run stops waiting for its maintenance window and continues right away, outside the planned window."
        confirmLabel="Start now"
        variant="destructive"
        loading={busy === 'start'}
        onConfirm={onStartNow}
      />
    </Card>
  );
}
