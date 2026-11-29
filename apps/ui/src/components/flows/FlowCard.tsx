// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * One flow as a library card.
 *
 * A table row answers "which flows exist"; a card answers "is this the flow I
 * want, and can I start it". So the description gets real room, the tags are
 * visible rather than only filterable, and the primary action is Run - with
 * editing and deleting demoted to the row menu, where a browsing audience
 * expects them.
 */
import { useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { Pin, PinOff, Play } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { StatusBadge } from '@/components/StatusBadge';
import { TagList } from '@/components/TagBadge';
import { GitSyncBadge } from '@/components/git/GitSyncBadge';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import type { Flow } from '@/api/contract';
import { formatTimeAgo } from '@/lib/formatters';
import { runStatusVariant } from '@/lib/runStatus';
import { CrudActions, SharedBadge } from '@/lib/table-cells';
import { flowVersionLabel, hasRunForm } from '@/lib/flowListView';

/**
 * Whether an element's content overflows its box - for a `line-clamp` block,
 * whether the clamp is actually hiding anything.
 *
 * Measured whenever the element mounts, on every resize of it (a card narrows
 * when the grid reflows), and once fonts have loaded, since a fallback font
 * wraps differently from the real one. The ref is a callback rather than a
 * ref object because the answer changes the tree around the element: the
 * caller wraps it in a tooltip once it is clamped, which remounts it, and the
 * observer has to follow the new node rather than watch the detached one
 * shrink to nothing and report "fits".
 */
function useIsClamped<T extends HTMLElement>(text: string) {
  const [el, setEl] = useState<T | null>(null);
  const [clamped, setClamped] = useState(false);

  useEffect(() => {
    if (!el) return;

    const measure = () => {
      if (!el.isConnected) return;
      setClamped(el.scrollHeight > el.clientHeight + 1);
    };
    measure();

    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(el);
    window.addEventListener('resize', measure);
    // `document.fonts` is missing in some test DOMs, hence the guard.
    document.fonts?.ready.then(measure).catch(() => undefined);

    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, [el, text]);

  return { ref: setEl, clamped };
}

/** A card's flow, its pin state, and the actions the list wires into it. */
export interface FlowCardProps {
  flow: Flow;
  pinned: boolean;
  onTogglePin: () => void;
  /** True while this card's pin is being written, so the button can wait. */
  pinPending?: boolean;
  onDuplicate?: () => void;
  onEdit?: () => void;
  onDelete?: () => void;
  duplicating?: boolean;
  deleting?: boolean;
  /** Null when this instance has no shared organization to switch to. */
  onSharedBadgeClick: (() => void) | null;
}

/** One flow, drawn for browsing rather than for administering. */
export function FlowCard({
  flow,
  pinned,
  onTogglePin,
  pinPending = false,
  onDuplicate,
  onEdit,
  onDelete,
  duplicating = false,
  deleting = false,
  onSharedBadgeClick,
}: FlowCardProps) {
  const navigate = useNavigate();
  // Runs execute committed versions, so a flow that has never been committed
  // has nothing to start yet - say that rather than failing on the run form.
  // A flow whose Manual trigger is turned off is not hand-startable either; the
  // API refuses it, so the button says so instead of walking into a 409.
  const manualRunsEnabled = flow.manual_runs_enabled ?? true;
  const runnable = flow.committed_version != null && manualRunsEnabled;
  const description = flow.description || '';
  const { ref: descriptionRef, clamped } = useIsClamped<HTMLParagraphElement>(description);

  const descriptionText = (
    <p ref={descriptionRef} className="line-clamp-2 text-sm text-muted-foreground">
      {description || 'No description'}
    </p>
  );

  return (
    <Card className="flex h-full flex-col">
      <CardContent className="flex flex-1 flex-col gap-3 p-4">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0 space-y-1">
            <Link
              to={`/flows/${flow.id}`}
              className="block truncate font-medium text-foreground hover:text-primary hover:underline"
              title={flow.name}
            >
              {flow.name}
            </Link>
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-xs text-muted-foreground">{flowVersionLabel(flow)}</span>
              {flow.has_draft_changes && (
                <span className="text-xs font-medium text-warning">uncommitted</span>
              )}
              {hasRunForm(flow) && (
                <span className="rounded-md bg-muted px-1.5 py-0.5 text-[0.68rem] font-medium text-muted-foreground">
                  Form
                </span>
              )}
              {flow.shared && <SharedBadge onClick={onSharedBadgeClick} />}
              <GitSyncBadge git={flow.git} />
            </div>
          </div>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                variant="ghost"
                size="sm"
                className="h-7 w-7 shrink-0 p-0"
                aria-label={pinned ? `Unpin ${flow.name}` : `Pin ${flow.name}`}
                aria-pressed={pinned}
                disabled={pinPending}
                onClick={onTogglePin}
              >
                {pinned ? (
                  <PinOff className="h-4 w-4 text-muted-foreground" />
                ) : (
                  <Pin className="h-4 w-4 text-muted-foreground" />
                )}
              </Button>
            </TooltipTrigger>
            <TooltipContent>{pinned ? 'Unpin from the top' : 'Pin to the top'}</TooltipContent>
          </Tooltip>
        </div>

        {clamped ? (
          <Tooltip>
            <TooltipTrigger asChild>
              {/* Focusable so a keyboard user can open the tooltip, but a
                  plain span rather than a button - the card's name link is
                  the card's action, and this is only "read the rest". */}
              <span tabIndex={0} className="block rounded-sm outline-none focus-visible:ring-1">
                {descriptionText}
              </span>
            </TooltipTrigger>
            <TooltipContent className="max-w-sm break-words whitespace-pre-wrap">
              {description}
            </TooltipContent>
          </Tooltip>
        ) : (
          descriptionText
        )}

        {Object.keys(flow.tags ?? {}).length > 0 && (
          <TagList tags={flow.tags ?? {}} maxVisible={3} />
        )}

        <div className="mt-auto flex items-end justify-between gap-2 border-t pt-3">
          <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
            <span>
              {flow.step_count} {flow.step_count === 1 ? 'step' : 'steps'}
            </span>
            {flow.schedule_count > 0 && (
              <span>
                {flow.schedule_count} {flow.schedule_count === 1 ? 'schedule' : 'schedules'}
              </span>
            )}
            {flow.last_run_status ? (
              <Link
                to={`/runs/${flow.last_run_id}`}
                className="inline-flex items-center gap-1.5 hover:underline"
              >
                <StatusBadge status={runStatusVariant(flow.last_run_status)} showDot>
                  {flow.last_run_status.toLowerCase().replace('_', ' ')}
                </StatusBadge>
                <span>{formatTimeAgo(flow.last_run_at)}</span>
              </Link>
            ) : (
              <span>never run</span>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-1">
            {/* A shared flow runs here as this organization's own run; copying it
                into this organization is the ⋯ menu's Duplicate. */}
            <Tooltip>
              <TooltipTrigger asChild>
                {/* A disabled button fires no events, so the tooltip hangs off
                    a wrapper instead. The wrapper takes the tab stop the
                    disabled button gives up, so the reason it cannot run is
                    reachable by keyboard and not only on hover. */}
                <span className="inline-flex" tabIndex={runnable ? undefined : 0}>
                  <Button
                    size="sm"
                    className="h-8 gap-1.5"
                    disabled={!runnable}
                    onClick={() => navigate(`/runs/new?flowId=${flow.id}`)}
                  >
                    <Play className="h-3.5 w-3.5" />
                    Run
                  </Button>
                </span>
              </TooltipTrigger>
              <TooltipContent>
                {runnable
                  ? 'Start a run of this flow'
                  : !manualRunsEnabled
                    ? 'Manual runs are turned off — a schedule, webhook or parent flow starts this one'
                    : 'Commit a version before running'}
              </TooltipContent>
            </Tooltip>
            <CrudActions
              onEdit={onEdit}
              onDuplicate={onDuplicate}
              onDelete={onDelete}
              duplicating={duplicating}
              deleting={deleting}
            />
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
