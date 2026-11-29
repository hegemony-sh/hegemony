// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Approval Node component for the flow graph editor and run visualization
 *
 * Supports two modes:
 * - Design mode (no status): Amber styling with edit/delete toolbar
 * - Run mode (with status): Status-based coloring with execution state
 */
import { memo, useCallback, useMemo } from 'react';
import { Position } from '@xyflow/react';
import { UserCheck, CheckCircle, XCircle, Clock } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import { OUTCOME_HANDLE_PLACEMENT, getStatusStyle, isRunningStatus } from './nodeStatus';
import { PortHandle } from './PortHandle';
import type { NodeProps, ApprovalNodeData } from './types';

export const ApprovalNode = memo(function ApprovalNode({
  id,
  data,
  selected,
}: NodeProps<ApprovalNodeData>) {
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
  // Logic: In run mode, handles are only colored when that specific outcome was taken
  // Everything else is grey (pending, waiting, or different outcome)
  const getHandleClass = useCallback(
    (handleId: string, activeColor: string, activeBorder: string) => {
      const base = '!w-4 !h-4';
      if (isRunMode) {
        // Only colored if this outcome was taken
        if (usedOutcome === handleId) {
          return `${base} ${activeColor} ${activeBorder}`;
        }
        // Pending, waiting, or different outcome: grey
        return `${base} !bg-gray-300 !border-gray-400`;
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

    // Design mode: amber styling
    return `${base} bg-background ${selected ? 'border-amber-500 ring-2 ring-amber-200' : 'border-amber-300'}`;
  }, [statusStyle, selected]);

  // Header classes based on mode
  const headerClasses = useMemo(() => {
    if (statusStyle) {
      return `flex items-center gap-2 px-3 py-2 border-b ${statusStyle.border} rounded-t-lg`;
    }
    return 'flex items-center gap-2 px-3 py-2 border-b border-amber-200 bg-amber-50 rounded-t-lg dark:border-amber-900 dark:bg-amber-950/40';
  }, [statusStyle]);

  return (
    <div className={containerClasses}>
      {/* Waiting/Running indicator */}
      {(isWaiting || isRunning) && (
        <div className="absolute -top-1 -right-1 w-3 h-3 bg-amber-500 rounded-full animate-pulse" />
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
            ? '!bg-gray-300 !border-gray-400 !w-4 !h-4'
            : '!bg-muted-foreground !border-border !w-4 !h-4'
        }
      />

      {/* Header */}
      <div className={headerClasses}>
        <UserCheck
          className={`w-4 h-4 ${statusStyle?.text || 'text-amber-600 dark:text-amber-400'}`}
        />
        <span
          className={`font-medium text-sm truncate ${statusStyle?.text || 'text-amber-700 dark:text-amber-300'}`}
        >
          {data.name}
        </span>
      </div>

      {/* Body */}
      <div className="px-3 py-2 space-y-1">
        {isRunMode && status ? (
          <>
            <div className="flex items-center gap-1.5">
              <span
                className={`text-xs capitalize ${statusStyle?.text || 'text-muted-foreground'}`}
              >
                {isWaiting ? 'Waiting for approval...' : status.status}
              </span>
            </div>
          </>
        ) : (
          <div className="text-xs text-muted-foreground">Requires approval to continue</div>
        )}
      </div>

      {/* Output handles */}
      <div className="flex flex-col gap-1 absolute right-0 top-1/2 -translate-y-1/2 translate-x-1/2">
        {/* Approved handle */}
        <PortHandle
          type="source"
          position={Position.Right}
          id="approved"
          placementClassName={OUTCOME_HANDLE_PLACEMENT}
          className={getHandleClass('approved', '!bg-green-500', '!border-green-600')}
          title="Approved"
        >
          <CheckCircle className="w-2 h-2 text-white pointer-events-none absolute top-0.5 left-0.5" />
        </PortHandle>

        {/* Rejected handle */}
        <PortHandle
          type="source"
          position={Position.Right}
          id="rejected"
          placementClassName={OUTCOME_HANDLE_PLACEMENT}
          className={getHandleClass('rejected', '!bg-red-500', '!border-red-600')}
          title="Rejected"
        >
          <XCircle className="w-2 h-2 text-white pointer-events-none absolute top-0.5 left-0.5" />
        </PortHandle>

        {/* Expired handle */}
        <PortHandle
          type="source"
          position={Position.Right}
          id="expired"
          placementClassName={OUTCOME_HANDLE_PLACEMENT}
          className={getHandleClass('expired', '!bg-amber-500', '!border-amber-600')}
          title="Expired"
        >
          <Clock className="w-2 h-2 text-white pointer-events-none absolute top-0.5 left-0.5" />
        </PortHandle>
      </div>
    </div>
  );
});
