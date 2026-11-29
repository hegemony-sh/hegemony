// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ResizableContent — the centered main-content column with user-adjustable width.
 *
 * Grab handles on both edges widen or narrow the column symmetrically, so it
 * always stays centered. The chosen width is persisted in localStorage (per
 * browser, like the sidebar collapse preference) and applies to every page.
 * Because the width is applied as `max-width`, the column still shrinks with
 * the viewport when the window gets smaller.
 *
 * Each handle shows a small three-dot grip at all times so users can find it;
 * the full-height edge line appears on hover, focus, or while dragging.
 *
 * Handles also support keyboard resizing (arrow keys) and reset to the default
 * width on double-click.
 */
import * as React from 'react';

import { useLocalStorage } from '@/lib/hooks/useLocalStorage';
import { cn } from '@/lib/utils';

/** Default column width — matches Tailwind's `max-w-7xl`, the previous fixed width. */
const defaultMaxWidthPx = 1280;
/** Narrowest the user can make the column. */
const minMaxWidthPx = 1024;
/** Widest stored value (4K width) — the visible pane width caps it further. */
const maxMaxWidthPx = 3840;
/** Width change per arrow-key press on a focused handle. */
const keyboardStepPx = 64;

interface DragState {
  pointerId: number;
  startX: number;
  startWidth: number;
  side: 'left' | 'right';
  /** Width previewed during the drag; committed to state/storage on release. */
  previewWidth?: number;
}

interface ResizableContentProps {
  children: React.ReactNode;
}

export function ResizableContent({ children }: ResizableContentProps) {
  const [maxWidth, setMaxWidth] = useLocalStorage<number>('content-max-width', defaultMaxWidthPx);
  const containerRef = React.useRef<HTMLDivElement>(null);
  const dragRef = React.useRef<DragState | null>(null);
  const [isDragging, setIsDragging] = React.useState(false);

  // Clamp to the width actually available in the scroll pane so the stored
  // value never outgrows what dragging can visibly change.
  const clampWidth = React.useCallback((width: number) => {
    const available = containerRef.current?.parentElement?.clientWidth ?? maxMaxWidthPx;
    return Math.round(Math.min(Math.max(width, minMaxWidthPx), Math.min(available, maxMaxWidthPx)));
  }, []);

  // Keyboard resize is based on the rendered width, not the stored one, so the
  // first key press responds even when the stored width exceeds the viewport.
  const adjustWidth = React.useCallback(
    (delta: number) => {
      const current = containerRef.current?.offsetWidth;
      setMaxWidth((prev) => clampWidth((current ?? prev) + delta));
    },
    [clampWidth, setMaxWidth],
  );

  const handlePointerDown =
    (side: 'left' | 'right') => (event: React.PointerEvent<HTMLDivElement>) => {
      if (!event.isPrimary) return;
      event.preventDefault();
      event.currentTarget.setPointerCapture(event.pointerId);
      dragRef.current = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startWidth: containerRef.current?.offsetWidth ?? maxWidth,
        side,
      };
      setIsDragging(true);
    };

  const handlePointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || event.pointerId !== drag.pointerId) return;
    const delta = event.clientX - drag.startX;
    // The column is centered, so both edges move together: each dragged pixel
    // changes the total width by two.
    const grow = (drag.side === 'right' ? delta : -delta) * 2;
    // Preview via a direct style update; committing through setMaxWidth here
    // would re-render and write localStorage on every pointer event.
    drag.previewWidth = clampWidth(drag.startWidth + grow);
    if (containerRef.current) {
      containerRef.current.style.maxWidth = `${drag.previewWidth}px`;
    }
  };

  const endDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (drag?.pointerId !== event.pointerId) return;
    dragRef.current = null;
    setIsDragging(false);
    if (drag.previewWidth !== undefined) {
      setMaxWidth(drag.previewWidth);
    }
  };

  const renderHandle = (side: 'left' | 'right') => (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={`Resize content (${side} edge)`}
      aria-valuenow={maxWidth}
      aria-valuemin={minMaxWidthPx}
      aria-valuemax={maxMaxWidthPx}
      tabIndex={0}
      title="Drag to resize content · double-click to reset"
      onPointerDown={handlePointerDown(side)}
      onPointerMove={handlePointerMove}
      onPointerUp={endDrag}
      onPointerCancel={endDrag}
      onDoubleClick={() => setMaxWidth(defaultMaxWidthPx)}
      onKeyDown={(event) => {
        if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
        event.preventDefault();
        const outward = side === 'right' ? 'ArrowRight' : 'ArrowLeft';
        adjustWidth(event.key === outward ? keyboardStepPx : -keyboardStepPx);
      }}
      className={cn(
        'group absolute inset-y-0 z-20 hidden w-2 cursor-col-resize touch-none select-none outline-none lg:block',
        side === 'left' ? 'left-0' : 'right-0',
      )}
    >
      <div
        className={cn(
          'absolute inset-y-0 left-1/2 w-0.5 -translate-x-1/2 rounded-full bg-border opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100',
          isDragging && 'opacity-100',
        )}
      />
      {/* Always-visible grip so the handle is discoverable without hovering.
          It matches the handle's width so it never overflows the column. */}
      <div
        aria-hidden="true"
        className={cn(
          'mt-48 flex h-11 w-2 flex-col items-center justify-center gap-0.5 rounded-full border border-border bg-background shadow-sm transition-colors group-hover:border-muted-foreground group-focus-visible:border-muted-foreground',
          isDragging && 'border-muted-foreground',
        )}
      >
        <span className="size-0.5 rounded-full bg-muted-foreground" />
        <span className="size-0.5 rounded-full bg-muted-foreground" />
        <span className="size-0.5 rounded-full bg-muted-foreground" />
      </div>
    </div>
  );

  return (
    <div
      ref={containerRef}
      className="relative mx-auto w-full p-8"
      style={{ maxWidth: `${maxWidth}px` }}
    >
      {renderHandle('left')}
      {renderHandle('right')}
      {children}
    </div>
  );
}
