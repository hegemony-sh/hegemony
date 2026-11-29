// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * StepDetailPanel - Side panel showing step run details when a node is selected
 *
 * Two tabs. Execution is what the run did: handler, timing, result, error,
 * live output, and the per-fire history of a multi-fire node. Configuration is
 * what the step was told to do, rendered by the flow editor's own node panel in
 * read-only mode against the run's graph snapshot - so a step that failed can
 * be read next to the settings that produced it without opening the flow.
 */
import { useState } from 'react';
import {
  X,
  Clock,
  Play,
  CheckCircle,
  XCircle,
  AlertTriangle,
  Ban,
  Loader2,
  ChevronDown,
  ChevronRight,
  History,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import type { StepRun } from '../../api/contract';
import { calculateDuration, formatTime } from '../../lib/formatters';
import { UnifiedTerminal } from '../../components/UnifiedTerminal';
import { PullProgressBar } from '../../components/PullProgressBar';
import { SleepCountdown } from '../../components/SleepCountdown';
import type { TerminalLine, PullProgressInfo } from '../../lib/useRunEventStream';
import { TagList } from '../../components/TagBadge';
import { NestedRunLinks } from './NestedRunLinks';
import { ResizableSidePanel } from '../FlowGraphEditor/ResizableSidePanel';
import { NodeEditorPanelBody } from '../FlowGraphEditor/NodeEditorPanel';
import type { NodeEditorPanelBodyProps } from '../FlowGraphEditor/NodeEditorPanel';
import type { FlowGraphNodeData } from '../FlowGraphEditor/types';
import type { NestedRunSummary } from './types';

export interface StepDetailPanelProps {
  stepRun: StepRun | null;
  /** All step runs for this node (for multi-fire history) */
  allStepRuns?: StepRun[];
  /** Child runs launched by this step execution. */
  nestedRuns?: NestedRunSummary[];
  nodeId: string | null;
  nodeName: string | null;
  /** The node as the run's graph snapshot defines it, for the config tab. */
  nodeData?: FlowGraphNodeData | null;
  /** Editor-panel context (node list, flow id, graph) for the config tab. */
  nodePanelProps?: Omit<NodeEditorPanelBodyProps, 'nodeId' | 'nodeData' | 'readOnly'>;
  onClose: () => void;
  /** Terminal lines filtered for this step (from parent's stream) */
  terminalLines?: TerminalLine[];
  /** Whether the terminal stream is connected */
  terminalConnected?: boolean;
  /** Whether the terminal stream has completed */
  terminalCompleted?: boolean;
  /** Live image-pull state while this step downloads its container image */
  pullProgress?: PullProgressInfo;
}

// Status icon mapping
function getStatusIcon(status: string) {
  switch (status) {
    case 'SUCCESS':
      return <CheckCircle className="w-4 h-4 text-green-500" />;
    case 'FAILED':
      return <XCircle className="w-4 h-4 text-destructive" />;
    case 'RUNNING':
      return <Loader2 className="w-4 h-4 text-primary animate-spin" />;
    case 'WAITING_APPROVAL':
      return <Clock className="w-4 h-4 text-amber-500" />;
    case 'SKIPPED':
      return <AlertTriangle className="w-4 h-4 text-muted-foreground" />;
    case 'CANCELLED':
      return <Ban className="w-4 h-4 text-destructive/70" />;
    default:
      return <Play className="w-4 h-4 text-muted-foreground" />;
  }
}

// Status badge styling — returns structured classes for composability
function getStatusStyle(status: string): { bg: string; text: string; border: string } {
  switch (status) {
    case 'SUCCESS':
      return { bg: 'bg-green-100', text: 'text-green-700', border: 'border-green-200' };
    case 'FAILED':
      return { bg: 'bg-destructive/10', text: 'text-destructive', border: 'border-destructive/30' };
    case 'RUNNING':
      return { bg: 'bg-primary/10', text: 'text-primary', border: 'border-primary/30' };
    case 'WAITING_APPROVAL':
      return { bg: 'bg-amber-100', text: 'text-amber-700', border: 'border-amber-200' };
    case 'SKIPPED':
      return { bg: 'bg-muted', text: 'text-muted-foreground', border: 'border-muted' };
    case 'CANCELLED':
      return {
        bg: 'bg-destructive/5',
        text: 'text-destructive/70',
        border: 'border-destructive/20',
      };
    default:
      return { bg: 'bg-muted', text: 'text-muted-foreground', border: 'border-muted' };
  }
}

function getStatusClass(status: string): string {
  const s = getStatusStyle(status);
  return `${s.bg} ${s.text} ${s.border}`;
}

// Compact execution history item for multi-fire nodes
function ExecutionHistoryItem({ stepRun: sr, index }: { stepRun: StepRun; index: number }) {
  const [expanded, setExpanded] = useState(false);
  const duration = sr.started_at ? calculateDuration(sr.started_at, sr.finished_at) : null;
  const panelId = `execution-history-${sr.id ?? index}`;

  return (
    <div className="border border-border rounded">
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls={panelId}
        className="w-full flex items-center gap-2 px-2.5 py-1.5 text-left hover:bg-muted/50 transition-colors"
        onClick={() => setExpanded(!expanded)}
      >
        {expanded ? (
          <ChevronDown className="w-3 h-3 shrink-0 text-muted-foreground" />
        ) : (
          <ChevronRight className="w-3 h-3 shrink-0 text-muted-foreground" />
        )}
        <span className="text-[10px] font-mono text-muted-foreground">#{index}</span>
        {getStatusIcon(sr.status)}
        <span className={`text-[10px] font-medium ${getStatusStyle(sr.status).text}`}>
          {sr.status}
        </span>
        <span className="ml-auto text-[10px] text-muted-foreground">
          {sr.started_at ? formatTime(sr.started_at) : '-'}
          {duration ? ` (${duration})` : ''}
        </span>
      </button>

      {expanded && (
        <div id={panelId} className="px-2.5 pb-2 pt-1 space-y-2 border-t border-border">
          {sr.error && (
            <div className="p-1.5 bg-destructive/10 border border-destructive/30 rounded text-[10px] text-destructive">
              {sr.error}
            </div>
          )}
          {sr.result_json && Object.keys(sr.result_json).length > 0 && (
            <pre className="p-1.5 bg-muted rounded text-[10px] overflow-x-auto max-h-32">
              {JSON.stringify(sr.result_json, null, 2)}
            </pre>
          )}
          {!sr.error && (!sr.result_json || Object.keys(sr.result_json).length === 0) && (
            <p className="text-[10px] text-muted-foreground">No additional details</p>
          )}
        </div>
      )}
    </div>
  );
}

export function StepDetailPanel({
  stepRun,
  allStepRuns = [],
  nestedRuns = [],
  nodeId,
  nodeName,
  nodeData,
  nodePanelProps,
  onClose,
  terminalLines,
  terminalConnected = false,
  terminalCompleted = false,
  pullProgress,
}: StepDetailPanelProps) {
  if (!nodeId) return null;

  const hasStepRun = !!stepRun;
  const duration = stepRun ? calculateDuration(stepRun.started_at, stepRun.finished_at) : null;
  // The tags this step carried when it ran, snapshotted onto the step run.
  const stepRunTags = stepRun?.tags ?? {};
  // A running general.sleep step's timer, stamped when it started.
  const runningOutput =
    stepRun?.status === 'RUNNING'
      ? ((stepRun.result_json as Record<string, unknown> | null)?.output as
          | Record<string, unknown>
          | undefined)
      : undefined;
  const sleepUntil =
    typeof runningOutput?.waiting_until === 'string' ? runningOutput.waiting_until : undefined;
  const sleepSeconds =
    typeof runningOutput?.sleep_seconds === 'number' ? runningOutput.sleep_seconds : undefined;

  return (
    <ResizableSidePanel storageKey="runGraph.sidePanelWidth">
      {/* Header */}
      <div className="flex items-center justify-between px-4 py-3 border-b border-border bg-muted/30">
        <div className="flex items-center gap-2 min-w-0">
          {hasStepRun && getStatusIcon(stepRun.status)}
          <span className="font-medium text-sm truncate">{nodeName || nodeId}</span>
        </div>
        <Button variant="ghost" size="icon" onClick={onClose} className="h-7 w-7 shrink-0">
          <X className="h-4 w-4" />
        </Button>
      </div>

      <Tabs defaultValue="execution" className="flex flex-1 min-h-0 flex-col">
        <div className="px-4 pt-3">
          <TabsList className="grid w-full grid-cols-2">
            <TabsTrigger value="execution">Execution</TabsTrigger>
            <TabsTrigger value="configuration">Configuration</TabsTrigger>
          </TabsList>
        </div>

        {/* What the run did */}
        <TabsContent
          value="execution"
          className="flex-1 min-h-0 overflow-y-auto p-4 space-y-4 mt-0"
        >
          {!hasStepRun ? (
            <div className="text-sm text-muted-foreground">
              <p className="font-medium mb-2">Node: {nodeId}</p>
              <p>This step has not been executed yet.</p>
            </div>
          ) : (
            <>
              {/* Status */}
              <div>
                <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                  Status
                </h3>
                <div className="mt-1">
                  <span
                    className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium border ${getStatusClass(stepRun.status)}`}
                  >
                    {getStatusIcon(stepRun.status)}
                    {stepRun.status}
                  </span>
                </div>
              </div>

              {/* Timing */}
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    Started
                  </h3>
                  <p className="mt-1 text-sm">
                    {stepRun.started_at ? formatTime(stepRun.started_at) : '-'}
                  </p>
                </div>
                <div>
                  <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    Duration
                  </h3>
                  <p className="mt-1 text-sm">{duration || '-'}</p>
                </div>
              </div>

              {/* Handler */}
              <div>
                <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                  Handler
                </h3>
                <p className="mt-1 text-sm font-mono bg-muted px-2 py-1 rounded truncate">
                  {stepRun.handler || '-'}
                </p>
              </div>

              {/* Live image-pull progress */}
              {stepRun.status === 'RUNNING' && pullProgress && !pullProgress.done && (
                <div>
                  <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    Pulling Image
                  </h3>
                  <div className="mt-1.5">
                    <PullProgressBar
                      pct={pullProgress.pct}
                      label={pullProgress.image}
                      bytesCurrent={pullProgress.bytesCurrent}
                      bytesTotal={pullProgress.bytesTotal}
                      layersComplete={pullProgress.layersComplete}
                      layersTotal={pullProgress.layersTotal}
                      phase={pullProgress.phase}
                    />
                  </div>
                </div>
              )}

              {/* Live sleep countdown */}
              {sleepUntil && (
                <div>
                  <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    Sleeping
                  </h3>
                  <div className="mt-1.5">
                    <SleepCountdown until={sleepUntil} totalSeconds={sleepSeconds} />
                  </div>
                </div>
              )}

              {nestedRuns.length > 0 && <NestedRunLinks runs={nestedRuns} variant="list" />}

              {/* Worker */}
              {stepRun.worker_id && (
                <div>
                  <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    Worker
                  </h3>
                  <p className="mt-1 text-sm font-mono bg-muted px-2 py-1 rounded truncate">
                    {stepRun.worker_id}
                  </p>
                </div>
              )}

              {/* Tags */}
              {Object.keys(stepRunTags).length > 0 && (
                <div>
                  <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    Tags
                  </h3>
                  <div className="mt-1">
                    <TagList tags={stepRunTags} showAll />
                  </div>
                </div>
              )}

              {/* Step ID */}
              <div>
                <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                  Step ID
                </h3>
                <p className="mt-1 text-xs font-mono bg-muted px-2 py-1 rounded break-all">
                  {stepRun.step_id}
                </p>
              </div>

              {/* Error */}
              {stepRun.error && (
                <div>
                  <h3 className="text-xs font-medium text-red-600 uppercase tracking-wide">
                    Error
                  </h3>
                  <div className="mt-1 p-2 bg-red-50 border border-red-200 rounded text-sm text-red-700">
                    {stepRun.error}
                  </div>
                </div>
              )}

              {/* Result */}
              {stepRun.result_json && Object.keys(stepRun.result_json).length > 0 && (
                <div>
                  <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                    Result
                  </h3>
                  <pre className="mt-1 p-2 bg-muted rounded text-xs overflow-x-auto max-h-48">
                    {JSON.stringify(stepRun.result_json, null, 2)}
                  </pre>
                </div>
              )}

              {/* Execution History for multi-fire nodes */}
              {allStepRuns.length > 1 && (
                <div>
                  <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide flex items-center gap-1.5">
                    <History className="w-3 h-3" />
                    Execution History ({allStepRuns.length} runs)
                  </h3>
                  <div className="mt-2 space-y-1.5">
                    {allStepRuns.map((sr, i) => (
                      <ExecutionHistoryItem key={sr.id} stepRun={sr} index={i + 1} />
                    ))}
                  </div>
                </div>
              )}

              {/* Live step output — any handler may stream output events */}
              {terminalLines !== undefined &&
                (terminalLines.length > 0 || stepRun.status === 'RUNNING') && (
                  <div>
                    <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                      Live Output
                    </h3>
                    <div className="mt-1">
                      <UnifiedTerminal
                        lines={terminalLines}
                        steps={[{ stepRunId: stepRun.id, name: nodeName || stepRun.step_id }]}
                        connected={terminalConnected}
                        completed={terminalCompleted}
                        singleStep
                      />
                    </div>
                  </div>
                )}
            </>
          )}
        </TabsContent>

        {/* What the step was configured to do, straight from the run's graph */}
        <TabsContent value="configuration" className="flex-1 min-h-0 overflow-y-auto p-4 mt-0">
          {nodeData && nodePanelProps ? (
            <NodeEditorPanelBody readOnly nodeId={nodeId} nodeData={nodeData} {...nodePanelProps} />
          ) : (
            <p className="text-sm text-muted-foreground">
              This run has no graph definition for the step, so there is no configuration to show.
            </p>
          )}
        </TabsContent>
      </Tabs>
    </ResizableSidePanel>
  );
}
