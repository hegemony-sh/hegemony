// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Start Node component for the flow graph editor and run visualization
 *
 * Supports two modes:
 * - Design mode (no status): Indigo styling with edit toolbar
 * - Run mode (with status): Status-based coloring (usually always success)
 */
import { memo, useCallback, useMemo } from 'react';
import { Handle, Position } from '@xyflow/react';
import { Play } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import { getStatusStyle } from './nodeStatus';
import { PortHandle } from './PortHandle';
import type { NodeProps, StartNodeData } from './types';

export const StartNode = memo(function StartNode({ id, data, selected }: NodeProps<StartNodeData>) {
  // Extract callback to avoid dependency on entire data object
  const onEditFn = data.onEdit;
  const status = data.status;
  const usedOutcome = data.usedOutcome;
  const statusStyle = getStatusStyle(status);
  const isRunMode = !!status;

  const handleEdit = useCallback(() => {
    onEditFn?.(id);
  }, [id, onEditFn]);

  // Compute container classes based on mode
  const containerClasses = useMemo(() => {
    const base =
      'flex items-center gap-2 px-4 py-2 rounded-full relative border-2 transition-colors';

    if (statusStyle) {
      // Run mode: status-based styling
      return `${base} ${statusStyle.bg} ${statusStyle.border} ${selected ? `ring-2 ${statusStyle.ring}` : ''}`;
    }

    // Design mode: indigo styling
    return `${base} bg-indigo-100 ${selected ? 'border-indigo-600 ring-2 ring-indigo-200' : 'border-indigo-400'}`;
  }, [statusStyle, selected]);

  return (
    <div className={containerClasses}>
      {/* Toolbar when selected - no delete for start node (design mode only) */}
      {!isRunMode && selected && <NodeToolbar onEdit={handleEdit} canDelete={false} />}

      <Play className={`w-4 h-4 ${statusStyle?.text || 'text-indigo-600'}`} />
      <span className={`font-medium ${statusStyle?.text || 'text-indigo-700'}`}>{data.name}</span>

      {/* Output handle for 'start' outcome */}
      <PortHandle
        type="source"
        position={Position.Right}
        id="start"
        className={
          isRunMode && usedOutcome !== 'start'
            ? '!bg-gray-300 !border-gray-400 !w-4 !h-4'
            : '!bg-indigo-500 !border-indigo-600 !w-4 !h-4'
        }
      />

      {/* Invisible target for projected trigger edges only. Must stay
          non-connectable: nothing in the graph may target the start node. */}
      <Handle
        type="target"
        position={Position.Left}
        id="trigger-in"
        isConnectable={false}
        className="pointer-events-none! h-1! w-1! min-h-0! min-w-0! border-0! opacity-0!"
      />
    </div>
  );
});
