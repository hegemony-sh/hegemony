// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Loop head node — rendered as a resizable CONTAINER (like a group) that wraps
 * the loop body. Body nodes become children (parentId) so they visually sit
 * inside the frame and move with it, matching the "group-like loop" mental
 * model. The container input plus the exit outcomes (done, max_iterations)
 * live on the header bar at the top of the frame — a normal-z strip that body
 * nodes (positioned below it) never overlap, so the handles stay clickable.
 * The `iterate` outcome is an internal "start" port INSIDE the frame, and the
 * body terminates at a docked Loop End "end" port (auto-created with the
 * loop) — so the whole body reads start → … → end within the container.
 *
 * IMPORTANT: visual containment (parentId/scope_id) is cosmetic. What actually
 * runs in the loop is defined by the graph wiring (iterate → … → loop_end), so
 * the engine's body membership is computed from reachability, never from the
 * frame. The frame is a convenience for organizing the canvas.
 */
import { memo, useCallback, useMemo } from 'react';
import { Handle, NodeResizer, Position, useStore, type ReactFlowState } from '@xyflow/react';
import { Repeat } from 'lucide-react';
import { useCountdownSeconds } from '@/lib/useCountdown';
import { NodeToolbar } from './NodeToolbar';
import { getStatusStyle, isRunningStatus } from './nodeStatus';
import { PortHandle } from './PortHandle';
import type { NodeProps, LoopNodeData } from './types';

// Height of the header strip that carries the title + handles. Body children
// are dropped below this, so they never occlude the handles. Tall enough that
// all three stacked output handles (centers at 8/20/32) sit fully inside it.
const HEADER_H = 40;

function loopSummary(data: LoopNodeData): string {
  const parallel = (data.max_parallel_iterations ?? 1) > 1;
  const suffix = parallel ? ` · ${data.max_parallel_iterations} at a time` : '';
  switch (data.loop_mode) {
    case 'count':
      return `repeat ${data.count ?? 0}×${suffix}`;
    case 'for_each':
      return `for each ${data.items_expr || '…'}${suffix}`;
    case 'until':
      return `until ${data.condition || '…'}`;
    case 'while':
    default:
      return `while ${data.condition || '…'}`;
  }
}

export const LoopNode = memo(function LoopNode({ id, data, selected }: NodeProps<LoopNodeData>) {
  const onEditFn = data.onEdit;
  const onDuplicateFn = data.onDuplicate;
  const onDeleteFn = data.onDelete;
  const status = data.status;
  const usedOutcome = data.usedOutcome;
  const isReached = data.isReached;
  const statusStyle = getStatusStyle(status);
  const isRunning = isRunningStatus(status);
  const isRunMode = !!status;

  const handleEdit = useCallback(() => onEditFn?.(id), [id, onEditFn]);
  const handleDuplicate = useCallback(() => onDuplicateFn?.(id), [id, onDuplicateFn]);
  const handleDelete = useCallback(() => onDeleteFn?.(id), [id, onDeleteFn]);

  // The frame can never be resized smaller than the bounding box of its body
  // children (child positions are parent-relative, which is exactly the min
  // interior size) — shrinking past them would visually orphan the body.
  const CHILD_PAD = 16;
  const minSize = useStore(
    useCallback(
      (s: ReactFlowState) => {
        let w = 320;
        let h = 180;
        for (const n of s.nodes) {
          if (n.parentId !== id) continue;
          // The docked end port re-docks to the bottom-right corner after every
          // resize; letting it constrain the bounding box would keep the minimum
          // permanently larger than the current frame, making it unshrinkable.
          if (n.type === 'loopEndNode') continue;
          const nw = n.measured?.width ?? n.width ?? 160;
          const nh = n.measured?.height ?? n.height ?? 40;
          w = Math.max(w, n.position.x + nw + CHILD_PAD);
          h = Math.max(h, n.position.y + nh + CHILD_PAD);
        }
        return { w, h };
      },
      [id],
    ),
    (a, b) => a.w === b.w && a.h === b.h,
  );

  const getHandleClass = useCallback(
    (handleId: string, activeColor: string, activeBorder: string) => {
      const base = '!w-3.5 !h-3.5';
      if (isRunMode && usedOutcome !== handleId) {
        return `${base} !bg-gray-300 !border-gray-400`;
      }
      return `${base} ${activeColor} ${activeBorder}`;
    },
    [isRunMode, usedOutcome],
  );

  const frameClasses = useMemo(() => {
    const base =
      'relative w-full h-full min-w-[320px] min-h-[180px] rounded-lg border-2 border-dashed transition-colors';
    if (statusStyle) {
      return `${base} ${statusStyle.bg} ${statusStyle.border} ${selected ? `ring-2 ${statusStyle.ring}` : ''}`;
    }
    return `${base} bg-indigo-50/30 ${selected ? 'border-indigo-500 ring-2 ring-indigo-200' : 'border-indigo-300'}`;
  }, [statusStyle, selected]);

  const iterationBadge =
    isRunMode && typeof status?.loopIteration === 'number'
      ? status.loopInFlight
        ? `${status.loopIteration} done · ${status.loopInFlight} running`
        : `${status.loopIteration} iteration(s)`
      : undefined;

  // Live countdown while the loop sleeps between iterations: the engine stamps
  // waiting_until on the loop's StepRun before its durable timer, and the
  // follow-up per-iteration update clears it once the body resumes.
  const waitRemaining = useCountdownSeconds(
    isRunMode ? status?.waitingUntil : undefined,
    status?.waitingDelaySec,
  );

  return (
    <div className={frameClasses} style={{ paddingTop: HEADER_H }}>
      {/* Resizer (design mode only) — min size tracks the body children */}
      {selected && !isRunMode && (
        <NodeResizer
          minWidth={minSize.w}
          minHeight={minSize.h}
          lineClassName="!border-indigo-400"
          handleClassName="!bg-indigo-500 !border-indigo-600 !w-3 !h-3"
        />
      )}

      {/* Toolbar */}
      {selected && !isRunMode && (
        <NodeToolbar onEdit={handleEdit} onDuplicate={handleDuplicate} onDelete={handleDelete} />
      )}

      {isRunning && (
        <div className="absolute -top-1 -right-1 w-3 h-3 bg-indigo-500 rounded-full animate-pulse z-10" />
      )}

      {/* Header strip (title + handles live here) */}
      <div
        className="absolute top-0 left-0 right-0 flex items-center gap-2 px-3 rounded-t-lg border-b border-indigo-200 bg-indigo-100/70"
        style={{ height: HEADER_H }}
      >
        <Repeat className={`w-4 h-4 shrink-0 ${statusStyle?.text || 'text-indigo-600'}`} />
        <span
          className={`text-sm font-medium truncate ${statusStyle?.text || 'text-indigo-700'}`}
          title={data.name}
        >
          {data.name}
        </span>
        <span className="text-[11px] text-indigo-700/80 truncate" title={loopSummary(data)}>
          · {loopSummary(data)}
        </span>
        {(iterationBadge || waitRemaining != null) && (
          <span className="ml-auto flex items-center gap-1.5 shrink-0">
            {waitRemaining != null && (
              <span className="rounded-full border border-amber-300 bg-amber-100 px-2 py-0.5 text-[11px] font-semibold text-amber-700 tabular-nums">
                next try in {waitRemaining}s
              </span>
            )}
            {iterationBadge && (
              <span className="rounded-full bg-indigo-200/80 px-2 py-0.5 text-[11px] font-semibold text-indigo-800">
                {iterationBadge}
              </span>
            )}
          </span>
        )}
      </div>

      {/* Body drop hint (design mode, when the frame looks empty) */}
      {!isRunMode && (
        <div className="pointer-events-none absolute inset-x-0 bottom-2 text-center text-[10px] text-indigo-400/70">
          drop the loop body here · wire start → … → end
        </div>
      )}

      {/* End-port recovery: the docked end is created with the loop, but it
          can be deleted (or missing in an imported graph). Without it the
          body cannot terminate, so surface the problem where it lives. */}
      {!isRunMode && data.hasEnd === false && (
        <button
          type="button"
          className="absolute bottom-2 right-2 rounded-full border border-amber-400 bg-amber-50 px-2 py-0.5 text-[10px] font-medium text-amber-700 hover:bg-amber-100"
          onClick={(e) => {
            e.stopPropagation();
            data.onRestoreEnd?.(id);
          }}
          title="This loop has no end port, so its body cannot terminate. Click to restore it."
        >
          ⚠ restore end port
        </button>
      )}

      {/* Internal body-start port: the `iterate` outcome originates INSIDE the
          frame, so the body visually begins at the container edge instead of
          the outcome leaving the header and re-entering. */}
      <div
        className="absolute flex items-center rounded-full border border-indigo-300 bg-indigo-100/80 py-0.5 pl-2 pr-1"
        style={{ left: 8, top: HEADER_H + 10 }}
        title="Body start — wire to the first node of the loop body"
      >
        <span className="mr-1 text-[10px] font-medium text-indigo-700">start</span>
        <Handle
          type="source"
          position={Position.Right}
          id="iterate"
          className={`!relative !top-0 !-translate-y-0 !translate-x-1/2 ${getHandleClass('iterate', '!bg-indigo-500', '!border-indigo-600')}`}
        />
      </div>

      {/* Input handle — centered on the left side of the frame */}
      <PortHandle
        type="target"
        position={Position.Left}
        className={
          isRunMode && !isReached
            ? '!bg-gray-300 !border-gray-400 !w-4 !h-4'
            : '!bg-muted-foreground !border-border !w-4 !h-4'
        }
      />

      {/* Exit handles — centered on the right side of the frame (only
          outcomes that LEAVE the container live outside; `iterate` is the
          internal start port above). Side centers keep them well clear of the
          selection toolbar at the top-right corner. */}
      <PortHandle
        type="source"
        position={Position.Right}
        id="done"
        title="Done — loop finished"
        style={{ top: 'calc(50% - 12px)' }}
        className={getHandleClass('done', '!bg-green-500', '!border-green-600')}
      />
      <PortHandle
        type="source"
        position={Position.Right}
        id="max_iterations"
        title="Max iterations reached (optional)"
        style={{ top: 'calc(50% + 12px)' }}
        className={getHandleClass('max_iterations', '!bg-amber-500', '!border-amber-600')}
      />
    </div>
  );
});
