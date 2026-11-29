// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Branch Node component for the flow graph editor and run visualization
 *
 * Conditional routing: an ordered list of cases (if/elif) plus a fixed Else
 * handle and a subtle Error handle. Each case renders as a labeled row with
 * its own source handle on the right; the handle id is the stable outcome
 * string `case:<case_id>` so renaming a case label never breaks edges.
 *
 * Supports two modes:
 * - Design mode (no status): Amber styling with edit/duplicate/delete toolbar
 * - Run mode (with status): Status-based coloring; the fired outcome handle
 *   stays colored while all other handles turn grey (usedOutcome mechanic)
 */
import { memo, useCallback, useMemo } from 'react';
import { Position } from '@xyflow/react';
import { Split, AlertTriangle } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import {
  STACKED_HANDLE_BASE as HANDLE_BASE,
  STACKED_HANDLE_PLACEMENT,
  getStatusStyle,
  isRunningStatus,
} from './nodeStatus';
import { PortHandle } from './PortHandle';
import { caseOutcome } from './types';
import type { NodeProps, BranchNodeData } from './types';

export const BranchNode = memo(function BranchNode({
  id,
  data,
  selected,
}: NodeProps<BranchNodeData>) {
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
  const cases = data.cases ?? [];
  const isValueMode = data.branch_mode === 'value';

  const handleEdit = useCallback(() => {
    onEditFn?.(id);
  }, [id, onEditFn]);

  const handleDuplicate = useCallback(() => {
    onDuplicateFn?.(id);
  }, [id, onDuplicateFn]);

  const handleDelete = useCallback(() => {
    onDeleteFn?.(id);
  }, [id, onDeleteFn]);

  // In run mode only the fired outcome keeps its color; the rest turn grey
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

    // Design mode: amber styling (matches the amber case-edge color)
    return `${base} bg-background ${selected ? 'border-amber-500 ring-2 ring-amber-200' : 'border-amber-300'}`;
  }, [statusStyle, selected]);

  const headerClasses = useMemo(() => {
    if (statusStyle) {
      return `flex items-center gap-2 px-3 py-2 border-b ${statusStyle.border} rounded-t-lg`;
    }
    return 'flex items-center gap-2 px-3 py-2 border-b border-amber-200 bg-amber-50 rounded-t-lg';
  }, [statusStyle]);

  return (
    <div className={containerClasses}>
      {/* Running indicator */}
      {isRunning && (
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
        <Split className={`w-4 h-4 ${statusStyle?.text || 'text-amber-600'}`} />
        <span className={`font-medium text-sm truncate ${statusStyle?.text || 'text-amber-700'}`}>
          {data.name}
        </span>
        {isValueMode && (
          <span className="text-[10px] uppercase tracking-wide text-muted-foreground ml-auto">
            switch
          </span>
        )}
      </div>

      {/* Case rows - each row carries its own source handle on the right */}
      <div className="py-1.5 space-y-0.5">
        {cases.map((branchCase) => {
          const outcome = caseOutcome(branchCase.id);
          return (
            <div key={branchCase.id} className="flex items-center justify-end gap-1.5 pl-3">
              <span
                className="text-xs text-muted-foreground truncate max-w-[140px]"
                title={isValueMode ? `= ${branchCase.equals ?? ''}` : (branchCase.when ?? '')}
              >
                {branchCase.label}
              </span>
              <PortHandle
                type="source"
                position={Position.Right}
                id={outcome}
                placementClassName={STACKED_HANDLE_PLACEMENT}
                className={getHandleClass(outcome, '!bg-amber-500', '!border-amber-600')}
                title={branchCase.label}
              />
            </div>
          );
        })}

        {/* Else row (always present) */}
        <div className="flex items-center justify-end gap-1.5 pl-3">
          <span className="text-xs italic text-muted-foreground">Else</span>
          <PortHandle
            type="source"
            position={Position.Right}
            id="else"
            placementClassName={STACKED_HANDLE_PLACEMENT}
            className={getHandleClass('else', '!bg-slate-500', '!border-slate-600')}
            title="Else - no case matched"
          />
        </div>

        {/* Error row (optional wiring; unwired = run fails on expression error) */}
        <div className="flex items-center justify-end gap-1.5 pl-3">
          <span className="text-[11px] italic text-muted-foreground/70 flex items-center gap-0.5">
            <AlertTriangle className="w-2.5 h-2.5" />
            Error
          </span>
          <PortHandle
            type="source"
            position={Position.Right}
            id="error"
            placementClassName={STACKED_HANDLE_PLACEMENT}
            className={getHandleClass('error', '!bg-red-500', '!border-red-600')}
            title="Error - expression evaluation failed"
          />
        </div>
      </div>
    </div>
  );
});
