// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Step Node component for the flow graph editor and run visualization
 *
 * Supports two modes:
 * - Design mode (no status): Neutral styling with edit/delete toolbar
 * - Run mode (with status): Status-based coloring with execution state
 */
import { memo, useCallback, useMemo } from 'react';
import { Link } from 'react-router-dom';
import { Position } from '@xyflow/react';
import {
  Cog,
  CheckCircle,
  XCircle,
  Activity,
  Timer,
  Hash,
  Target,
  Unplug,
  Merge,
  Cpu,
  GitBranch,
  ArrowUpRight,
  TriangleAlert,
} from 'lucide-react';
import { StatusBadge } from '@/components/StatusBadge';
import { TagBadge } from '@/components/TagBadge';
import { PullProgressBar } from '@/components/PullProgressBar';
import { SleepCountdown } from '@/components/SleepCountdown';
import { nestedRunStatusToBadgeStatus } from '@/lib/nestedRuns';
import { isMonitorHandler } from '@/lib/stepHandlers';
import { NodeToolbar } from './NodeToolbar';
import {
  OUTCOME_HANDLE_PLACEMENT,
  formatMonitorDuration,
  getStatusStyle,
  isRunningStatus,
} from './nodeStatus';
import { PortHandle } from './PortHandle';
import type { NodeProps, StepNodeData } from './types';

// Helper to get schedule mode display info
function getScheduleBadge(params: Record<string, unknown> | undefined): {
  icon: typeof Timer;
  label: string;
  color: string;
} | null {
  if (!params) return null;

  const mode = params.schedule_mode as string;
  if (!mode) return null;

  switch (mode) {
    case 'count':
      return {
        icon: Hash,
        label: `×${params.count || '?'}`,
        color: 'bg-amber-100 text-amber-700',
      };
    case 'duration':
      return {
        icon: Timer,
        // duration_seconds since the 0.19 plugins; steps saved earlier carry
        // duration_sec (or duration_s), which the handler still accepts.
        label: `${params.duration_seconds || params.duration_sec || params.duration_s || '?'}s`,
        color: 'bg-cyan-100 text-cyan-700',
      };
    case 'until_join':
      return {
        icon: Target,
        label: 'Until Join',
        color: 'bg-orange-100 text-orange-700',
      };
    default:
      return null;
  }
}

interface NestedRunNodeLink {
  id: string;
  name: string | null;
  status: string | null;
  flow_name: string | null;
}

function normalizeOptionalText(value: unknown): string | null {
  return typeof value === 'string' ? value : null;
}

function getNestedRunLinks(value: unknown): NestedRunNodeLink[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (typeof item !== 'object' || item === null) return [];

    const candidate = item as Record<string, unknown>;
    const id = typeof candidate.id === 'string' ? candidate.id.trim() : '';
    if (!id) return [];

    return [
      {
        id,
        name: normalizeOptionalText(candidate.name),
        status: normalizeOptionalText(candidate.status),
        flow_name: normalizeOptionalText(candidate.flow_name),
      },
    ];
  });
}

export const StepNode = memo(function StepNode({ id, data, selected }: NodeProps<StepNodeData>) {
  // Extract callbacks to avoid dependency on entire data object
  const onEditFn = data.onEdit;
  const onDuplicateFn = data.onDuplicate;
  const onDeleteFn = data.onDelete;
  const status = data.status;
  const usedOutcome = data.usedOutcome;
  const isReached = data.isReached;
  const terminationReached = data.terminationReached as boolean | undefined;
  const statusStyle = getStatusStyle(status);
  const isRunning = isRunningStatus(status);
  const isRunMode = !!status;
  const nestedRuns = useMemo(() => getNestedRunLinks(data.nestedRuns), [data.nestedRuns]);
  const waitingApprovalNestedRunCount = useMemo(
    () => nestedRuns.filter((run) => run.status?.toUpperCase() === 'WAITING_APPROVAL').length,
    [nestedRuns],
  );
  const showNestedRunAttention = isRunning && waitingApprovalNestedRunCount > 0;

  const handleEdit = useCallback(() => {
    onEditFn?.(id);
  }, [id, onEditFn]);

  const handleDuplicate = useCallback(() => {
    onDuplicateFn?.(id);
  }, [id, onDuplicateFn]);

  const handleDelete = useCallback(() => {
    onDeleteFn?.(id);
  }, [id, onDeleteFn]);

  // Every tag the step carries, in the order the editor presents them.
  const stepTags = useMemo(() => Object.entries(data.tags ?? {}), [data.tags]);

  // Check if this is a monitor handler
  const isMonitor = isMonitorHandler(data.handler);

  // Check if this is an until_join monitor (needs termination handle)
  const isUntilJoinMonitor = isMonitor && data.params?.schedule_mode === 'until_join';

  // Get schedule badge for monitors
  const scheduleBadge = useMemo(() => {
    if (!isMonitor) return null;
    return getScheduleBadge(data.params);
  }, [isMonitor, data.params]);

  // Execution affinity override badge (step-level override of the flow default)
  const affinityBadge = useMemo(() => {
    const affinity = data.execution_affinity;
    if (affinity === 'shared') {
      return {
        label: 'Shared',
        title: 'shared worker + /shared workspace',
        color: 'bg-indigo-100 text-indigo-700',
      };
    }
    if (affinity === 'explicit') {
      return {
        label: `Worker: ${data.execution_worker || 'unset'}`,
        title: 'pinned to a specific worker',
        color: 'bg-amber-100 text-amber-700',
      };
    }
    return {
      label: 'Distributed',
      title: 'any available worker',
      color: 'bg-slate-100 text-slate-700',
    };
  }, [data.execution_affinity, data.execution_worker]);

  // Handle classes based on whether they're used in run mode
  // Logic: In run mode, handles are only colored when that specific outcome was taken
  // Everything else is grey (pending, running, or different outcome)
  const successHandleClass = useMemo(() => {
    const base = '!w-4 !h-4';
    if (isRunMode) {
      // Only colored if this outcome was taken
      if (usedOutcome === 'success') {
        return `${base} !bg-green-500 !border-green-600`;
      }
      // Pending, running, or different outcome: grey
      return `${base} !bg-gray-300 !border-gray-400`;
    }
    return `${base} !bg-green-500 !border-green-600`;
  }, [isRunMode, usedOutcome]);

  const failureHandleClass = useMemo(() => {
    const base = '!w-4 !h-4';
    if (isRunMode) {
      // Only colored if this outcome was taken
      if (usedOutcome === 'failure') {
        return `${base} !bg-red-500 !border-red-600`;
      }
      // Pending, running, or different outcome: grey
      return `${base} !bg-gray-300 !border-gray-400`;
    }
    return `${base} !bg-red-500 !border-red-600`;
  }, [isRunMode, usedOutcome]);

  // Compute container classes based on mode
  const containerClasses = useMemo(() => {
    const base = 'min-w-[180px] rounded-lg border-2 shadow-sm relative transition-colors';
    const running = isRunning ? 'flow-node-running' : '';

    if (statusStyle) {
      // Run mode: status-based styling
      return `${base} ${running} ${statusStyle.bg} ${statusStyle.border} ${selected ? `ring-2 ${statusStyle.ring}` : ''}`;
    }

    // Design mode: neutral styling
    return `${base} bg-background ${selected ? 'border-primary ring-2 ring-primary/20' : 'border-border'}`;
  }, [isRunning, statusStyle, selected]);

  // Header classes based on mode
  const headerClasses = useMemo(() => {
    if (statusStyle) {
      return `flex items-center gap-2 px-3 py-2 border-b ${statusStyle.border} rounded-t-lg`;
    }
    return 'flex items-center gap-2 px-3 py-2 border-b border-border bg-muted/30 rounded-t-lg';
  }, [statusStyle]);

  // Text color for name
  const nameClass = statusStyle
    ? `font-medium text-sm truncate ${statusStyle.text}`
    : 'font-medium text-sm truncate';

  return (
    <div className={containerClasses}>
      {showNestedRunAttention && (
        <div
          className="absolute -right-2 -top-2 z-10 inline-flex h-6 min-w-6 items-center justify-center gap-0.5 rounded-full border border-warning/40 bg-warning/10 px-1.5 text-warning shadow-sm shadow-warning/20 animate-pulse"
          role="img"
          aria-label={
            waitingApprovalNestedRunCount === 1
              ? 'Nested run is waiting for approval'
              : `${waitingApprovalNestedRunCount} nested runs are waiting for approval`
          }
          title={
            waitingApprovalNestedRunCount === 1
              ? 'Nested run is waiting for approval'
              : `${waitingApprovalNestedRunCount} nested runs are waiting for approval`
          }
        >
          <TriangleAlert className="h-3.5 w-3.5 shrink-0" />
          {waitingApprovalNestedRunCount > 1 ? (
            <span className="text-[10px] font-bold leading-none">
              {waitingApprovalNestedRunCount}
            </span>
          ) : null}
        </div>
      )}

      {/* Toolbar when selected and at least one callback exists (design mode only) */}
      {!isRunMode && selected && (onEditFn || onDuplicateFn || onDeleteFn) && (
        <NodeToolbar onEdit={handleEdit} onDuplicate={handleDuplicate} onDelete={handleDelete} />
      )}

      {/* Input handle */}
      <PortHandle
        type="target"
        position={Position.Left}
        className={
          isRunMode && !isReached
            ? 'bg-gray-300! border-gray-400! w-4! h-4!'
            : 'bg-muted-foreground! border-border! w-4! h-4!'
        }
      />

      {/* Header */}
      <div className={headerClasses}>
        {isMonitor ? (
          <Activity className={`w-4 h-4 ${statusStyle?.text || 'text-green-600'}`} />
        ) : (
          <Cog className={`w-4 h-4 ${statusStyle?.text || 'text-muted-foreground'}`} />
        )}
        <span className={nameClass}>{data.name}</span>
      </div>

      {/* Body */}
      <div className="px-3 py-2 space-y-1">
        {/* Status indicator in run mode */}
        {isRunMode && status && (
          <div className="flex items-center gap-1.5">
            <span className={`text-xs capitalize ${statusStyle?.text || 'text-muted-foreground'}`}>
              {status.status}
            </span>
            {status.executionCount != null && status.executionCount > 1 && (
              <span className="inline-flex items-center px-1.5 py-0.5 text-[10px] font-semibold bg-accent text-accent-foreground rounded-full">
                ×{status.executionCount}
              </span>
            )}
          </div>
        )}

        {/* Image-pull progress while a container step downloads its image */}
        {isRunMode && isRunning && status?.pullProgress && (
          <PullProgressBar compact pct={status.pullProgress.pct} />
        )}

        {/* Time left while a sleep step waits for its timer */}
        {isRunMode && isRunning && status?.waitingUntil && (
          <SleepCountdown
            compact
            until={status.waitingUntil}
            totalSeconds={status.waitingDelaySec}
          />
        )}

        {isRunMode && nestedRuns.length > 0 && (
          <div className="flex flex-col gap-1 pt-1">
            {nestedRuns.slice(0, 2).map((run) => {
              const label = run.name || run.flow_name || `Run ${run.id.slice(0, 8)}`;
              return (
                <Link
                  key={run.id}
                  to={`/runs/${run.id}`}
                  className="inline-flex max-w-[220px] items-center gap-1 rounded border border-border bg-background/80 px-1.5 py-0.5 text-[10px] text-foreground transition-colors hover:border-accent hover:bg-accent/10"
                  title={`Open nested run: ${label}`}
                  onClick={(event) => event.stopPropagation()}
                  onMouseDown={(event) => event.stopPropagation()}
                  onPointerDown={(event) => event.stopPropagation()}
                >
                  <GitBranch className="h-3 w-3 shrink-0 text-accent" />
                  <span className="min-w-0 truncate font-medium">{label}</span>
                  <StatusBadge
                    status={nestedRunStatusToBadgeStatus(run.status)}
                    className="shrink-0 px-1 py-0 text-[9px] leading-4"
                    showDot={false}
                  >
                    {run.status || 'UNKNOWN'}
                  </StatusBadge>
                  <ArrowUpRight className="h-2.5 w-2.5 shrink-0 text-muted-foreground" />
                </Link>
              );
            })}
            {nestedRuns.length > 2 && (
              <span className="text-[10px] text-muted-foreground">
                +{nestedRuns.length - 2} more nested runs
              </span>
            )}
          </div>
        )}

        {/* Execution status dots for multi-fire nodes */}
        {isRunMode && status?.executionStatuses && status.executionStatuses.length > 1 && (
          <div className="flex gap-0.5 flex-wrap">
            {status.executionStatuses.map((s, i) => (
              <div
                key={i}
                className={`w-2 h-2 rounded-full ${
                  s === 'success'
                    ? 'bg-chart-2'
                    : s === 'failed'
                      ? 'bg-destructive'
                      : s === 'running'
                        ? 'bg-primary animate-pulse'
                        : s === 'waiting'
                          ? 'bg-chart-4'
                          : s === 'cancelled'
                            ? 'bg-destructive/50'
                            : 'bg-muted-foreground/30'
                }`}
                title={`Execution ${i + 1}: ${s}`}
              />
            ))}
          </div>
        )}

        {/* Handler id, in the editor and in the run view alike: which handler
            ran a step is the first thing a reader of a run wants to know. */}
        {data.handler && (
          <div className="text-xs text-muted-foreground truncate">{data.handler}</div>
        )}

        <div className="flex gap-1 flex-wrap">
          {/* Every tag the step carries: the author decides what is worth the
              space, so none is hidden here. */}
          {stepTags.map(([key, value]) => (
            <TagBadge key={key} tagKey={key} value={value} compact />
          ))}
          {/* Schedule mode badge for monitors */}
          {scheduleBadge && (
            <span
              className={`px-1.5 py-0.5 text-[10px] rounded flex items-center gap-0.5 ${scheduleBadge.color}`}
              title={`Schedule: ${data.params?.schedule_mode}`}
            >
              <scheduleBadge.icon className="w-2.5 h-2.5" />
              {scheduleBadge.label}
            </span>
          )}
          {/* Trigger limit badge */}
          {data.trigger_limit != null && (
            <span
              className="px-1.5 py-0.5 text-[10px] bg-accent text-accent-foreground rounded flex items-center gap-0.5"
              title={
                data.trigger_limit === 0
                  ? 'Trigger limit: unlimited'
                  : `Trigger limit: fires at most ${data.trigger_limit} time(s)`
              }
            >
              <Merge className="w-2.5 h-2.5" />
              {data.trigger_limit === 0
                ? '∞'
                : data.trigger_limit === 1
                  ? '1x'
                  : `${data.trigger_limit}x`}
            </span>
          )}
          {/* Execution affinity override badge */}
          {data.execution_affinity != null && (
            <span
              className={`px-1.5 py-0.5 text-[10px] rounded flex items-center gap-0.5 ${affinityBadge.color}`}
              title={`Execution override: ${affinityBadge.title}`}
            >
              <Cpu className="w-2.5 h-2.5" />
              {affinityBadge.label}
            </span>
          )}
        </div>

        {/* Monitor info in run mode */}
        {isRunMode && status?.monitor && (
          <div className="mt-1 pt-1 border-t border-gray-200/50">
            <div className="flex items-center gap-1.5">
              <div
                className={`w-2 h-2 rounded-full ${
                  status.monitor.status === 'running'
                    ? 'bg-green-500 animate-pulse'
                    : status.monitor.status === 'paused'
                      ? 'bg-amber-500'
                      : status.monitor.status === 'completed'
                        ? 'bg-green-500'
                        : status.monitor.status === 'stopped'
                          ? 'bg-gray-400'
                          : status.monitor.status === 'failed'
                            ? 'bg-red-500'
                            : 'bg-blue-400'
                }`}
              />
              <span className="text-[10px] text-muted-foreground">
                Monitor: {status.monitor.status}
                {formatMonitorDuration(status.monitor) &&
                  ` (${formatMonitorDuration(status.monitor)})`}
              </span>
            </div>
          </div>
        )}
      </div>

      {/* Output handles */}
      <div className="flex flex-col gap-1 absolute right-0 top-1/2 -translate-y-1/2 translate-x-1/2">
        {/* Success handle */}
        <PortHandle
          type="source"
          position={Position.Right}
          id="success"
          placementClassName={OUTCOME_HANDLE_PLACEMENT}
          className={successHandleClass}
          title="Success"
        >
          <CheckCircle className="w-2 h-2 text-white pointer-events-none absolute top-0.5 left-0.5" />
        </PortHandle>

        {/* Failure handle */}
        <PortHandle
          type="source"
          position={Position.Right}
          id="failure"
          placementClassName={OUTCOME_HANDLE_PLACEMENT}
          className={failureHandleClass}
          title="Failure"
        >
          <XCircle className="w-2 h-2 text-white pointer-events-none absolute top-0.5 left-0.5" />
        </PortHandle>

        {/* Termination handle for until_join monitors (receives signal from join to stop monitor) */}
        {isUntilJoinMonitor && (
          <>
            {/* Spacer to differentiate termination from outcome handles */}
            <div className="h-2" />
            <PortHandle
              type="target"
              position={Position.Right}
              id="termination"
              data-testid={`${id}-termination-target-handle`}
              placementClassName="relative! top-0! translate-y-0!"
              className={
                isRunMode && !terminationReached
                  ? 'bg-gray-300! border-gray-400! w-4! h-4!'
                  : 'bg-orange-500! border-orange-600! w-4! h-4!'
              }
              title="Receives termination signal from join node when it completes"
            >
              <Unplug className="w-2 h-2 text-white pointer-events-none absolute top-0.5 left-0.5" />
            </PortHandle>
          </>
        )}
      </div>
    </div>
  );
});
