// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Side panel with a draggable left edge for resizing.
 *
 * Defaults to ~50% of the parent flex container's width. The panel is
 * constrained between MIN_WIDTH and (parentWidth - MIN_GRAPH_WIDTH).
 * Width is persisted to localStorage under the provided storageKey.
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';

const MIN_WIDTH = 320;
const MIN_GRAPH_WIDTH = 240;
const DEFAULT_FRACTION = 0.5;

interface ResizableSidePanelProps {
  children: ReactNode;
  storageKey?: string;
}

export function ResizableSidePanel({
  children,
  storageKey = 'flowGraphEditor.sidePanelWidth',
}: ResizableSidePanelProps) {
  const ref = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState<number | null>(null);
  const draggingRef = useRef(false);

  const getWidthBounds = useCallback(() => {
    const parent = ref.current?.parentElement;
    if (!parent) return { min: MIN_WIDTH, max: MIN_WIDTH };
    const parentWidth = parent.clientWidth;
    return { min: MIN_WIDTH, max: Math.max(MIN_WIDTH, parentWidth - MIN_GRAPH_WIDTH) };
  }, []);

  const clampToParent = useCallback(
    (w: number) => {
      const { min, max } = getWidthBounds();
      return Math.min(Math.max(min, w), max);
    },
    [getWidthBounds],
  );

  const persistWidth = useCallback(
    (nextWidth: number) => {
      try {
        window.localStorage.setItem(storageKey, String(nextWidth));
      } catch {
        // ignore storage errors
      }
    },
    [storageKey],
  );

  const resizeBy = useCallback(
    (delta: number) => {
      setWidth((current) => {
        const next = clampToParent((current ?? MIN_WIDTH) + delta);
        persistWidth(next);
        return next;
      });
    },
    [clampToParent, persistWidth],
  );

  const resizeTo = useCallback(
    (nextWidth: number) => {
      const clamped = clampToParent(nextWidth);
      persistWidth(clamped);
      setWidth(clamped);
    },
    [clampToParent, persistWidth],
  );

  const { min: minWidth, max: maxWidth } = getWidthBounds();

  useLayoutEffect(() => {
    const parent = ref.current?.parentElement;
    const parentWidth = parent?.clientWidth ?? 0;
    let initial = Math.round(parentWidth * DEFAULT_FRACTION);
    try {
      const stored = window.localStorage.getItem(storageKey);
      if (stored) {
        const parsed = Number.parseInt(stored, 10);
        if (Number.isFinite(parsed) && parsed > 0) initial = parsed;
      }
    } catch {
      // ignore storage errors
    }
    setWidth(clampToParent(initial));
  }, [clampToParent, storageKey]);

  useEffect(() => {
    const handleResize = () => {
      setWidth((prev) => (prev == null ? prev : clampToParent(prev)));
    };
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, [clampToParent]);

  const onMouseDown = useCallback(
    (e: React.MouseEvent<HTMLDivElement>) => {
      e.preventDefault();
      draggingRef.current = true;
      const parent = ref.current?.parentElement;
      if (!parent) return;
      const parentRect = parent.getBoundingClientRect();

      const handleMove = (event: MouseEvent) => {
        if (!draggingRef.current) return;
        const next = parentRect.right - event.clientX;
        const clamped = clampToParent(next);
        setWidth(clamped);
      };
      const handleUp = () => {
        draggingRef.current = false;
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
        window.removeEventListener('mousemove', handleMove);
        window.removeEventListener('mouseup', handleUp);
        setWidth((current) => {
          if (current != null) {
            persistWidth(current);
          }
          return current;
        });
      };
      document.body.style.cursor = 'col-resize';
      document.body.style.userSelect = 'none';
      window.addEventListener('mousemove', handleMove);
      window.addEventListener('mouseup', handleUp);
    },
    [clampToParent, persistWidth],
  );

  const onKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLDivElement>) => {
      const step = e.shiftKey ? 64 : 16;
      if (e.key === 'ArrowLeft') {
        e.preventDefault();
        resizeBy(step);
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        resizeBy(-step);
      } else if (e.key === 'Home') {
        e.preventDefault();
        resizeTo(minWidth);
      } else if (e.key === 'End') {
        e.preventDefault();
        resizeTo(maxWidth);
      }
    },
    [maxWidth, minWidth, resizeBy, resizeTo],
  );

  return (
    <div
      ref={ref}
      className="relative h-full bg-background border-l shadow-lg flex flex-col shrink-0"
      style={{ width: width ?? MIN_WIDTH }}
    >
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize side panel"
        aria-valuemin={minWidth}
        aria-valuemax={maxWidth}
        aria-valuenow={width ?? MIN_WIDTH}
        tabIndex={0}
        onMouseDown={onMouseDown}
        onKeyDown={onKeyDown}
        className="absolute left-0 top-0 h-full w-1 -translate-x-1/2 cursor-col-resize hover:bg-primary/40 active:bg-primary/60 focus-visible:outline-none focus-visible:bg-primary/40 focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background z-10"
      />
      {children}
    </div>
  );
}
