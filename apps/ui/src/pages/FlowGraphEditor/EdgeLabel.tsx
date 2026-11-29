// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Edge label shared by the editor and the read-only views.
 *
 * The label sits at the path midpoint plus an optional user offset
 * (`label_offset`), so it follows the edge when nodes move. Text keeps its
 * line breaks. In the editor the label can be dragged to move it and
 * double-clicked to edit; while editing, Enter saves, Shift+Enter adds a new
 * line and Escape cancels.
 */
import { useEffect, useRef, useState } from 'react';
import { useReactFlow } from '@xyflow/react';

import { clampOffset, labelAfterEdit } from './edgeLabels';
import type { EdgeWaypoint } from './types';

/**
 * Longest label the editor lets users type, so a label cannot swallow the
 * canvas. Enforced by the textarea only; the API stores longer labels as-is.
 */
export const MAX_EDGE_LABEL_LENGTH = 500;

const LABEL_CLASS =
  'text-xs leading-snug px-1.5 py-0.5 rounded border bg-background/90 shadow-sm ' +
  'whitespace-pre-line text-center max-w-[220px] break-words';

interface EdgeLabelProps {
  edgeId: string;
  /** The text the edge shows (its stored label, else its default). */
  text: string | undefined;
  /** The edge's default label, if it has one (branch/decision edges). */
  fallback?: string;
  /** Path midpoint in canvas coordinates. */
  x: number;
  y: number;
  offset?: EdgeWaypoint;
  zIndex?: React.CSSProperties['zIndex'];
  selected?: boolean;
  /** Start in edit mode (set by the "Add label" button). */
  editing?: boolean;
  onEditingChange?: (editing: boolean) => void;
  /** The new stored label; undefined stores none (the default shows, if any). */
  onTextChange?: (text: string | undefined) => void;
  onOffsetChange?: (offset: EdgeWaypoint | undefined) => void;
  onSelect?: () => void;
  /** Rendered just above the label (the selected edge's buttons). */
  toolbar?: React.ReactNode;
}

export function EdgeLabel({
  edgeId,
  text,
  fallback,
  x,
  y,
  offset,
  zIndex,
  selected = false,
  editing = false,
  onEditingChange,
  onTextChange,
  onOffsetChange,
  onSelect,
  toolbar,
}: EdgeLabelProps) {
  const { screenToFlowPosition } = useReactFlow();
  const [draft, setDraft] = useState(text ?? '');
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    base: EdgeWaypoint;
    moved: boolean;
  } | null>(null);

  useEffect(() => {
    if (!editing) return;
    setDraft(text ?? '');
    const el = textareaRef.current;
    if (el) {
      el.focus();
      el.select();
    }
  }, [editing, text]);

  const dx = offset?.x ?? 0;
  const dy = offset?.y ?? 0;
  const editable = !!onTextChange;
  const hasText = !!text && text.trim() !== '';

  if (!hasText && !editing && !toolbar) return null;

  const commit = () => {
    // Unchanged text is no edit; an empty or default text stores nothing,
    // except "" on a branch/decision edge (see labelAfterEdit). The draft is
    // not cut here: the textarea's maxLength stops new input, and cutting
    // would shorten an existing longer label the user never edited.
    const result = labelAfterEdit(draft, text, fallback);
    if (result.changed) onTextChange?.(result.label);
    onEditingChange?.(false);
  };

  const onPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!onOffsetChange || editing || e.button !== 0) return;
    e.stopPropagation();
    const p = screenToFlowPosition({ x: e.clientX, y: e.clientY });
    dragRef.current = {
      pointerId: e.pointerId,
      startX: p.x,
      startY: p.y,
      base: { x: dx, y: dy },
      moved: false,
    };
    e.currentTarget.setPointerCapture(e.pointerId);
  };

  const onPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== e.pointerId || !onOffsetChange) return;
    const p = screenToFlowPosition({ x: e.clientX, y: e.clientY });
    const mx = p.x - drag.startX;
    const my = p.y - drag.startY;
    if (!drag.moved && mx * mx + my * my < 9) return;
    drag.moved = true;
    onOffsetChange({
      x: clampOffset(Math.round(drag.base.x + mx)),
      y: clampOffset(Math.round(drag.base.y + my)),
    });
  };

  const onPointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== e.pointerId) return;
    dragRef.current = null;
    if (!drag.moved) onSelect?.();
  };

  return (
    <div
      style={{
        position: 'absolute',
        transform: `translate(-50%, -50%) translate(${x + dx}px,${y + dy}px)`,
        // Lift the label being worked on above the nodes it may overlap.
        zIndex: selected || editing ? 2000 : zIndex,
        pointerEvents: 'all',
      }}
      className="nodrag nopan"
    >
      {toolbar && (
        <div className="absolute bottom-full left-1/2 -translate-x-1/2 pb-1 flex items-center gap-1">
          {toolbar}
        </div>
      )}
      {editing ? (
        <textarea
          ref={textareaRef}
          data-testid={`${edgeId}-edge-label-input`}
          aria-label="Edge label"
          value={draft}
          maxLength={MAX_EDGE_LABEL_LENGTH}
          rows={Math.min(6, Math.max(1, draft.split('\n').length))}
          placeholder="Label…"
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            e.stopPropagation();
            // Enter/Escape while an input method composes a character belong
            // to the input method (e.g. confirming a Japanese word), not to us.
            if (e.nativeEvent.isComposing) return;
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault();
              commit();
            } else if (e.key === 'Escape') {
              e.preventDefault();
              onEditingChange?.(false);
            }
          }}
          onBlur={commit}
          className={`${LABEL_CLASS} block w-[180px] resize-none outline-none ring-2 ring-primary text-left`}
        />
      ) : (
        hasText && (
          <div
            data-testid={`${edgeId}-edge-label`}
            className={`${LABEL_CLASS} ${selected ? 'ring-2 ring-primary' : ''} ${
              onOffsetChange ? 'cursor-move' : ''
            }`}
            title={editable ? 'Drag to move, double-click to edit' : undefined}
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={onPointerUp}
            onPointerCancel={onPointerUp}
            onDoubleClick={(e) => {
              if (!editable) return;
              e.stopPropagation();
              onEditingChange?.(true);
            }}
          >
            {text}
          </div>
        )
      )}
    </div>
  );
}
