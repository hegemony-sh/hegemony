// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Terminal Node component for the flow graph editor and run visualization
 *
 * Displays the terminal name and uses the terminal status for styling.
 *
 * Supports two modes:
 * - Design mode (no status): Terminal type coloring (green/red)
 * - Run mode (with status): Greyed out if not reached, colored if reached
 */
import { memo, useCallback, useMemo } from 'react';
import { Position } from '@xyflow/react';
import { CheckCircle, XCircle } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import { PortHandle } from './PortHandle';
import type { NodeProps, TerminalNodeData, TerminalStatus } from './types';

// Only success and failure are valid terminal statuses
type ValidTerminalStatus = 'success' | 'failure';

const statusConfig: Record<
  ValidTerminalStatus,
  {
    border: string;
    borderSelected: string;
    bg: string;
    text: string;
    icon: typeof CheckCircle;
  }
> = {
  success: {
    border: 'border-green-400',
    borderSelected: 'border-green-600 ring-2 ring-green-200',
    bg: 'bg-green-100',
    text: 'text-green-700',
    icon: CheckCircle,
  },
  failure: {
    border: 'border-red-400',
    borderSelected: 'border-red-600 ring-2 ring-red-200',
    bg: 'bg-red-100',
    text: 'text-red-700',
    icon: XCircle,
  },
};

// Muted styling for terminals not yet reached in run mode
const pendingConfig = {
  border: 'border-gray-300',
  borderSelected: 'border-gray-400 ring-2 ring-gray-200',
  bg: 'bg-gray-100',
  text: 'text-gray-400',
};

export const TerminalNode = memo(function TerminalNode({
  id,
  data,
  selected,
}: NodeProps<TerminalNodeData>) {
  // Extract callbacks to refs for stable dependencies
  const onEditFn = data.onEdit;
  const onDuplicateFn = data.onDuplicate;
  const onDeleteFn = data.onDelete;
  const runStatus = data.status;
  const isReachedFromData = data.isReached;
  const isRunMode = !!runStatus;
  // In run mode, a terminal is "reached" if:
  // - isReached is explicitly true, OR
  // - runStatus exists and is not 'running' (i.e., the step completed - success or failure)
  // This ensures failure terminals also render as reached when the run fails to that terminal
  const isReached =
    isReachedFromData ??
    (runStatus ? runStatus.status !== 'running' && runStatus.status !== 'pending' : false);

  const handleEdit = useCallback(() => {
    onEditFn?.(id);
  }, [id, onEditFn]);

  const handleDuplicate = useCallback(() => {
    onDuplicateFn?.(id);
  }, [id, onDuplicateFn]);

  const handleDelete = useCallback(() => {
    onDeleteFn?.(id);
  }, [id, onDeleteFn]);

  // Normalize terminal_status
  const rawStatus: TerminalStatus = data.terminal_status || 'success';
  const terminalType: ValidTerminalStatus =
    rawStatus === 'success' || rawStatus === 'failure' ? rawStatus : 'failure';
  const config = statusConfig[terminalType];
  const Icon = config.icon;

  // Compute container classes based on mode
  const containerClasses = useMemo(() => {
    const base =
      'flex items-center gap-2 px-4 py-2 rounded-full border-2 relative cursor-pointer transition-colors';

    if (isRunMode) {
      // Run mode: show muted if not reached, colored if reached
      if (isReached) {
        return `${base} ${config.bg} ${selected ? config.borderSelected : config.border}`;
      }
      return `${base} ${pendingConfig.bg} ${selected ? pendingConfig.borderSelected : pendingConfig.border} opacity-60`;
    }

    // Design mode: always use terminal type color
    return `${base} ${config.bg} ${selected ? config.borderSelected : config.border}`;
  }, [isRunMode, isReached, config, selected]);

  // Text color based on mode
  const textColor = isRunMode && !isReached ? pendingConfig.text : config.text;

  return (
    <div className={containerClasses} title={`Terminal: ${data.name}`}>
      {/* Toolbar when selected and callbacks exist (design mode only) */}
      {!isRunMode && selected && (onEditFn || onDeleteFn) && (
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

      <Icon className={`w-4 h-4 ${textColor}`} />
      <span className={`font-medium ${textColor}`}>{data.name}</span>
    </div>
  );
});
