// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Annotation Node component for the flow graph editor
 *
 * A Markdown text note on the canvas (graph.annotations). Notes are purely
 * visual: they have no handles, take no edges, and the run engine never sees
 * them. Resizing and the toolbar are offered only where the canvas is
 * editable (the editor injects the callbacks; read-only canvases do not).
 */
import { memo, useCallback } from 'react';
import { NodeResizer } from '@xyflow/react';
import { SafeMarkdown } from '@/components/SafeMarkdown';
import { cn } from '@/lib/utils';
import { ANNOTATION_MIN_HEIGHT, ANNOTATION_MIN_WIDTH } from './mapping';
import { NodeToolbar } from './NodeToolbar';
import type { AnnotationNodeData, FlowAnnotationColor, NodeProps } from './types';

/**
 * Theme-token classes per note colour: the note's border, the tint laid over
 * its opaque card background (so the canvas grid never shows through), and
 * the solid swatch in the colour picker. The tokens carry light and dark mode.
 */
export const ANNOTATION_COLOR_CLASSES: Record<
  FlowAnnotationColor,
  { border: string; tint: string; swatch: string }
> = {
  yellow: { border: 'border-warning/50', tint: 'bg-warning/10', swatch: 'bg-warning' },
  blue: { border: 'border-info/50', tint: 'bg-info/10', swatch: 'bg-info' },
  green: { border: 'border-success/50', tint: 'bg-success/10', swatch: 'bg-success' },
  red: { border: 'border-destructive/50', tint: 'bg-destructive/10', swatch: 'bg-destructive' },
  gray: { border: 'border-border', tint: 'bg-muted', swatch: 'bg-muted-foreground' },
};

export const AnnotationNode = memo(function AnnotationNode({
  id,
  data,
  selected,
}: NodeProps<AnnotationNodeData>) {
  const onEditFn = data.onEdit;
  const onDuplicateFn = data.onDuplicate;
  const onDeleteFn = data.onDelete;
  const editable = Boolean(onEditFn);

  const handleEdit = useCallback(() => {
    onEditFn?.(id);
  }, [id, onEditFn]);

  const handleDuplicate = useCallback(() => {
    onDuplicateFn?.(id);
  }, [id, onDuplicateFn]);

  const handleDelete = useCallback(() => {
    onDeleteFn?.(id);
  }, [id, onDeleteFn]);

  const text = data.text?.trim() ?? '';
  const colors = ANNOTATION_COLOR_CLASSES[data.color] ?? ANNOTATION_COLOR_CLASSES.yellow;

  return (
    <div
      role="note"
      aria-label="Note"
      className={cn(
        'relative h-full w-full rounded-md border bg-card shadow-sm transition-shadow',
        colors.border,
        selected && editable && 'ring-2 ring-primary/30',
      )}
    >
      {selected && editable && (
        <NodeResizer
          minWidth={ANNOTATION_MIN_WIDTH}
          minHeight={ANNOTATION_MIN_HEIGHT}
          lineClassName="!border-primary/40"
          handleClassName="!bg-background !border-primary/60 !w-3 !h-3"
        />
      )}

      {selected && editable && (
        <NodeToolbar
          onEdit={handleEdit}
          onDuplicate={handleDuplicate}
          onDelete={handleDelete}
          canDelete={true}
        />
      )}

      {/* `nowheel` lets a long note scroll without zooming the canvas. */}
      <div
        className={cn('nowheel h-full overflow-y-auto rounded-[inherit] px-3 py-2', colors.tint)}
      >
        {text ? (
          <SafeMarkdown markdown={text} className="space-y-1 text-xs leading-snug" />
        ) : (
          <p className="text-xs italic text-muted-foreground">
            {editable ? 'Double-click to write a note' : 'Empty note'}
          </p>
        )}
      </div>
    </div>
  );
});
