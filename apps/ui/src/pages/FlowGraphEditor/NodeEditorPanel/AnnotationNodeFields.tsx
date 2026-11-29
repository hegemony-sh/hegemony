// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * AnnotationNodeFields - the editor fields for a canvas note.
 *
 * A note is Markdown text and a colour. It documents the flow next to its
 * steps and has no effect on a run.
 */

import { MarkdownNoteEditor } from '@/components/MarkdownNoteEditor';
import { SafeMarkdown } from '@/components/SafeMarkdown';
import { cn } from '@/lib/utils';
import { ANNOTATION_COLOR_CLASSES } from '../AnnotationNode';
import { ANNOTATION_COLORS, ANNOTATION_TEXT_MAX_LENGTH } from '../mapping';
import type { AnnotationNodeData, FlowGraphNodeData } from '../types';
import { EmptyValue, useReadOnlyMode } from './readOnly';

export function AnnotationNodeFields({
  nodeId,
  data,
  onUpdate,
}: {
  nodeId: string;
  data: AnnotationNodeData;
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
}) {
  const readOnly = useReadOnlyMode();
  const text = data.text ?? '';

  if (readOnly) {
    return (
      <div className="space-y-0.5">
        <p className="text-xs font-medium text-muted-foreground">Text</p>
        {text.trim() ? <SafeMarkdown markdown={text} /> : <EmptyValue />}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <MarkdownNoteEditor
        id="note-text"
        label="Text"
        value={text}
        maxLength={ANNOTATION_TEXT_MAX_LENGTH}
        height={260}
        placeholder="Explain what this part of the flow does…"
        onChange={(value) => onUpdate(nodeId, { text: value })}
      />

      <div className="space-y-1.5">
        <p className="text-sm font-medium" id="note-color-label">
          Colour
        </p>
        <div role="radiogroup" aria-labelledby="note-color-label" className="flex gap-2">
          {ANNOTATION_COLORS.map((color) => {
            const active = (data.color ?? 'yellow') === color;
            return (
              <button
                key={color}
                type="button"
                role="radio"
                aria-checked={active}
                aria-label={color}
                title={color}
                onClick={() => onUpdate(nodeId, { color })}
                // The ring marks the chosen colour; a check mark on top would
                // lack contrast on some of the solid swatches.
                className={cn(
                  'h-7 w-7 rounded-full border-2 border-background',
                  ANNOTATION_COLOR_CLASSES[color].swatch,
                  active && 'ring-2 ring-primary ring-offset-2 ring-offset-background',
                )}
              />
            );
          })}
        </div>
      </div>

      <p className="text-xs text-muted-foreground">
        Notes are only for people reading the flow. They do not change how it runs.
      </p>
    </div>
  );
}
