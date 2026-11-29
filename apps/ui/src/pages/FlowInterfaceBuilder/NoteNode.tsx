// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * NoteNode — a display-only instruction block in the form builder.
 *
 * The note's heading (`data.label`) and Markdown body (`data.description`)
 * appear in the run form at the note's canvas position, in a row of its own.
 * A note never carries a value, so it has no handles: conditions and option
 * filters cannot attach to it. Like a field, it belongs to the section it is
 * dropped in.
 */

import { NodeResizer, type NodeProps } from '@xyflow/react';
import { StickyNote } from 'lucide-react';

import { SafeMarkdown } from '../../components/SafeMarkdown';
import { NodeToolbar } from '../FlowGraphEditor/NodeToolbar';

export const NOTE_DEFAULT_WIDTH = 320;
export const NOTE_DEFAULT_HEIGHT = 140;

export function NoteNode({ id, data, selected, width, height }: NodeProps) {
  const title = ((data?.label as string | undefined) ?? '').trim();
  const text = ((data?.description as string | undefined) ?? '').trim();
  const onDeleteFn = data?.onDelete as ((id: string) => void) | undefined;
  const onEditFn = data?.onEdit as ((id: string) => void) | undefined;
  const onDuplicateFn = data?.onDuplicate as ((id: string) => void) | undefined;

  return (
    <>
      <NodeResizer
        minWidth={160}
        minHeight={60}
        isVisible={selected && Boolean(onEditFn)}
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
        role="note"
        aria-label={title || 'Note'}
        style={{ width: width ?? NOTE_DEFAULT_WIDTH, height: height ?? NOTE_DEFAULT_HEIGHT }}
        className={`flex cursor-grab flex-col overflow-hidden rounded-lg border border-dashed bg-card active:cursor-grabbing ${
          selected ? 'border-primary/60 ring-1 ring-primary/20' : 'border-border'
        }`}
      >
        <div className="flex shrink-0 items-center gap-1.5 px-3 pt-2 text-xs font-medium text-muted-foreground">
          <StickyNote className="h-3.5 w-3.5" />
          <span className="truncate">{title || 'Note'}</span>
        </div>
        {/* `nowheel` lets a long note scroll without zooming the canvas. The
          body stays draggable, so the note moves from anywhere; a click
          without movement still follows a link. */}
        <div className="nowheel min-h-0 flex-1 overflow-y-auto px-3 pb-2 pt-1">
          {text ? (
            <SafeMarkdown markdown={text} className="space-y-1 text-xs leading-snug" />
          ) : (
            <p className="text-xs italic text-muted-foreground">
              Shown to the person filling in the form
            </p>
          )}
        </div>
      </div>
    </>
  );
}
