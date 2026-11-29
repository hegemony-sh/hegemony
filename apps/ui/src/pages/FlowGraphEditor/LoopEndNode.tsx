// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Loop end node — the docked "end" port of a loop container. The body
 * converges here and the engine routes the token back to the paired loop head
 * (loop_ref) implicitly. Rendered as a compact pill (it is auto-created inside
 * the loop frame as its child), with a single input and no outgoing handles.
 */
import { memo, useCallback, useMemo } from 'react';
import { Position } from '@xyflow/react';
import { CornerDownLeft } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import { getStatusStyle } from './nodeStatus';
import { PortHandle } from './PortHandle';
import type { NodeProps, LoopEndNodeData } from './types';

export const LoopEndNode = memo(function LoopEndNode({
  id,
  data,
  selected,
}: NodeProps<LoopEndNodeData>) {
  const onDeleteFn = data.onDelete;
  const status = data.status;
  const isReached = data.isReached;
  const statusStyle = getStatusStyle(status);
  const isRunMode = !!status;

  const handleDelete = useCallback(() => onDeleteFn?.(id), [id, onDeleteFn]);

  const containerClasses = useMemo(() => {
    const base = 'rounded-full border py-0.5 pl-1 pr-2 relative transition-colors';
    if (statusStyle) {
      return `${base} ${statusStyle.bg} ${statusStyle.border} ${selected ? `ring-2 ${statusStyle.ring}` : ''}`;
    }
    return `${base} bg-indigo-100/80 ${selected ? 'border-indigo-500 ring-2 ring-indigo-200' : 'border-indigo-300'}`;
  }, [statusStyle, selected]);

  const unpaired = !data.loop_ref;

  return (
    <div
      className={containerClasses}
      title={
        unpaired
          ? `${data.name} — not paired with a loop; delete it and use the loop frame's "restore end port" chip`
          : `${data.name} → back to ${data.loop_ref}`
      }
    >
      {!isRunMode && selected && <NodeToolbar onDelete={handleDelete} />}
      <div className="flex items-center gap-1">
        <PortHandle
          type="target"
          position={Position.Left}
          placementClassName="!relative !top-0 !-translate-y-0 !-translate-x-1/2"
          className={`!w-3 !h-3 ${
            isRunMode && !isReached
              ? '!bg-gray-300 !border-gray-400'
              : '!bg-indigo-400 !border-indigo-500'
          }`}
        />
        <span className={`text-[10px] font-medium ${statusStyle?.text || 'text-indigo-700'}`}>
          end
        </span>
        <CornerDownLeft className={`w-3 h-3 ${statusStyle?.text || 'text-indigo-600'}`} />
        {unpaired && <span className="text-[10px] text-amber-600">unpaired</span>}
      </div>
    </div>
  );
});
