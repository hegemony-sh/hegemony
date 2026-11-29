// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SectionNode — a React Flow group node that visually contains field nodes.
 *
 * React Flow parent/child rules that must hold:
 *  - Section is a normal node (type: 'section') rendered BEFORE children in the array
 *  - Child field nodes carry parentId + extent: 'parent'
 *  - Children's positions are relative to the parent's top-left
 *  - NodeResizer handles resizing; width/height drive the visual size
 *
 * Drag-to-assign: handled in FlowInterfaceBuilder.onDrop by hit-testing
 * the section bounds before creating the field node.
 */

import { NodeResizer, type NodeProps } from '@xyflow/react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { useState } from 'react';

import { NodeToolbar } from '../FlowGraphEditor/NodeToolbar';

export function SectionNode({ id, data, selected, width, height }: NodeProps) {
  const [collapsed, setCollapsed] = useState(false);
  const label = (data?.label as string) || 'Section';
  const description = data?.description as string | undefined;
  const onDeleteFn = data?.onDelete as ((id: string) => void) | undefined;
  const onEditFn = data?.onEdit as ((id: string) => void) | undefined;
  const onDuplicateFn = data?.onDuplicate as ((id: string) => void) | undefined;

  return (
    <>
      <NodeResizer
        minWidth={280}
        minHeight={100}
        isVisible={selected}
        lineClassName="!border-border"
        handleClassName="!bg-background !border-border !rounded-sm"
      />
      {selected && (
        <NodeToolbar
          onEdit={onEditFn ? () => onEditFn(id) : undefined}
          onDuplicate={onDuplicateFn ? () => onDuplicateFn(id) : undefined}
          onDelete={onDeleteFn ? () => onDeleteFn(id) : undefined}
        />
      )}
      <div
        style={{ width: width ?? 480, height: collapsed ? 'auto' : (height ?? 220) }}
        className={`rounded-xl border-2 flex flex-col overflow-hidden ${
          selected ? 'border-primary/60 shadow-sm ring-1 ring-primary/20' : 'border-border'
        } bg-muted/20`}
      >
        {/* Header — pointer-events: auto so it can be dragged/clicked */}
        <div
          className="flex items-center gap-2 px-3 py-2 cursor-grab active:cursor-grabbing select-none shrink-0"
          style={{ pointerEvents: 'all' }}
        >
          <button
            type="button"
            className="nodrag p-0 flex-shrink-0 text-muted-foreground hover:text-foreground"
            onClick={() => setCollapsed((c) => !c)}
            aria-label="Toggle section"
          >
            {collapsed ? <ChevronRight className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
          </button>
          <span className="flex-1 text-sm font-semibold text-foreground truncate">{label}</span>
        </div>

        {/* Description */}
        {description && !collapsed && (
          <p
            className="px-3 pb-1 text-xs text-muted-foreground shrink-0"
            style={{ pointerEvents: 'none' }}
          >
            {description}
          </p>
        )}

        {/* Drop zone — pointer-events: none so edge labels above it stay clickable */}
        {!collapsed && <div className="flex-1 nodrag" style={{ pointerEvents: 'none' }} />}
      </div>
    </>
  );
}
