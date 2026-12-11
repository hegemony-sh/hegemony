// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * UnifiedTerminal — Merged chronological terminal for container handler output.
 *
 * Shows live-streamed stdout/stderr from one or more container steps in a
 * single monospace terminal view with:
 * - Per-step toggle badges (colored, click to show/hide)
 * - Per-step device dropdowns (filter a multi-device step to specific devices)
 * - Run-wide device filter (filter per device across all steps)
 * - stdout/stderr stream toggle checkboxes
 * - ANSI colors in the output (copied as plain text)
 * - Copy visible output to clipboard
 * - Auto-scroll with "Jump to bottom" button
 * - Indicator for output the live buffer dropped past its cap
 */
import { useState, useRef, useEffect, useCallback, useMemo, useId } from 'react';
import { useVirtualizer } from '@tanstack/react-virtual';
import { Copy, Check, ChevronDown, Clock, Filter, WrapText } from 'lucide-react';
import { useCopyToClipboard } from '../lib/useCopyToClipboard';
import { useTailFollow } from '../lib/useTailFollow';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import type { TerminalLine } from '../lib/useRunEventStream';
import { formatTime } from '../lib/formatters';
import { ansiClassName, parseAnsi, stripAnsi } from '../lib/ansi';

// Step colors — auto-assigned based on insertion order
const STEP_COLORS = [
  { bg: 'bg-blue-500', text: 'text-blue-400', label: 'text-blue-300' },
  { bg: 'bg-green-500', text: 'text-green-400', label: 'text-green-300' },
  { bg: 'bg-purple-500', text: 'text-purple-400', label: 'text-purple-300' },
  { bg: 'bg-amber-500', text: 'text-amber-400', label: 'text-amber-300' },
  { bg: 'bg-cyan-500', text: 'text-cyan-400', label: 'text-cyan-300' },
  { bg: 'bg-pink-500', text: 'text-pink-400', label: 'text-pink-300' },
  { bg: 'bg-orange-500', text: 'text-orange-400', label: 'text-orange-300' },
  { bg: 'bg-teal-500', text: 'text-teal-400', label: 'text-teal-300' },
];

/** One line of output with its ANSI colors applied and other escapes dropped. */
function AnsiText({ text }: { text: string }) {
  const segments = useMemo(() => parseAnsi(text), [text]);
  return (
    <>
      {segments.map((segment, i) => {
        const className = ansiClassName(segment.style);
        return className ? (
          <span key={i} className={className}>
            {segment.text}
          </span>
        ) : (
          segment.text
        );
      })}
    </>
  );
}

export interface StepInfo {
  /** Step-RUN id (one entry per StepRun, not per graph node). */
  stepRunId: string;
  name: string;
}

export interface UnifiedTerminalProps {
  lines: TerminalLine[];
  steps: StepInfo[];
  connected: boolean;
  completed: boolean;
  error?: string;
  /** If true, hide step toggle badges (single-step mode) */
  singleStep?: boolean;
  /** Show truncation indicator */
  truncated?: boolean;
}

export function UnifiedTerminal({
  lines,
  steps,
  connected,
  completed,
  error,
  singleStep = false,
  truncated = false,
}: UnifiedTerminalProps) {
  // Filter toggles
  const [enabledSteps, setEnabledSteps] = useState<Set<string>>(new Set());
  const [showStdout, setShowStdout] = useState(true);
  const [showStderr, setShowStderr] = useState(true);
  const [showTimestamps, setShowTimestamps] = useState(true);
  const [wrapLines, setWrapLines] = useState(true);
  // Device filters store the *hidden* names so devices that appear later in
  // the stream default to visible without any state reconciliation. The
  // run-wide set applies across steps; the per-step map refines one step.
  const [hiddenDevices, setHiddenDevices] = useState<Set<string>>(new Set());
  const [hiddenStepDevices, setHiddenStepDevices] = useState<Map<string, Set<string>>>(new Map());

  const { state: copyState, copy } = useCopyToClipboard();

  // Auto-scroll state
  const terminalRef = useRef<HTMLDivElement>(null);
  const {
    following: autoScroll,
    followingRef,
    handleScroll,
    resume: resumeFollowing,
  } = useTailFollow(terminalRef);
  const stdoutCheckboxId = useId();
  const stderrCheckboxId = useId();
  const showSingleStepLabel = singleStep && steps.length === 1;

  // Build step color map — stable ordering by first appearance
  const stepColorMap = useMemo(() => {
    const map = new Map<string, (typeof STEP_COLORS)[number]>();
    steps.forEach((s, i) => {
      map.set(s.stepRunId, STEP_COLORS[i % STEP_COLORS.length]);
    });
    return map;
  }, [steps]);

  // Step name lookup
  const stepNameMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const s of steps) {
      map.set(s.stepRunId, s.name);
    }
    return map;
  }, [steps]);

  // Devices observed in the stream, per step and run-wide, in first-appearance
  // order. Derived from lines (not run targeting) so the filters always match
  // exactly what the terminal can show.
  const { devicesByStep, allDevices } = useMemo(() => {
    const byStep = new Map<string, string[]>();
    const all: string[] = [];
    const seen = new Set<string>();
    for (const l of lines) {
      if (!l.deviceName) continue;
      const key = l.stepRunId || l.stepId;
      const list = byStep.get(key);
      if (!list) {
        byStep.set(key, [l.deviceName]);
      } else if (!list.includes(l.deviceName)) {
        list.push(l.deviceName);
      }
      if (!seen.has(l.deviceName)) {
        seen.add(l.deviceName);
        all.push(l.deviceName);
      }
    }
    return { devicesByStep: byStep, allDevices: all };
  }, [lines]);

  // Format ISO timestamp to HH:MM:SS.mmm (reuses shared formatTime)
  const formatTs = useCallback((ts: string) => {
    if (!ts) return '';
    try {
      return formatTime(ts);
    } catch {
      return '';
    }
  }, []);

  // Enable all steps by default when new steps appear
  useEffect(() => {
    const stepIds = new Set(steps.map((s) => s.stepRunId));
    setEnabledSteps((prev) => {
      const next = new Set(prev);
      let changed = false;
      for (const id of stepIds) {
        if (!next.has(id)) {
          next.add(id);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [steps]);

  // Filtered lines. Lines whose identity has no step chip (e.g. events
  // predating step_run_id enrichment fall back to the node id) cannot be
  // toggled, so they must stay visible instead of being filtered out. Device
  // filters apply only to device-labelled lines — output without a device
  // (container steps) stays governed by the step and stream toggles alone.
  const visibleLines = useMemo(() => {
    return lines.filter((l) => {
      const key = l.stepRunId || l.stepId;
      if (stepNameMap.has(key) && !enabledSteps.has(key)) return false;
      if (l.stream === 'stdout' && !showStdout) return false;
      if (l.stream === 'stderr' && !showStderr) return false;
      if (l.deviceName) {
        if (hiddenDevices.has(l.deviceName)) return false;
        if (hiddenStepDevices.get(key)?.has(l.deviceName)) return false;
      }
      return true;
    });
  }, [lines, enabledSteps, stepNameMap, showStdout, showStderr, hiddenDevices, hiddenStepDevices]);

  // Output exists but every line is hidden by step/stream/device filters —
  // "No output captured" would be wrong then.
  const allLinesFiltered = lines.length > 0 && visibleLines.length === 0;

  // One measured row per visible line. Line height varies once wrapping is
  // on, so estimateSize is only a first guess and measureElement corrects it.
  const rowVirtualizer = useVirtualizer({
    count: visibleLines.length,
    getScrollElement: () => terminalRef.current,
    estimateSize: () => 22,
    overscan: 30,
    // Measurements are cached by this key. The default is the array index,
    // which a filter toggle reassigns to a different line — the new line
    // would inherit the old one's measured height.
    getItemKey: (index) => {
      const line = visibleLines[index];
      return line ? `${line.seq}:${line.subIndex}` : index;
    },
  });

  // Only mounted rows get resize observations, so a setting that changes every
  // row's height has to invalidate the cache itself.
  useEffect(() => {
    rowVirtualizer.measure();
  }, [wrapLines, showTimestamps, rowVirtualizer]);

  // Auto-scroll on new lines. Driven by the virtualizer rather than
  // scrollHeight: until a new row mounts and reports its real height the
  // container's height is still an estimate, so scrollTop = scrollHeight
  // settles short of the newest line.
  //
  // The total size is a dependency, not just the line count. Measurements land
  // after the scroll that used their estimates, so each correction has to
  // re-aim at the end; and once the buffer is full the count stops changing
  // altogether — every new line drops one off the top — so the count alone
  // would stop following the tail exactly on the longest runs.
  //
  // followingRef, rather than the autoScroll state alone, decides: the ref is
  // current the moment the scroll handler runs, while the state it sets is a
  // render behind, and one stale render is enough to yank a reader who has
  // just scrolled up back down to the bottom.
  const totalSize = rowVirtualizer.getTotalSize();
  useEffect(() => {
    if (!autoScroll || !followingRef.current || visibleLines.length === 0) return;
    // Deferred out of the commit: moving the range makes the virtualizer flush
    // synchronously, and React cannot flush while it is still rendering. The
    // cleanup drops a pending scroll so a burst aims once, at its newest line.
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled) {
        rowVirtualizer.scrollToIndex(visibleLines.length - 1, { align: 'end' });
      }
    });
    return () => {
      cancelled = true;
    };
  }, [visibleLines.length, totalSize, autoScroll, followingRef, rowVirtualizer]);

  // Line label: step name, plus the emitting device for per-device output
  // (multi-device SSH steps carry attrs.device_name → TerminalLine.deviceName)
  const lineLabel = useCallback(
    (l: TerminalLine) => {
      const name = stepNameMap.get(l.stepRunId || l.stepId) || l.stepId;
      return l.deviceName ? `${name} @ ${l.deviceName}` : name;
    },
    [stepNameMap],
  );

  // Copy every line the terminal holds — including the ones virtualization
  // leaves unmounted, which is what makes this the read-everything path.
  const handleCopy = useCallback(() => {
    const text = visibleLines
      .map((l) => {
        const ts = showTimestamps && l.ts ? `${formatTs(l.ts)} ` : '';
        return `${ts}[${lineLabel(l)}] ${stripAnsi(l.text)}`;
      })
      .join('\n');
    return copy(text);
  }, [visibleLines, lineLabel, showTimestamps, formatTs, copy]);

  // Toggle step visibility
  const toggleStep = useCallback((stepId: string) => {
    setEnabledSteps((prev) => {
      const next = new Set(prev);
      if (next.has(stepId)) {
        next.delete(stepId);
      } else {
        next.add(stepId);
      }
      return next;
    });
  }, []);

  // Toggle a device run-wide
  const toggleDevice = useCallback((device: string) => {
    setHiddenDevices((prev) => {
      const next = new Set(prev);
      if (next.has(device)) {
        next.delete(device);
      } else {
        next.add(device);
      }
      return next;
    });
  }, []);

  // Toggle a device within one step
  const toggleStepDevice = useCallback((stepId: string, device: string) => {
    setHiddenStepDevices((prev) => {
      const next = new Map(prev);
      const hidden = new Set(next.get(stepId) ?? []);
      if (hidden.has(device)) {
        hidden.delete(device);
      } else {
        hidden.add(device);
      }
      if (hidden.size === 0) {
        next.delete(stepId);
      } else {
        next.set(stepId, hidden);
      }
      return next;
    });
  }, []);

  // Jump to bottom. Aimed at the last row rather than at scrollHeight for the
  // same reason autoscroll is: unmeasured rows make scrollHeight an estimate.
  const jumpToBottom = useCallback(() => {
    resumeFollowing();
    if (visibleLines.length > 0) {
      rowVirtualizer.scrollToIndex(visibleLines.length - 1, { align: 'end' });
    }
  }, [resumeFollowing, rowVirtualizer, visibleLines.length]);

  return (
    <div className="flex flex-col border border-border rounded-lg overflow-hidden bg-background">
      {/* Toolbar */}
      <div className="flex flex-wrap items-center gap-2 px-3 py-2 bg-muted border-b border-border">
        {/* Step badges */}
        {showSingleStepLabel && (
          <span className="inline-flex items-center gap-1.5 rounded-full border border-border bg-background px-2 py-0.5 text-xs font-medium text-foreground shadow-sm">
            <span className="h-2 w-2 rounded-full bg-primary" />
            {steps[0]?.name || 'Container'}
          </span>
        )}
        {!singleStep &&
          steps.map((step) => {
            const colors = stepColorMap.get(step.stepRunId);
            const isEnabled = enabledSteps.has(step.stepRunId);
            const stepDevices = devicesByStep.get(step.stepRunId) ?? [];
            const hiddenForStep = hiddenStepDevices.get(step.stepRunId);
            return (
              <span key={step.stepRunId} className="inline-flex items-center">
                <button
                  type="button"
                  onClick={() => toggleStep(step.stepRunId)}
                  className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-xs font-medium transition-opacity ${
                    isEnabled ? 'opacity-100' : 'opacity-40'
                  }`}
                >
                  <span className={`w-2 h-2 rounded-full ${colors?.bg || 'bg-gray-500'}`} />
                  <span className="text-foreground">{step.name}</span>
                </button>
                {/* Device refinement for multi-device steps — the badge still
                    toggles the whole step; the chevron filters its devices. */}
                {stepDevices.length > 1 && (
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <button
                        type="button"
                        aria-label={`Filter devices for ${step.name}`}
                        title={`Filter devices for ${step.name}`}
                        className={`-ml-0.5 rounded-full p-0.5 hover:text-foreground ${
                          hiddenForStep?.size ? 'text-foreground' : 'text-muted-foreground'
                        }`}
                      >
                        <ChevronDown className="w-3 h-3" />
                      </button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="start" className="min-w-[10rem]">
                      <DropdownMenuLabel className="text-xs">
                        Devices — {step.name}
                      </DropdownMenuLabel>
                      {stepDevices.map((device) => (
                        <DropdownMenuCheckboxItem
                          key={device}
                          className="text-xs"
                          checked={!hiddenForStep?.has(device)}
                          onCheckedChange={() => toggleStepDevice(step.stepRunId, device)}
                          onSelect={(e) => e.preventDefault()}
                        >
                          {device}
                        </DropdownMenuCheckboxItem>
                      ))}
                      {(hiddenForStep?.size ?? 0) > 0 && (
                        <>
                          <DropdownMenuSeparator />
                          <DropdownMenuItem
                            className="text-xs"
                            onSelect={() =>
                              setHiddenStepDevices((prev) => {
                                const next = new Map(prev);
                                next.delete(step.stepRunId);
                                return next;
                              })
                            }
                          >
                            Show all devices
                          </DropdownMenuItem>
                        </>
                      )}
                    </DropdownMenuContent>
                  </DropdownMenu>
                )}
              </span>
            );
          })}

        {/* Spacer */}
        {!singleStep && steps.length > 0 && <span className="w-px h-4 bg-border mx-1" />}

        {/* Stream toggles */}
        <label
          htmlFor={stdoutCheckboxId}
          className="inline-flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer"
        >
          <Checkbox
            id={stdoutCheckboxId}
            checked={showStdout}
            onCheckedChange={(v) => setShowStdout(v === true)}
            className="h-3.5 w-3.5"
          />
          stdout
        </label>
        <label
          htmlFor={stderrCheckboxId}
          className="inline-flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer"
        >
          <Checkbox
            id={stderrCheckboxId}
            checked={showStderr}
            onCheckedChange={(v) => setShowStderr(v === true)}
            className="h-3.5 w-3.5"
          />
          stderr
        </label>

        {/* Run-wide device filter — shown once output from ≥2 devices exists */}
        {allDevices.length > 1 && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                variant="ghost"
                size="sm"
                aria-label="Filter devices"
                className={`h-6 px-2 text-xs ${
                  hiddenDevices.size ? 'text-foreground' : 'text-muted-foreground'
                } hover:text-foreground`}
              >
                <Filter className="w-3 h-3 mr-1" />
                Devices
                {hiddenDevices.size > 0 &&
                  ` ${allDevices.filter((d) => !hiddenDevices.has(d)).length}/${allDevices.length}`}
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="min-w-[10rem]">
              <DropdownMenuLabel className="text-xs">Devices (all steps)</DropdownMenuLabel>
              {allDevices.map((device) => (
                <DropdownMenuCheckboxItem
                  key={device}
                  className="text-xs"
                  checked={!hiddenDevices.has(device)}
                  onCheckedChange={() => toggleDevice(device)}
                  onSelect={(e) => e.preventDefault()}
                >
                  {device}
                </DropdownMenuCheckboxItem>
              ))}
              {hiddenDevices.size > 0 && (
                <>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem
                    className="text-xs"
                    onSelect={() => setHiddenDevices(new Set())}
                  >
                    Show all devices
                  </DropdownMenuItem>
                </>
              )}
            </DropdownMenuContent>
          </DropdownMenu>
        )}

        {/* Timestamp toggle */}
        <Button
          variant="ghost"
          size="sm"
          onClick={() => setShowTimestamps((v) => !v)}
          className={`h-6 px-2 text-xs ${showTimestamps ? 'text-foreground' : 'text-muted-foreground'} hover:text-foreground`}
          title={showTimestamps ? 'Hide timestamps' : 'Show timestamps'}
        >
          <Clock className="w-3 h-3 mr-1" />
          Time
        </Button>

        {/* Line wrap toggle */}
        <Button
          variant="ghost"
          size="sm"
          onClick={() => setWrapLines((v) => !v)}
          aria-pressed={wrapLines}
          className={`h-6 px-2 text-xs ${wrapLines ? 'text-foreground' : 'text-muted-foreground'} hover:text-foreground`}
          title={wrapLines ? 'Disable line wrapping' : 'Enable line wrapping'}
        >
          <WrapText className="w-3 h-3 mr-1" />
          Wrap
        </Button>

        {/* Copy */}
        <div className="ml-auto">
          <Button
            variant="ghost"
            size="sm"
            onClick={handleCopy}
            disabled={visibleLines.length === 0}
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

        {/* Connection indicator */}
        {connected && (
          <span className="w-2 h-2 rounded-full bg-green-500 animate-pulse" title="Connected" />
        )}
        {!connected && !completed && !error && (
          <span className="w-2 h-2 rounded-full bg-yellow-500" title="Reconnecting…" />
        )}
      </div>

      {/* Notices sit *outside* the scroll container. Inside it they would
          offset the virtual list from the scroll origin, which the
          virtualizer measures ranges against — and pinning them keeps a
          truncation notice visible instead of scrolling away from it. */}
      {truncated && (
        <div className="px-3 pt-2 text-xs text-muted-foreground italic">
          [earlier output truncated]
        </div>
      )}
      {error && <div className="px-3 pt-2 text-sm text-destructive">{error}</div>}

      {/* Terminal body. Focusable so the log can be scrolled from the
          keyboard; off-screen rows are not mounted, so the copy button above
          is the read-everything path for assistive technology. */}
      <div
        ref={terminalRef}
        onScroll={handleScroll}
        tabIndex={0}
        role="group"
        aria-label="Step output"
        className="flex-1 overflow-y-auto overflow-x-auto p-3 font-mono text-sm leading-relaxed min-h-[320px] max-h-[65vh] lg:min-h-[420px] lg:max-h-[80vh]"
      >
        {/* Empty state */}
        {visibleLines.length === 0 && !error && (
          <div className="text-sm text-muted-foreground italic">
            {allLinesFiltered
              ? 'No output matches the selected filters.'
              : connected
                ? 'Waiting for output…'
                : completed
                  ? 'No output captured.'
                  : 'Connecting…'}
          </div>
        )}

        {/* Output lines. Only the visible slice is mounted: a long run holds
            tens of thousands of lines, and one DOM node each made scrolling
            and every filter toggle crawl. Heights are measured rather than
            assumed, since wrapped lines are not uniform. */}
        <div style={{ height: `${rowVirtualizer.getTotalSize()}px` }} className="relative w-full">
          {rowVirtualizer.getVirtualItems().map((virtualRow) => {
            const line = visibleLines[virtualRow.index];
            // A filter toggle can shrink visibleLines while the virtualizer
            // still holds items for the longer list.
            if (!line) return null;
            const colors = stepColorMap.get(line.stepRunId || line.stepId);
            const isStderr = line.stream === 'stderr';

            return (
              <div
                key={`${line.seq}-${line.subIndex}`}
                data-index={virtualRow.index}
                ref={rowVirtualizer.measureElement}
                className={`absolute left-0 top-0 ${
                  wrapLines
                    ? 'w-full whitespace-pre-wrap break-all'
                    : // w-max + min-w-full lets the line overflow horizontally
                      // (scrollbar on the terminal body) while stderr
                      // backgrounds still span the full scrolled width.
                      'w-max min-w-full whitespace-pre'
                } ${isStderr ? 'text-destructive bg-destructive/10' : 'text-foreground'}`}
                style={{ transform: `translateY(${virtualRow.start}px)` }}
              >
                {showTimestamps && line.ts && (
                  <span className="text-muted-foreground mr-2 select-none text-xs">
                    {formatTs(line.ts)}
                  </span>
                )}
                <span className={`${colors?.label || 'text-muted-foreground'} mr-2 select-none`}>
                  [{lineLabel(line)}]
                </span>
                <AnsiText text={line.text} />
              </div>
            );
          })}
        </div>
      </div>

      {/* Jump to bottom */}
      {!autoScroll && (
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
