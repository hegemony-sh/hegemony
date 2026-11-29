// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Decision Node component for the flow graph editor and run visualization
 *
 * A human gate like the approval node, but the person picks one of the
 * node's named options instead of approving or rejecting. Each option renders
 * as a labeled row with its own source handle `case:<option id>`, followed by
 * the Expired handle taken when nobody decides in time.
 *
 * Supports two modes:
 * - Design mode (no status): Sky styling with edit/duplicate/delete toolbar
 * - Run mode (with status): Status-based coloring; the chosen option's handle
 *   stays colored while all other handles turn grey (usedOutcome mechanic)
 */
import { memo, useCallback, useLayoutEffect, useMemo } from 'react';
import { Position, useUpdateNodeInternals } from '@xyflow/react';
import { Signpost, Clock } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import {
  STACKED_HANDLE_BASE as HANDLE_BASE,
  STACKED_HANDLE_PLACEMENT,
  getStatusStyle,
  isRunningStatus,
} from './nodeStatus';
import { PortHandle } from './PortHandle';
import { caseOutcome } from './types';
import type { NodeProps, DecisionNodeData } from './types';

export const DecisionNode = memo(function DecisionNode({
  id,
  data,
  selected,
}: NodeProps<DecisionNodeData>) {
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
  const options = data.options ?? [];
  const chosenLabel =
    usedOutcome?.startsWith('case:') &&
    options.find((o) => caseOutcome(o.id) === usedOutcome)?.label;

  // React Flow measures handles when a node mounts or resizes. An option id
  // edit renames a handle without resizing the node, so re-measure, or the
  // edge moved to the new handle id has nothing to attach to.
  const updateNodeInternals = useUpdateNodeInternals();
  const handleIds = options.map((o) => o.id).join('\n');
  useLayoutEffect(() => {
    updateNodeInternals(id);
  }, [handleIds, id, updateNodeInternals]);

  const handleEdit = useCallback(() => {
    onEditFn?.(id);
  }, [id, onEditFn]);

  const handleDuplicate = useCallback(() => {
    onDuplicateFn?.(id);
  }, [id, onDuplicateFn]);

  const handleDelete = useCallback(() => {
    onDeleteFn?.(id);
  }, [id, onDeleteFn]);

  // In run mode only the taken outcome keeps its color; the rest turn grey
  const getHandleClass = useCallback(
    (handleId: string, activeColor: string, activeBorder: string) => {
      if (isRunMode && usedOutcome !== handleId) {
        return `${HANDLE_BASE} !bg-gray-300 !border-gray-400`;
      }
      return `${HANDLE_BASE} ${activeColor} ${activeBorder}`;
    },
    [isRunMode, usedOutcome],
  );

  const containerClasses = useMemo(() => {
    const base = 'min-w-[180px] rounded-lg border-2 shadow-sm relative transition-colors';

    if (statusStyle) {
      // Run mode: status-based styling
      return `${base} ${statusStyle.bg} ${statusStyle.border} ${selected ? `ring-2 ${statusStyle.ring}` : ''}`;
    }

    // Design mode: sky styling (a human gate, told apart from approval's amber)
    return `${base} bg-background ${selected ? 'border-sky-500 ring-2 ring-sky-200' : 'border-sky-300'}`;
  }, [statusStyle, selected]);

  const headerClasses = useMemo(() => {
    if (statusStyle) {
      return `flex items-center gap-2 px-3 py-2 border-b ${statusStyle.border} rounded-t-lg`;
    }
    return 'flex items-center gap-2 px-3 py-2 border-b border-sky-200 bg-sky-50 rounded-t-lg dark:border-sky-900 dark:bg-sky-950/40';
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
        <Signpost className={`w-4 h-4 ${statusStyle?.text || 'text-sky-600 dark:text-sky-400'}`} />
        <span
          className={`font-medium text-sm truncate ${statusStyle?.text || 'text-sky-700 dark:text-sky-300'}`}
        >
          {data.name}
        </span>
      </div>

      {/* Run-mode status line */}
      {isRunMode && status && (
        <div className="px-3 pt-1.5">
          <span className={`text-xs ${statusStyle?.text || 'text-muted-foreground'}`}>
            {isWaiting ? 'Waiting for a decision...' : chosenLabel || status.status}
          </span>
        </div>
      )}

      {/* Option rows - each row carries its own source handle on the right */}
      <div className="py-1.5 space-y-0.5">
        {options.map((option) => {
          const outcome = caseOutcome(option.id);
          return (
            <div key={option.id} className="flex items-center justify-end gap-1.5 pl-3">
              <span className="text-xs text-muted-foreground truncate max-w-[140px]">
                {option.label}
              </span>
              <PortHandle
                type="source"
                position={Position.Right}
                id={outcome}
                placementClassName={STACKED_HANDLE_PLACEMENT}
                className={getHandleClass(outcome, '!bg-amber-500', '!border-amber-600')}
                title={option.label}
              />
            </div>
          );
        })}

        {/* Expired row (taken when the timeout passes without a decision) */}
        <div className="flex items-center justify-end gap-1.5 pl-3">
          <span className="text-[11px] italic text-muted-foreground/70 flex items-center gap-0.5">
            <Clock className="w-2.5 h-2.5" />
            Expired
          </span>
          <PortHandle
            type="source"
            position={Position.Right}
            id="expired"
            placementClassName={STACKED_HANDLE_PLACEMENT}
            className={getHandleClass('expired', '!bg-amber-500', '!border-amber-600')}
            title="Expired - nobody decided before the timeout"
          />
        </div>
      </div>
    </div>
  );
});
