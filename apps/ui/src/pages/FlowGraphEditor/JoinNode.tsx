// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Join Node component for the flow graph editor and run visualization
 *
 * Represents a join point where parallel branches converge.
 * Diamond-shaped to visually indicate a synchronization point.
 * Shows the join mode (All/Any) to indicate waiting behavior.
 *
 * Supports two modes:
 * - Design mode (no status): Teal styling with edit/delete toolbar
 * - Run mode (with status): Status-based coloring with arrival count
 */
import { memo, useCallback, useMemo } from 'react';
import { Position } from '@xyflow/react';
import { GitMerge } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import { getStatusStyle } from './nodeStatus';
import { PortHandle } from './PortHandle';
import type { NodeProps, JoinNodeData } from './types';

export const JoinNode = memo(function JoinNode({ id, data, selected }: NodeProps<JoinNodeData>) {
  // Extract callbacks to avoid dependency on entire data object
  const onEditFn = data.onEdit;
  const onDuplicateFn = data.onDuplicate;
  const onDeleteFn = data.onDelete;
  const status = data.status;
  const usedOutcome = data.usedOutcome;
  const isReached = data.isReached;
  const hasTerminationEdge = data.hasTerminationEdge as boolean | undefined;
  const statusStyle = getStatusStyle(status);
  const isRunMode = !!status;

  const handleEdit = useCallback(() => {
    onEditFn?.(id);
  }, [id, onEditFn]);

  const handleDuplicate = useCallback(() => {
    onDuplicateFn?.(id);
  }, [id, onDuplicateFn]);

  const handleDelete = useCallback(() => {
    onDeleteFn?.(id);
  }, [id, onDeleteFn]);

  const isAnyMode = data.join_mode === 'any';
  const modeLabel = isAnyMode ? 'Any' : 'All';
  const modeTooltip = isAnyMode
    ? 'Join Any - continues when any branch completes'
    : 'Join All - waits for all branches to complete';

  // Get arrival count for run mode
  const arrived = status?.arrived ?? 0;
  const expected = status?.expected ?? 0;

  // Check if join has completed (has an outcome); a cancelled join fired too
  const joinCompleted =
    usedOutcome === 'joined' || usedOutcome === 'join_failed' || usedOutcome === 'cancelled';

  // Handle classes based on whether they're used in run mode
  // Logic: In run mode, handles are only colored when that specific outcome was taken
  // For termination handle, it's colored when join completes AND there's a termination edge attached
  const getHandleClass = useCallback(
    (handleId: string, activeColor: string, activeBorder: string) => {
      const base = 'w-4! h-4!';
      if (isRunMode) {
        // Termination handle: colored only when join completes AND there's a termination edge attached
        if (handleId === 'termination') {
          const shouldColor = joinCompleted && hasTerminationEdge;
          return shouldColor
            ? `${base} ${activeColor} ${activeBorder}`
            : `${base} bg-gray-300! border-gray-400!`;
        }
        // Regular outcomes: only colored if this specific outcome was taken
        if (usedOutcome === handleId) {
          return `${base} ${activeColor} ${activeBorder}`;
        }
        // Pending, waiting, or different outcome: grey
        return `${base} bg-gray-300! border-gray-400!`;
      }
      return `${base} ${activeColor} ${activeBorder}`;
    },
    [isRunMode, usedOutcome, joinCompleted, hasTerminationEdge],
  );

  // Compute container classes based on mode
  const containerClasses = useMemo(() => {
    const base = 'relative w-12 h-12 transform rotate-45 border-2 transition-colors cursor-pointer';

    if (statusStyle) {
      // Run mode: status-based styling
      return `${base} ${statusStyle.bg} ${statusStyle.border} ${selected ? `ring-2 ${statusStyle.ring}` : ''}`;
    }

    // Design mode: teal styling
    return `${base} bg-teal-100 ${selected ? 'border-teal-600 ring-2 ring-teal-200' : 'border-teal-400'}`;
  }, [statusStyle, selected]);

  return (
    <div className={containerClasses} title={modeTooltip}>
      {/* Toolbar when selected (design mode only) */}
      {!isRunMode && selected && (
        <div className="absolute -top-8 left-1/2 -translate-x-1/2 transform -rotate-45">
          <NodeToolbar
            onEdit={handleEdit}
            onDuplicate={handleDuplicate}
            onDelete={handleDelete}
            canDelete={true}
          />
        </div>
      )}

      {/* Content rotated back - icon + mode label or arrival count */}
      <div className="absolute inset-0 flex flex-col items-center justify-center transform -rotate-45 gap-0.5">
        <GitMerge className={`w-3.5 h-3.5 ${statusStyle?.text || 'text-teal-600'}`} />
        {isRunMode ? (
          <>
            <span
              className={`text-[10px] font-bold leading-none ${statusStyle?.text || 'text-teal-700'}`}
            >
              {arrived}/{expected}
            </span>
            <span className="text-[8px] text-gray-500 leading-none">{modeLabel}</span>
          </>
        ) : (
          <span className="text-[10px] font-bold text-teal-700 leading-none">{modeLabel}</span>
        )}
      </div>

      {/* Input handle (left tip of diamond) */}
      <PortHandle
        type="target"
        position={Position.Left}
        className={
          isRunMode && !isReached
            ? 'bg-gray-300! border-gray-400! w-4! h-4!'
            : 'bg-teal-500! border-teal-600! w-4! h-4!'
        }
        style={{
          left: '-7px',
          top: '50%',
          transform: 'translateY(-50%) rotate(-45deg)',
        }}
      />

      {/* Output handle for 'joined' outcome (top-right corner of diamond) */}
      <PortHandle
        type="source"
        position={Position.Top}
        id="joined"
        className={getHandleClass('joined', 'bg-green-500!', 'border-green-600!')}
        style={{
          top: '-7px',
          right: '-7px',
          left: 'auto',
          transform: 'rotate(-45deg)',
        }}
        title="Joined"
      />

      {/* Output handle for 'join_failed' outcome (bottom-right corner of diamond) */}
      <PortHandle
        type="source"
        position={Position.Bottom}
        id="join_failed"
        className={getHandleClass('join_failed', 'bg-red-500!', 'border-red-600!')}
        style={{
          bottom: '-7px',
          right: '-7px',
          left: 'auto',
          transform: 'rotate(-45deg)',
        }}
        title="Join Failed"
      />

      {/* Termination source handle (bottom-left corner of diamond) - signals until_join monitors to stop */}
      <PortHandle
        type="source"
        position={Position.Bottom}
        id="termination"
        data-testid={`${id}-termination-source-handle`}
        className={getHandleClass('termination', 'bg-orange-500!', 'border-orange-600!')}
        style={{
          bottom: '-7px',
          left: '-7px',
          right: 'auto',
          transform: 'rotate(-45deg)',
        }}
        title="Termination signal - connect to until_join monitors to stop them when join completes"
      />
    </div>
  );
});
