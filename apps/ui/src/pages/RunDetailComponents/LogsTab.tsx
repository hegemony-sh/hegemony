// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * LogsTab - Tab content showing live step output in a dedicated terminal view.
 *
 * Renders the UnifiedTerminal component with output streamed from any step
 * that emits output events (attrs.milestone === 'output'), lifted from the
 * parent RunDetail page (via useRunEventStream).
 */
import { useMemo } from 'react';
import { UnifiedTerminal } from '../../components/UnifiedTerminal';
import type { StepInfo } from '../../components/UnifiedTerminal';
import { useRunEventHistory } from '../../lib/useRunEventHistory';
import { runEventToTerminalLines, spliceTerminalHistory } from '../../lib/terminalLines';
import type { TerminalLine } from '../../lib/terminalLines';

/**
 * How far back to page when the live buffer has dropped output. Generous
 * enough to cover any log a person will actually read through, bounded so a
 * runaway producer cannot walk the whole run into memory.
 */
const MAX_HISTORY_EVENTS = 20000;

export interface LogsTabProps {
  lines: TerminalLine[];
  steps: StepInfo[];
  connected: boolean;
  completed: boolean;
  /** Stream failure surfaced by useRunEventStream (e.g. ticket/connect errors) */
  error?: string;
  runId?: string;
  /** The live buffer dropped output, so the history below it must be paged in */
  linesTrimmed?: boolean;
}

export function LogsTab({
  lines,
  steps,
  connected,
  completed,
  error,
  runId,
  linesTrimmed = false,
}: LogsTabProps) {
  // Same shape as the Events tab: a live window plus the REST history behind
  // it. Nothing is fetched until the buffer has actually dropped something —
  // until then the stream's own replay is the whole history.
  const { history, truncated } = useRunEventHistory({
    runId,
    output: 'only',
    direction: 'backward',
    beforeSeq: linesTrimmed && lines.length > 0 ? lines[0].seq : undefined,
    maxEvents: MAX_HISTORY_EVENTS,
  });

  // Converted once per history change, not once per arriving line.
  const historyLines = useMemo(() => history.flatMap(runEventToTerminalLines), [history]);
  const allLines = useMemo(() => spliceTerminalHistory(historyLines, lines), [historyLines, lines]);

  if (allLines.length === 0) {
    return (
      <div className="flex items-center justify-center h-64 text-muted-foreground">
        <div className="text-center">
          <p className="text-lg font-medium">{error ? 'Output Stream Error' : 'No Output'}</p>
          <p className={`text-sm mt-1 ${error ? 'text-destructive' : ''}`}>
            {error
              ? error
              : connected
                ? 'Waiting for output…'
                : completed
                  ? 'No output was produced during this run.'
                  : 'Output will appear here when a step that produces output runs.'}
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="min-h-[360px] lg:min-h-[520px]">
      <UnifiedTerminal
        lines={allLines}
        steps={steps}
        connected={connected}
        completed={completed}
        error={error}
        truncated={truncated}
        singleStep={steps.length <= 1}
      />
    </div>
  );
}
