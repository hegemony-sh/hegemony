// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RunsInsideSummary - the "Runs inside" cell of a top-level run in the grouped
 * Runs list.
 *
 * A small bar split by how the runs below it stand, a line such as
 * "16 child runs · all succeeded", and, when it applies, where a failure
 * started ("Failed in tls/deploy/linux-ansible › Verify served fingerprint")
 * or what waits for an approval. Says all of that without opening the group,
 * from the summary the list already carries (`RunListItem.descendants`).
 * A run waiting for its maintenance window shows the window on hover (or
 * keyboard focus): start, end, the viewer's own times, and a countdown.
 */

import type { RunDescendantSummary, RunMaintenanceWindow } from '@/api/contract';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { MaintenanceWindowDetails as WindowDetails } from './MaintenanceWindowDetails';
import { describeDescendants, type DescendantTone } from '@/lib/runTree';
import { cn } from '@/lib/utils';

const TONE_CLASSES: Record<DescendantTone, string> = {
  success: 'bg-success',
  failed: 'bg-destructive',
  running: 'bg-info',
  waiting: 'bg-warning',
  other: 'bg-muted-foreground/60',
};

const TONE_LABELS: Record<DescendantTone, string> = {
  success: 'succeeded',
  failed: 'failed',
  running: 'running',
  waiting: 'waiting',
  other: 'other',
};

export function RunsInsideSummary({
  summary,
  runStatus,
  maintenanceWindow,
}: {
  summary: RunDescendantSummary | null | undefined;
  runStatus: string;
  /** The window a waiting run waits for (`RunListItem.maintenance_window`). */
  maintenanceWindow?: RunMaintenanceWindow | null;
}) {
  const view = describeDescendants(summary, runStatus, Boolean(maintenanceWindow));
  return (
    <div className="flex min-w-0 flex-col gap-1">
      {view.total > 0 ? (
        <div className="flex items-center gap-2">
          {/* Decorative: the text beside it says the same in words. */}
          <span
            aria-hidden="true"
            className="flex h-1.5 w-12 shrink-0 gap-px overflow-hidden rounded-full bg-muted"
            title={view.segments
              .map((segment) => `${segment.count} ${TONE_LABELS[segment.tone]}`)
              .join(', ')}
          >
            {view.segments.map((segment) => (
              <span
                key={segment.tone}
                className={TONE_CLASSES[segment.tone]}
                style={{ flexGrow: segment.count, flexBasis: 0 }}
              />
            ))}
          </span>
          <span className="text-sm text-foreground/80">{view.text}</span>
        </div>
      ) : (
        <span className="text-sm text-muted-foreground">{view.text}</span>
      )}
      {view.notes.map((note) => {
        const className = cn(
          'text-xs',
          note.tone === 'failed' ? 'text-destructive' : 'text-warning',
        );
        if (note.window && maintenanceWindow) {
          return (
            <Tooltip key={note.tone}>
              <TooltipTrigger asChild>
                {/* A button: focusable and announced, and a click or tap
                    shows the details instead of opening the run. */}
                <button
                  type="button"
                  onClick={(event) => event.stopPropagation()}
                  aria-label={`${note.text}: show the window`}
                  className={cn(
                    className,
                    'w-fit cursor-help text-left underline decoration-dotted',
                  )}
                >
                  {note.text}
                </button>
              </TooltipTrigger>
              <TooltipContent>
                <WindowDetails window={maintenanceWindow} />
              </TooltipContent>
            </Tooltip>
          );
        }
        return (
          <span key={note.tone} className={className}>
            {note.text}
          </span>
        );
      })}
    </div>
  );
}
