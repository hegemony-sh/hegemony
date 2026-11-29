// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * EventsTab - Tab content showing run events
 *
 * Framed like the Logs terminal, and for the same reason: the tab pages in a
 * run's whole milestone history, which on a long run is far more than a
 * screenful. It scrolls within its own bounds rather than growing the page,
 * follows the newest event until the reader scrolls away, and copies
 * everything it holds.
 */
import { useCallback, useEffect, useMemo, useRef } from 'react';
import {
  Play,
  CheckCircle,
  AlertCircle,
  FileText,
  Bell,
  BarChart3,
  Check,
  ChevronDown,
  Circle,
  Copy,
  Loader2,
  ArrowRight,
  Shield,
  ShieldAlert,
  ShieldCheck,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { formatTime } from '../../lib/formatters';
import { getStatusIcon } from '../../lib/status-utils';
import { useCopyToClipboard } from '../../lib/useCopyToClipboard';
import { useTailFollow } from '../../lib/useTailFollow';
import type { RunEvent } from '../../api/contract';
import {
  HostKeyChangeActions,
  refusedHostKeyFromAttrs,
} from '../../components/ssh-host-keys/HostKeyChangeActions';
import { EgressEventRow } from './EgressReportView';
import type { EventsTabProps } from './types';

/**
 * Get icon for event based on kind, message content, and milestone attrs
 */
function getSmartEventIcon(
  kind: string,
  message: string,
  attrs?: Record<string, unknown>,
): React.ReactNode {
  // Image-pull milestones get explicit icons: the in-place-updating progress
  // row spins, completion is a green check, CLI fallback is a soft warning.
  switch (attrs?.milestone) {
    case 'pull_progress':
      return <Loader2 className="h-4 w-4 text-blue-500 animate-spin" />;
    case 'pull_complete':
      return <CheckCircle className="h-4 w-4 text-green-500" />;
    case 'pull_fallback':
      return <AlertCircle className="h-4 w-4 text-amber-500" />;
    case 'egress_report':
      return <Shield className="h-4 w-4 text-blue-500" />;
    // The first and last lines of the run: how it started, how it ended.
    case 'run_started':
      return <Play className="h-4 w-4 text-blue-500" />;
    case 'run_finished':
      return getStatusIcon(typeof attrs?.status === 'string' ? attrs.status : '');
    // A host the step refused for its SSH host key: the reason its
    // connections failed, which the step's own error may not name.
    case 'host_key_refused':
      return <ShieldAlert className="h-4 w-4 text-red-500" />;
    // An exempt host whose changed key the step accepted, so it is never silent.
    case 'host_key_changed':
      return <ShieldCheck className="h-4 w-4 text-amber-500" />;
  }

  // Check message patterns for more specific icons
  const msgLower = message.toLowerCase();

  // Progress events with smart icons based on content
  if (kind === 'progress') {
    if (msgLower.includes('✓') || msgLower.includes('complete')) {
      return <CheckCircle className="h-4 w-4 text-green-500" />;
    }
    if (msgLower.includes('❌') || msgLower.includes('failed')) {
      return <AlertCircle className="h-4 w-4 text-red-500" />;
    }
    if (msgLower.includes('rebooting') || msgLower.includes('waiting')) {
      return <Loader2 className="h-4 w-4 text-amber-500 animate-spin" />;
    }
    // Default progress icon
    return <ArrowRight className="h-4 w-4 text-blue-500" />;
  }

  if (kind === 'stage_change') {
    if (msgLower.includes('started')) {
      return <Play className="h-4 w-4 text-blue-500" />;
    }
    if (msgLower.includes('completed')) {
      return <CheckCircle className="h-4 w-4 text-green-500" />;
    }
  }

  // Fallback to kind-based icons
  switch (kind) {
    case 'stage_change':
      return <Play className="h-4 w-4 text-blue-500" />;
    case 'log':
      return <FileText className="h-4 w-4 text-muted-foreground" />;
    case 'error':
      return <AlertCircle className="h-4 w-4 text-red-500" />;
    case 'metric':
      return <BarChart3 className="h-4 w-4 text-purple-500" />;
    case 'notification':
      return <Bell className="h-4 w-4 text-amber-500" />;
    default:
      return <Circle className="h-4 w-4 text-muted-foreground" />;
  }
}

export function EventsTab({ events: allEvents, backfilling = false, stepRuns }: EventsTabProps) {
  const listRef = useRef<HTMLDivElement>(null);
  const { following, handleScroll, resume } = useTailFollow(listRef);
  const { state: copyState, copy } = useCopyToClipboard();

  // Name lookups: prefer the event's own step RUN (iteration-suffixed names
  // stay stable per row) — a step_id map would rebind every historical row
  // to the latest iteration's name. step_id remains the fallback for events
  // without a step_run_id.
  const stepRunNameMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const sr of stepRuns ?? []) {
      map.set(sr.id, sr.name);
    }
    return map;
  }, [stepRuns]);
  const stepNameMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const sr of stepRuns ?? []) {
      map.set(sr.step_id, sr.name);
    }
    return map;
  }, [stepRuns]);

  const stepNameFor = useCallback(
    (event: RunEvent) =>
      (event.step_run_id ? stepRunNameMap.get(event.step_run_id) : undefined) ??
      (event.step_id ? stepNameMap.get(event.step_id) : undefined),
    [stepRunNameMap, stepNameMap],
  );

  // Copies every event the tab holds, in the shape the terminal copies in, so
  // a run pasted into a ticket reads the same whichever tab it came from.
  const handleCopy = useCallback(() => {
    const text = allEvents
      .map((event) => {
        const stepName = stepNameFor(event);
        return `${formatTime(event.ts)} ${stepName ? `[${stepName}] ` : ''}${event.message}`;
      })
      .join('\n');
    return copy(text);
  }, [allEvents, stepNameFor, copy]);

  // Follow the newest event while the reader has not scrolled away. The frame
  // is what makes this necessary: before it the page grew and the newest row
  // sat wherever the reader had scrolled to, but within a fixed height it
  // would arrive below the fold and never be seen on a running flow.
  useEffect(() => {
    const el = listRef.current;
    if (!el || !following || allEvents.length === 0) return;
    el.scrollTop = el.scrollHeight;
  }, [allEvents.length, following]);

  const jumpToBottom = useCallback(() => {
    resume();
    const el = listRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [resume]);

  return (
    <div className="flex flex-col border border-border rounded-lg overflow-hidden bg-background">
      {/* Toolbar, matching the terminal's: what is on screen at the left,
          actions at the right. */}
      <div className="flex flex-wrap items-center gap-2 px-3 py-2 bg-muted border-b border-border">
        <span className="text-xs text-muted-foreground">
          {allEvents.length} {allEvents.length === 1 ? 'event' : 'events'}
        </span>
        {/* Pinned here rather than sitting in the list, so catching up does
            not shift the rows being read. */}
        {backfilling && (
          <span className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
            <Loader2 className="h-3 w-3 animate-spin" />
            Loading earlier events…
          </span>
        )}
        <div className="ml-auto">
          <Button
            variant="ghost"
            size="sm"
            onClick={handleCopy}
            disabled={allEvents.length === 0}
            className="h-6 px-2 text-xs text-muted-foreground hover:text-foreground"
          >
            {copyState === 'copied' ? (
              <>
                <Check className="w-3 h-3 mr-1" />
                Copied!
              </>
            ) : copyState === 'error' ? (
              <>
                <Copy className="w-3 h-3 mr-1" />
                Copy failed
              </>
            ) : (
              <>
                <Copy className="w-3 h-3 mr-1" />
                Copy
              </>
            )}
          </Button>
        </div>
      </div>

      {/* Scrolls within the frame rather than growing the page. Focusable so
          it can be scrolled from the keyboard, and labelled so it is
          announced as a region rather than an unnamed div. */}
      <div
        ref={listRef}
        onScroll={handleScroll}
        tabIndex={0}
        role="group"
        aria-label="Run events"
        className="flex-1 overflow-y-auto p-3 min-h-[320px] max-h-[65vh] lg:min-h-[420px] lg:max-h-[80vh]"
      >
        {allEvents.length === 0 ? (
          <div className="empty-state">{backfilling ? 'Loading events...' : 'No events yet'}</div>
        ) : (
          <div className="events-list">
            {allEvents.map((event) => {
              const stepName = stepNameFor(event);
              const attrs = event.attrs as Record<string, unknown> | undefined;
              // The coalesced pull row updates in place: a stable key keeps the
              // DOM node from remounting as each newer event replaces the last.
              // A refused host whose presented key is known can be fixed from here.
              const refused =
                attrs?.milestone === 'host_key_refused' ? refusedHostKeyFromAttrs(attrs) : null;
              const pullStepKey = event.step_run_id || event.step_id;
              const rowKey =
                attrs?.milestone === 'pull_progress' && pullStepKey
                  ? `pull-progress-${pullStepKey}`
                  : event.id;
              return (
                <div key={rowKey} className={`event-item ${event.kind}`}>
                  <span className="event-icon">
                    {getSmartEventIcon(event.kind, event.message, attrs)}
                  </span>
                  <span className="event-time">{formatTime(event.ts)}</span>
                  {stepName && (
                    <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium bg-muted text-muted-foreground mr-1.5 shrink-0">
                      {stepName}
                    </span>
                  )}
                  {attrs && attrs.milestone === 'egress_report' ? (
                    <EgressEventRow attrs={attrs} message={event.message} />
                  ) : (
                    <span className="event-message">
                      {event.message}
                      {refused && (
                        <span className="mt-1 flex">
                          <HostKeyChangeActions refused={refused} hideDenied />
                        </span>
                      )}
                    </span>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {!following && (
        <div className="flex justify-end px-3 py-1 bg-muted border-t border-border">
          <Button
            variant="ghost"
            size="sm"
            onClick={jumpToBottom}
            className="h-6 px-2 text-xs text-muted-foreground hover:text-foreground"
          >
            <ChevronDown className="w-3 h-3 mr-1" />
            Jump to bottom
          </Button>
        </div>
      )}
    </div>
  );
}
