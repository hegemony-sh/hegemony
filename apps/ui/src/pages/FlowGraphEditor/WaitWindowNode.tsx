// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Wait-for-window Node component for the flow graph editor and run visualization
 *
 * Holds the run until the maintenance window in the run input it names opens;
 * fails (failure outcome) when the window was missed.
 *
 * Supports two modes:
 * - Design mode (no status): Primary styling with edit/delete toolbar
 * - Run mode (with status): Status-based coloring with execution state
 */
import { memo, useCallback, useMemo } from 'react';
import { Position } from '@xyflow/react';
import { CalendarClock, CheckCircle, XCircle } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import { OUTCOME_HANDLE_PLACEMENT, getStatusStyle, isRunningStatus } from './nodeStatus';
import { PortHandle } from './PortHandle';
import type { NodeProps, WaitWindowNodeData } from './types';

export const WaitWindowNode = memo(function WaitWindowNode({
  id,
  data,
  selected,
}: NodeProps<WaitWindowNodeData>) {
  // Extract callbacks to avoid dependency on entire data object
  const onEditFn = data.onEdit;
  const onDuplicateFn = data.onDuplicate;
  const onDeleteFn = data.onDelete;
  const status = data.status;
  const usedOutcome = data.usedOutcome;
  const isReached = data.isReached;
  const statusStyle = getStatusStyle(status);
  const isRunning = isRunningStatus(status);
  const isRunMode = !!status;
  const isWaiting = status?.status === 'waiting' || status?.status === 'running';

  const handleEdit = useCallback(() => {
    onEditFn?.(id);
  }, [id, onEditFn]);

  const handleDuplicate = useCallback(() => {
    onDuplicateFn?.(id);
  }, [id, onDuplicateFn]);

  const handleDelete = useCallback(() => {
    onDeleteFn?.(id);
  }, [id, onDeleteFn]);

  // Handle classes based on whether they're used in run mode
  const getHandleClass = useCallback(
    (handleId: string, activeColor: string, activeBorder: string) => {
      const base = '!w-4 !h-4';
      if (isRunMode) {
        // Only colored if this outcome was taken
        if (usedOutcome === handleId) {
          return `${base} ${activeColor} ${activeBorder}`;
        }
        // Pending, waiting, or different outcome: grey
        return `${base} !bg-muted !border-border`;
      }
      return `${base} ${activeColor} ${activeBorder}`;
    },
    [isRunMode, usedOutcome],
  );

  // Compute container classes based on mode
  const containerClasses = useMemo(() => {
    const base = 'min-w-[180px] rounded-lg border-2 shadow-sm relative transition-colors';

    if (statusStyle) {
      // Run mode: status-based styling
      return `${base} ${statusStyle.bg} ${statusStyle.border} ${selected ? `ring-2 ${statusStyle.ring}` : ''}`;
    }

    // Design mode: primary styling
    return `${base} bg-background ${selected ? 'border-primary ring-2 ring-primary/30' : 'border-primary/50'}`;
  }, [statusStyle, selected]);

  // Header classes based on mode
  const headerClasses = useMemo(() => {
    if (statusStyle) {
      return `flex items-center gap-2 px-3 py-2 border-b ${statusStyle.border} rounded-t-lg`;
    }
    return 'flex items-center gap-2 px-3 py-2 border-b border-primary/30 bg-primary/10 rounded-t-lg';
  }, [statusStyle]);

  return (
    <div className={containerClasses}>
      {/* Waiting/Running indicator */}
      {(isWaiting || isRunning) && (
        <div className="absolute -top-1 -right-1 w-3 h-3 bg-primary rounded-full animate-pulse" />
      )}

      {/* Toolbar when selected (design mode only) */}
      {!isRunMode && selected && (
        <NodeToolbar onEdit={handleEdit} onDuplicate={handleDuplicate} onDelete={handleDelete} />
      )}

      {/* Input handle */}
      <PortHandle
        type="target"
        position={Position.Left}
        className={
          isRunMode && !isReached
            ? '!bg-muted !border-border !w-4 !h-4'
            : '!bg-muted-foreground !border-border !w-4 !h-4'
        }
      />

      {/* Header */}
      <div className={headerClasses}>
        <CalendarClock className={`w-4 h-4 ${statusStyle?.text || 'text-primary'}`} />
        <span className={`font-medium text-sm truncate ${statusStyle?.text || 'text-primary'}`}>
          {data.name}
        </span>
      </div>

      {/* Body */}
      <div className="px-3 py-2 space-y-1">
        {isRunMode && status ? (
          <div className="flex items-center gap-1.5">
            <span className={`text-xs capitalize ${statusStyle?.text || 'text-muted-foreground'}`}>
              {isWaiting ? 'Waiting for the maintenance window...' : status.status}
            </span>
          </div>
        ) : (
          <div className="text-xs text-muted-foreground">
            {typeof data.params?.window_input === 'string' && data.params.window_input
              ? `Waits for window: ${data.params.window_input}`
              : 'Choose a maintenance-window input'}
          </div>
        )}
      </div>

      {/* Output handles */}
      <div className="flex flex-col gap-1 absolute right-0 top-1/2 -translate-y-1/2 translate-x-1/2">
        {/* Success (window opened) handle */}
        <PortHandle
          type="source"
          position={Position.Right}
          id="success"
          placementClassName={OUTCOME_HANDLE_PLACEMENT}
          className={getHandleClass('success', '!bg-primary', '!border-primary')}
          title="Window opened"
        >
          <CheckCircle className="w-2 h-2 text-primary-foreground pointer-events-none absolute top-0.5 left-0.5" />
        </PortHandle>

        {/* Failure (window missed) handle */}
        <PortHandle
          type="source"
          position={Position.Right}
          id="failure"
          placementClassName={OUTCOME_HANDLE_PLACEMENT}
          className={getHandleClass('failure', '!bg-destructive', '!border-destructive')}
          title="Window missed"
        >
          <XCircle className="w-2 h-2 text-destructive-foreground pointer-events-none absolute top-0.5 left-0.5" />
        </PortHandle>
      </div>
    </div>
  );
});
