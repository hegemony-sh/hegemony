// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * HelpDrawer - the app-wide Help affordance.
 *
 * A trigger button (icon-only when `collapsed`, icon + label otherwise)
 * opening a right side sheet with route-aware documentation bundled into the
 * build. The heavy bundled-docs module loads lazily on first open, so the
 * drawer costs nothing until used.
 *
 * The sheet is horizontally resizable on desktop: a grab strip on its left
 * edge drags the width between sane bounds, and the chosen width persists in
 * localStorage (a per-viewer convenience - absence just means the default).
 * On small screens the sheet stays full-width and the strip is hidden.
 */

import { HelpCircle } from 'lucide-react';
import * as React from 'react';

import { onOpenHelp } from '@/components/help/helpBus';
import { Button } from '@/components/ui/button';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetTitle,
  SheetTrigger,
} from '@/components/ui/sheet';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';

const HelpDrawerContent = React.lazy(() => import('@/components/help/HelpDrawerContent'));

const WIDTH_STORAGE_KEY = 'help-drawer-width';
const DEFAULT_WIDTH = 448;
const MIN_WIDTH = 360;

function clampWidth(width: number): number {
  // Mirror the sheet's CSS cap (sm:max-w-[90vw]) so the drag range and the
  // rendered width never disagree; the rest of the page keeps 10vw.
  const max = Math.max(MIN_WIDTH, Math.round(window.innerWidth * 0.9));
  return Math.min(max, Math.max(MIN_WIDTH, Math.round(width)));
}

function storedWidth(): number {
  try {
    const raw = window.localStorage.getItem(WIDTH_STORAGE_KEY);
    const parsed = raw ? Number.parseInt(raw, 10) : Number.NaN;
    return Number.isFinite(parsed) ? clampWidth(parsed) : DEFAULT_WIDTH;
  } catch {
    return DEFAULT_WIDTH;
  }
}

interface HelpDrawerProps {
  /** Icon-only trigger (collapsed sidebar, mobile header). */
  collapsed?: boolean;
}

export function HelpDrawer({ collapsed = false }: HelpDrawerProps) {
  const [open, setOpen] = React.useState(false);
  const [width, setWidth] = React.useState(storedWidth);
  const triggerRef = React.useRef<HTMLButtonElement | null>(null);

  // openHelp() (the Handler tab's documentation link) reaches every mounted
  // drawer; only the one whose trigger is currently visible responds, so the
  // sidebar and small-screen header instances never open on top of each
  // other (a hidden trigger has no offsetParent).
  React.useEffect(
    () =>
      onOpenHelp(() => {
        if (triggerRef.current?.offsetParent != null) setOpen(true);
      }),
    [],
  );

  const startResize = React.useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    const handle = event.currentTarget;
    handle.setPointerCapture(event.pointerId);

    const onMove = (move: PointerEvent) => {
      setWidth(clampWidth(window.innerWidth - move.clientX));
    };
    const onUp = () => {
      handle.removeEventListener('pointermove', onMove);
      handle.removeEventListener('pointerup', onUp);
      setWidth((current) => {
        try {
          window.localStorage.setItem(WIDTH_STORAGE_KEY, String(current));
        } catch {
          // Best-effort persistence only.
        }
        return current;
      });
    };
    handle.addEventListener('pointermove', onMove);
    handle.addEventListener('pointerup', onUp);
  }, []);

  const trigger = collapsed ? (
    <Tooltip>
      <TooltipTrigger asChild>
        <SheetTrigger asChild>
          <Button
            ref={triggerRef}
            variant="ghost"
            size="icon"
            aria-label="Help"
            className="h-8 w-7 px-0 text-muted-foreground hover:text-foreground"
          >
            <HelpCircle className="h-5 w-5 shrink-0" />
            <span className="sr-only">Help</span>
          </Button>
        </SheetTrigger>
      </TooltipTrigger>
      <TooltipContent side="right">Help</TooltipContent>
    </Tooltip>
  ) : (
    <SheetTrigger asChild>
      <Button
        ref={triggerRef}
        variant="ghost"
        size="sm"
        aria-label="Help"
        className="w-full min-w-0 justify-start gap-3 px-4 text-muted-foreground hover:text-foreground"
      >
        <HelpCircle className="h-5 w-5 shrink-0" />
        <span className="truncate">Help</span>
      </Button>
    </SheetTrigger>
  );

  return (
    <Sheet open={open} onOpenChange={setOpen}>
      {trigger}
      <SheetContent
        side="right"
        className="flex w-full flex-col gap-3 p-4 sm:w-[var(--help-drawer-w)] sm:max-w-[90vw]"
        style={{ '--help-drawer-w': `${width}px` } as React.CSSProperties}
      >
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize help panel"
          onPointerDown={startResize}
          className="absolute inset-y-0 left-0 hidden w-1.5 cursor-col-resize touch-none hover:bg-border active:bg-border sm:block"
        />
        <SheetTitle>Help</SheetTitle>
        <SheetDescription className="sr-only">
          Documentation for the current screen
        </SheetDescription>
        {open && (
          <React.Suspense fallback={<p className="text-sm text-muted-foreground">Loading help…</p>}>
            <HelpDrawerContent />
          </React.Suspense>
        )}
      </SheetContent>
    </Sheet>
  );
}
