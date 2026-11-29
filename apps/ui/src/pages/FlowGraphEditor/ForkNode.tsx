// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Fork Node component for the flow graph editor and run visualization
 *
 * Represents a fork point where execution splits into parallel branches.
 * Diamond-shaped to visually indicate a decision/branch point.
 *
 * Supports two modes:
 * - Design mode (no status): Purple styling with delete toolbar
 * - Run mode (with status): Status-based coloring
 */
import { memo, useCallback, useMemo } from 'react';
import { Position } from '@xyflow/react';
import { GitBranch } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import { getStatusStyle } from './nodeStatus';
import { PortHandle } from './PortHandle';
import type { NodeProps, ForkNodeData } from './types';

export const ForkNode = memo(function ForkNode({ id, data, selected }: NodeProps<ForkNodeData>) {
  // Extract callbacks to avoid dependency on entire data object
  const onDuplicateFn = data.onDuplicate;
  const onDeleteFn = data.onDelete;
  const status = data.status;
  const usedOutcome = data.usedOutcome;
  const isReached = data.isReached;
  const statusStyle = getStatusStyle(status);
  const isRunMode = !!status;

  const handleDuplicate = useCallback(() => {
    onDuplicateFn?.(id);
  }, [id, onDuplicateFn]);

  const handleDelete = useCallback(() => {
    onDeleteFn?.(id);
  }, [id, onDeleteFn]);

  // Input handle class - grey if not reached in run mode
  const inputHandleClass = useMemo(() => {
    const base = '!bg-purple-500 !border-purple-600 !w-4 !h-4';
    const grey = '!bg-gray-300 !border-gray-400 !w-4 !h-4';
    if (isRunMode) {
      return isReached ? base : grey;
    }
    return base;
  }, [isRunMode, isReached]);

  // Handle classes based on whether they're used in run mode
  // Logic: In run mode, handles are only colored when fork was executed
  const forkHandleClass = useMemo(() => {
    const base = '!bg-purple-500 !border-purple-600 !w-4 !h-4';
    const grey = '!bg-gray-300 !border-gray-400 !w-4 !h-4';
    if (isRunMode) {
      return usedOutcome === 'fork' ? base : grey;
    }
    return base;
  }, [isRunMode, usedOutcome]);

  // Compute container classes based on mode
  const containerClasses = useMemo(() => {
    const base = 'relative w-10 h-10 transform rotate-45 border-2 transition-colors cursor-pointer';

    if (statusStyle) {
      // Run mode: status-based styling
      return `${base} ${statusStyle.bg} ${statusStyle.border} ${selected ? `ring-2 ${statusStyle.ring}` : ''}`;
    }

    // Design mode: purple styling
    return `${base} bg-purple-100 ${selected ? 'border-purple-600 ring-2 ring-purple-200' : 'border-purple-400'}`;
  }, [statusStyle, selected]);

  return (
    <div className={containerClasses} title="Fork - splits execution into parallel branches">
      {/* Toolbar when selected - only delete, no edit needed (design mode only) */}
      {!isRunMode && selected && (
        <div className="absolute -top-8 left-1/2 -translate-x-1/2 transform -rotate-45">
          <NodeToolbar onDuplicate={handleDuplicate} onDelete={handleDelete} canDelete={true} />
        </div>
      )}

      {/* Content rotated back - just icon */}
      <div className="absolute inset-0 flex items-center justify-center transform -rotate-45">
        <GitBranch className={`w-4 h-4 ${statusStyle?.text || 'text-purple-600'}`} />
      </div>

      {/* Input handle (left tip of diamond) */}
      <PortHandle
        type="target"
        position={Position.Left}
        className={inputHandleClass}
        style={{
          left: '-7px',
          top: '50%',
          transform: 'translateY(-50%) rotate(-45deg)',
        }}
      />

      {/* Output handle for 'fork' outcome (right tip of diamond) */}
      <PortHandle
        type="source"
        position={Position.Right}
        id="fork"
        className={forkHandleClass}
        style={{
          right: '-7px',
          top: '50%',
          transform: 'translateY(-50%) rotate(-45deg)',
        }}
      />
    </div>
  );
});
