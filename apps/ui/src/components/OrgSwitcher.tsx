// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Organization switcher (multi-tenancy).
 *
 * Lists the organizations the user belongs to and switches the active one.
 * Switching persists the choice and reloads the app so every view re-fetches
 * under the new `X-Org-Id` (the hand-written API client has no central
 * cache, so a reload is the only guaranteed-consistent switch). A page for one
 * resource lands on its list instead, since that resource stays in the org
 * being left (see `lib/orgSwitchLanding`).
 *
 * Rendered only when the user belongs to more than one organization —
 * single-org users have nothing to switch between.
 *
 * The trigger and the menu deliberately look unlike the sidebar's nav links:
 * each organization gets a coloured initials badge instead of an icon, the
 * trigger is a bordered selector, and the host can open the menu beside the
 * sidebar (`menuSide="right"`) so a long list floats over the page instead of
 * covering the nav with rows that read as more nav links.
 */

import { Check, ChevronsUpDown } from 'lucide-react';

import { useAuth } from '@/auth';
import type { OrgSummary } from '@/auth/types';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { fnv1a } from '@/lib/tagColors';
import { cn } from '@/lib/utils';

// Complete literal strings only: Tailwind v4 has no safelist here, so a class
// exists in the build only if it appears verbatim in source.
const ORG_BADGE_PALETTE = [
  'bg-red-500/15 text-red-700 ring-red-500/25 dark:text-red-300',
  'bg-orange-500/15 text-orange-700 ring-orange-500/25 dark:text-orange-300',
  'bg-amber-500/15 text-amber-700 ring-amber-500/25 dark:text-amber-300',
  'bg-emerald-500/15 text-emerald-700 ring-emerald-500/25 dark:text-emerald-300',
  'bg-teal-500/15 text-teal-700 ring-teal-500/25 dark:text-teal-300',
  'bg-sky-500/15 text-sky-700 ring-sky-500/25 dark:text-sky-300',
  'bg-blue-500/15 text-blue-700 ring-blue-500/25 dark:text-blue-300',
  'bg-indigo-500/15 text-indigo-700 ring-indigo-500/25 dark:text-indigo-300',
  'bg-violet-500/15 text-violet-700 ring-violet-500/25 dark:text-violet-300',
  'bg-fuchsia-500/15 text-fuchsia-700 ring-fuchsia-500/25 dark:text-fuchsia-300',
] as const;

/** Up to two initials: the first letter of each of the first two words. */
function orgInitials(org: OrgSummary): string {
  const words = (org.name || org.slug).trim().split(/\s+/).filter(Boolean);
  const initials = words
    .slice(0, 2)
    .map((word) => Array.from(word)[0])
    .join('');
  return initials.toUpperCase() || '?';
}

interface OrgBadgeProps {
  org: OrgSummary;
  className?: string;
}

function OrgBadge({ org, className }: OrgBadgeProps) {
  // Keyed on the id, so renaming an organization keeps its colour.
  const palette = ORG_BADGE_PALETTE[fnv1a(org.id) % ORG_BADGE_PALETTE.length];
  return (
    <span
      aria-hidden="true"
      className={cn(
        'flex shrink-0 items-center justify-center rounded-md font-semibold leading-none ring-1 ring-inset',
        palette,
        className,
      )}
    >
      {orgInitials(org)}
    </span>
  );
}

interface OrgSwitcherProps {
  collapsed?: boolean;
  /** Where the menu opens relative to the trigger. */
  menuSide?: 'right' | 'bottom';
  /** Gap between trigger and menu; lets the host clear its own padding. */
  menuSideOffset?: number;
}

export function OrgSwitcher({
  collapsed = false,
  menuSide = 'bottom',
  menuSideOffset = 8,
}: OrgSwitcherProps) {
  const { orgs, activeOrg, switchOrg, isPlatformAdmin } = useAuth();

  // Nothing to switch between.
  if (orgs.length <= 1) {
    return null;
  }

  const label = activeOrg?.name ?? 'Select organization';

  // Both modes are h-10: a height difference here shifts everything below
  // mid collapse/expand animation.
  const trigger = collapsed ? (
    <Button
      variant="ghost"
      size="icon-lg"
      aria-label={`Organization: ${label}`}
      className="rounded-lg data-[state=open]:bg-accent"
    >
      {activeOrg ? (
        <OrgBadge org={activeOrg} className="size-7 text-xs" />
      ) : (
        <ChevronsUpDown className="h-4 w-4 text-muted-foreground" />
      )}
    </Button>
  ) : (
    <Button
      variant="outline"
      className="h-10 w-full min-w-0 justify-start gap-2.5 rounded-lg px-2 text-left has-[>svg]:px-2 data-[state=open]:bg-accent"
    >
      {activeOrg && <OrgBadge org={activeOrg} className="size-7 text-xs" />}
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="text-[10px] font-medium uppercase leading-3 tracking-wider text-muted-foreground">
          Organization
        </span>
        <span className="truncate text-sm leading-5 text-foreground">{label}</span>
      </span>
      <ChevronsUpDown className="h-4 w-4 shrink-0 text-muted-foreground" />
    </Button>
  );

  return (
    <DropdownMenu>
      {collapsed ? (
        // Compose both triggers onto the single button: TooltipTrigger and
        // DropdownMenuTrigger each use `asChild`, so nesting them forwards the
        // merged props/ref down to the Button. Wrapping the DropdownMenuTrigger
        // around the whole <Tooltip> (a context provider) would drop the ref
        // and the menu could fail to open.
        <Tooltip delayDuration={0}>
          <TooltipTrigger asChild>
            <DropdownMenuTrigger asChild>{trigger}</DropdownMenuTrigger>
          </TooltipTrigger>
          <TooltipContent side="right">{label}</TooltipContent>
        </Tooltip>
      ) : (
        <DropdownMenuTrigger asChild>{trigger}</DropdownMenuTrigger>
      )}
      <DropdownMenuContent
        side={menuSide}
        align="start"
        sideOffset={menuSideOffset}
        collisionPadding={8}
        // Header stays put while a long list scrolls, capped to the room Radix
        // reports below/beside the trigger.
        className="flex max-h-[min(40rem,var(--radix-dropdown-menu-content-available-height))] w-80 flex-col bg-popover p-0 text-popover-foreground shadow-xl"
      >
        <DropdownMenuLabel className="flex shrink-0 flex-col gap-0.5 px-3 pb-2 pt-2.5">
          <span className="flex items-center justify-between gap-2">
            <span>Switch organization</span>
            <span className="rounded-full bg-muted px-2 py-0.5 text-xs font-medium tabular-nums text-muted-foreground">
              {orgs.length}
            </span>
          </span>
          {isPlatformAdmin && (
            <span className="text-xs font-normal text-muted-foreground">
              Platform admin — access to all organizations
            </span>
          )}
        </DropdownMenuLabel>
        <DropdownMenuSeparator className="mx-0 my-0 shrink-0" />
        <div className="min-h-0 flex-1 space-y-0.5 overflow-y-auto p-1.5">
          {orgs.map((org) => {
            const isActive = org.id === activeOrg?.id;
            return (
              <DropdownMenuItem
                key={org.id}
                onClick={() => {
                  if (!isActive) {
                    switchOrg(org.id);
                  }
                }}
                className={cn('cursor-pointer gap-2.5 py-1.5', isActive && 'bg-accent font-medium')}
              >
                <OrgBadge org={org} className="size-6 text-[11px]" />
                <span className="min-w-0 flex-1 truncate">{org.name}</span>
                {org.is_shared && (
                  <span
                    title="Shared organization — its resources are readable by every organization"
                    className="shrink-0 rounded border border-border px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground"
                  >
                    Shared
                  </span>
                )}
                {isActive && (
                  <>
                    <Check className="h-4 w-4 shrink-0" />
                    <span className="sr-only">(current)</span>
                  </>
                )}
              </DropdownMenuItem>
            );
          })}
        </div>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
