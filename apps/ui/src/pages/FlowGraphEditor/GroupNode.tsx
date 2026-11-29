// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Group Node component for the flow graph editor
 *
 * Represents a visual container that groups related nodes together.
 * Groups are purely visual (runtime ignores them).
 */
import { memo, useCallback } from 'react';
import { NodeResizer } from '@xyflow/react';
import { Layers } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import type { NodeProps, GroupNodeData } from './types';

export const GroupNode = memo(function GroupNode({ id, data, selected }: NodeProps<GroupNodeData>) {
  // Extract callbacks to avoid dependency on entire data object
  const onEditFn = data.onEdit;
  const onDuplicateFn = data.onDuplicate;
  const onDeleteFn = data.onDelete;

  const handleEdit = useCallback(() => {
    onEditFn?.(id);
  }, [id, onEditFn]);

  const handleDuplicate = useCallback(() => {
    onDuplicateFn?.(id);
  }, [id, onDuplicateFn]);

  const handleDelete = useCallback(() => {
    onDeleteFn?.(id);
  }, [id, onDeleteFn]);

  return (
    <div
      className={`
        relative min-w-[200px] min-h-[150px] w-full h-full
        bg-slate-50/50 border-2 border-dashed rounded-lg
        ${selected ? 'border-slate-500 ring-2 ring-slate-200' : 'border-slate-300'}
        transition-colors
      `}
      style={{ padding: '2rem 1rem 1rem 1rem' }}
    >
      {/* Resizer for adjusting group size - always active when selected */}
      {selected && (
        <NodeResizer
          minWidth={200}
          minHeight={150}
          lineClassName="!border-slate-400"
          handleClassName="!bg-slate-500 !border-slate-600 !w-4 !h-4"
        />
      )}

      {/* Toolbar when selected - positioned top right like other nodes */}
      {selected && (
        <NodeToolbar
          onEdit={handleEdit}
          onDuplicate={handleDuplicate}
          onDelete={handleDelete}
          canDelete={true}
        />
      )}

      {/* Group header */}
      <div className="absolute top-0 left-0 right-0 px-2 py-1 bg-slate-100 rounded-t-lg border-b border-slate-200 flex items-center gap-2">
        <Layers className="w-4 h-4 text-slate-500" />
        <span className="text-sm font-medium text-slate-700 truncate">{data.name || 'Group'}</span>
      </div>

      {/* Helper text */}
      <div className="mt-6 text-xs text-slate-400 text-center">Drop nodes here to group</div>
    </div>
  );
});
