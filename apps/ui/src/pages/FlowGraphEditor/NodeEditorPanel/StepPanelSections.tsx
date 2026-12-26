// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Building blocks of the step panel: one scrolling column of section cards,
 * the chips that jump to them, the bar that points at the first empty
 * required field, and the frame every field sits in.
 *
 * Words used throughout, so a mark means one thing everywhere:
 * - Set: the field has a value of its own.
 * - Edited: the value differs from the last save.
 * - Default / From the flow: the field is empty and something else applies.
 * - Required: the step cannot run without a value.
 */
import { useState, type ReactNode } from 'react';
import { ChevronDown, CircleAlert, CircleHelp, RotateCcw, type LucideIcon } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Card } from '@/components/ui/card';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { cn } from '@/lib/utils';

export interface SectionStatus {
  /** Required fields with no value. */
  missing?: number;
  /** Fields with a value of their own. */
  set?: number;
  /** Fields that differ from the last save. */
  edited?: number;
}

export const sectionDomId = (id: string) => `step-section-${id}`;
export const fieldDomId = (id: string) => `step-field-${id}`;

/** True for a value that leaves the field empty, so its default applies. */
export function isEmptyValue(value: unknown): boolean {
  return (
    value === undefined ||
    value === null ||
    value === '' ||
    (Array.isArray(value) && value.length === 0) ||
    (typeof value === 'object' && !Array.isArray(value) && Object.keys(value).length === 0)
  );
}

/** Values compared as stored: an empty value equals no value. */
export function sameValue(a: unknown, b: unknown): boolean {
  if (isEmptyValue(a) && isEmptyValue(b)) return true;
  return JSON.stringify(a) === JSON.stringify(b);
}

/** A short, one-line rendering of a stored value for "was …". */
export function formatValue(value: unknown): string {
  if (isEmptyValue(value)) return 'empty';
  if (Array.isArray(value)) return value.map((item) => formatValue(item)).join(', ');
  if (typeof value === 'object') {
    return Object.entries(value as Record<string, unknown>)
      .map(([key, item]) => `${key}=${formatValue(item)}`)
      .join(', ');
  }
  return String(value);
}

function StatusBadges({ missing, set, edited }: SectionStatus) {
  return (
    <>
      {missing ? (
        <Badge variant="destructive" className="gap-1 px-1.5 py-0 text-[11px] font-medium">
          <CircleAlert className="h-3 w-3" aria-hidden />
          {missing} required
        </Badge>
      ) : null}
      {edited ? (
        <Badge variant="outline" className="gap-1 px-1.5 py-0 text-[11px] font-medium">
          <span className="h-1.5 w-1.5 rounded-full bg-primary" aria-hidden />
          {edited} edited
        </Badge>
      ) : null}
      {set ? (
        <Badge variant="secondary" className="px-1.5 py-0 text-[11px] font-medium">
          {set} set
        </Badge>
      ) : null}
    </>
  );
}

/** One card of the panel: a header that folds it, and a one-line summary when folded. */
export function PanelSection({
  id,
  icon: Icon,
  title,
  summary,
  status = {},
  open,
  onOpenChange,
  children,
}: {
  id: string;
  icon: LucideIcon;
  title: string;
  summary?: ReactNode;
  status?: SectionStatus;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  children: ReactNode;
}) {
  return (
    <Card
      id={sectionDomId(id)}
      role="region"
      aria-label={title}
      className={cn(
        'scroll-mt-28 gap-0 py-0 shadow-none',
        status.missing && 'border-destructive/60',
      )}
    >
      <Collapsible open={open} onOpenChange={onOpenChange}>
        <h3>
          <CollapsibleTrigger
            className={cn(
              'flex w-full items-start gap-2.5 rounded-t-xl px-3 py-2.5 text-left',
              open ? 'border-b border-border bg-muted/30' : 'rounded-b-xl',
            )}
          >
            <Icon className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />
            <span className="min-w-0 flex-1">
              <span className="flex flex-wrap items-center gap-1.5">
                <span className="text-sm font-semibold">{title}</span>
                <StatusBadges {...status} />
              </span>
              {!open && summary && (
                <span className="mt-0.5 block truncate text-xs font-normal text-muted-foreground">
                  {summary}
                </span>
              )}
            </span>
            <ChevronDown
              className={cn(
                'mt-0.5 h-4 w-4 shrink-0 text-muted-foreground transition-transform',
                !open && '-rotate-90',
              )}
              aria-hidden
            />
          </CollapsibleTrigger>
        </h3>
        <CollapsibleContent>
          <div className="space-y-3 p-3">{children}</div>
        </CollapsibleContent>
      </Collapsible>
    </Card>
  );
}

export interface SectionNavItem {
  id: string;
  label: string;
  status?: SectionStatus;
}

/** Chips under the panel header: each opens its card and scrolls to it. */
export function SectionNav({
  items,
  onJump,
}: {
  items: SectionNavItem[];
  onJump: (id: string) => void;
}) {
  return (
    <nav aria-label="Step sections" className="flex flex-wrap gap-1">
      {items.map((item) => (
        <button
          key={item.id}
          type="button"
          onClick={() => onJump(item.id)}
          className="inline-flex items-center gap-1 rounded-full border border-border px-2 py-0.5 text-xs hover:bg-muted"
        >
          {item.label}
          {item.status?.missing ? (
            <span className="h-1.5 w-1.5 rounded-full bg-destructive" aria-hidden />
          ) : item.status?.edited ? (
            <span
              className="h-1.5 w-1.5 rounded-full bg-primary ring-2 ring-primary/30"
              aria-hidden
            />
          ) : item.status?.set ? (
            <span className="h-1.5 w-1.5 rounded-full bg-primary" aria-hidden />
          ) : null}
          {item.status?.missing ? (
            <span className="sr-only">(required field empty)</span>
          ) : item.status?.edited ? (
            <span className="sr-only">(edited)</span>
          ) : null}
        </button>
      ))}
    </nav>
  );
}

/** Points at the first empty required field; nothing when every one has a value. */
export function ProblemBar({
  count,
  label,
  onGo,
}: {
  count: number;
  label: string;
  onGo: () => void;
}) {
  if (!count) return null;
  return (
    <div
      role="status"
      className="flex items-center gap-2 rounded-md border border-destructive/50 bg-destructive/10 px-2.5 py-1.5 text-xs"
    >
      <CircleAlert className="h-3.5 w-3.5 shrink-0 text-destructive" aria-hidden />
      <span className="flex-1">
        {count === 1 ? '1 required field is empty' : `${count} required fields are empty`}
      </span>
      <button
        type="button"
        className="font-medium underline-offset-2 hover:underline"
        onClick={onGo}
      >
        Go to {label}
      </button>
    </div>
  );
}

/** Opens a card, scrolls to an element in it once it has rendered, and focuses its first control. */
export function scrollToElement(domId: string, focus = false) {
  window.requestAnimationFrame(() => {
    const element = document.getElementById(domId);
    if (!element) return;
    element.scrollIntoView({ block: focus ? 'center' : 'start' });
    if (focus) {
      // The box itself, not a button beside its label (help, insert variable).
      const control =
        element.querySelector<HTMLElement>('input, textarea, select, [role="combobox"]') ??
        element.querySelector<HTMLElement>('button');
      control?.focus({ preventScroll: true });
    }
  });
}

export interface FieldEdit {
  /** The saved value, as text. */
  was: string;
  onUndo: () => void;
}

/**
 * The frame around one field: a bar on the left that marks it required and
 * empty (red) or edited since the last save (primary), help behind a quiet
 * "Help" link, and Reset on hover for a field that has a value of its own.
 * The insert-variable button shows only while the field is hovered or focused.
 */
export function FieldFrame({
  id,
  helpText,
  missing,
  edited,
  onReset,
  children,
}: {
  id: string;
  helpText?: ReactNode;
  missing?: boolean;
  edited?: FieldEdit;
  /** Clears the field; given only when it has a value of its own. */
  onReset?: () => void;
  children: ReactNode;
}) {
  const hasFooter = Boolean(edited || missing || helpText || onReset);
  return (
    <div
      id={fieldDomId(id)}
      data-testid={fieldDomId(id)}
      data-edited={edited ? 'true' : undefined}
      data-missing={missing ? 'true' : undefined}
      className={cn(
        'group/field relative scroll-mt-28 py-3 pl-3 pr-1',
        '[&_[aria-label^=Insert]]:opacity-0 hover:[&_[aria-label^=Insert]]:opacity-100 focus-within:[&_[aria-label^=Insert]]:opacity-100',
        '[&_input::placeholder]:italic [&_textarea::placeholder]:italic',
        missing && 'bg-destructive/5',
      )}
    >
      <span
        aria-hidden
        className={cn(
          'absolute inset-y-3 left-0 w-0.5 rounded-full',
          missing ? 'bg-destructive' : edited ? 'bg-primary' : 'bg-transparent',
        )}
      />
      {children}
      {hasFooter && (
        <div className="mt-1 flex min-h-4 flex-wrap items-center gap-x-3 gap-y-1 text-xs">
          {missing && (
            <span className="font-medium text-destructive">Required — enter a value</span>
          )}
          {edited && (
            <span className="inline-flex min-w-0 items-center gap-1.5">
              <span className="font-medium">Edited</span>
              <span className="truncate text-muted-foreground">
                · was <code className="font-mono">{edited.was}</code>
              </span>
              <button
                type="button"
                className="font-medium underline-offset-2 hover:underline"
                onClick={edited.onUndo}
              >
                Undo
              </button>
            </span>
          )}
          {helpText && <FieldHelp>{helpText}</FieldHelp>}
          {onReset && (
            <button
              type="button"
              className="ml-auto inline-flex items-center gap-1 text-muted-foreground opacity-0 transition-opacity group-hover/field:opacity-100 hover:text-foreground focus:opacity-100"
              onClick={onReset}
            >
              <RotateCcw className="h-3 w-3" aria-hidden />
              Reset
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function FieldHelp({ children }: { children: ReactNode }) {
  return (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          className="inline-flex items-center gap-1 text-muted-foreground hover:text-foreground data-[state=open]:text-foreground"
        >
          <CircleHelp className="h-3 w-3" aria-hidden />
          Help
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-80 text-xs leading-relaxed">
        {children}
      </PopoverContent>
    </Popover>
  );
}

export interface FieldGroup {
  /** Omitted for the only group of a card, which then needs no title. */
  title?: string;
  set: number;
  edited: number;
  items: ReactNode;
}

/**
 * Fields under plain group titles (no nested boxes), and the rarely used ones
 * folded under "More options" at the end.
 */
export function FieldGroups({
  groups,
  more,
}: {
  groups: FieldGroup[];
  more?: { count: number; set: number; forceOpen?: boolean; items: ReactNode };
}) {
  const [open, setOpen] = useState(false);
  const moreOpen = open || Boolean(more?.forceOpen);
  return (
    <div className="space-y-4">
      {groups.map((group, index) => (
        <section key={group.title ?? `group-${index}`} aria-label={group.title}>
          {group.title && (
            <div className="flex items-baseline gap-2 pb-0.5">
              <h4 className="text-[13px] font-semibold">{group.title}</h4>
              <GroupCounts set={group.set} edited={group.edited} />
            </div>
          )}
          <div className="divide-y divide-border/60">{group.items}</div>
        </section>
      ))}
      {more && more.count > 0 && (
        <section className={cn(groups.length > 0 && 'border-t border-border pt-3')}>
          <button
            type="button"
            onClick={() => setOpen(!moreOpen)}
            aria-expanded={moreOpen}
            className="flex w-full items-center gap-2 text-left"
          >
            <span className="text-[13px] font-semibold">More options</span>
            <span className="text-xs text-muted-foreground">
              {more.count} rarely used{more.set ? ` · ${more.set} set` : ' · all default'}
            </span>
            <ChevronDown
              className={cn(
                'ml-auto h-4 w-4 text-muted-foreground transition-transform',
                !moreOpen && '-rotate-90',
              )}
              aria-hidden
            />
          </button>
          {moreOpen && <div className="mt-1 divide-y divide-border/60">{more.items}</div>}
        </section>
      )}
    </div>
  );
}

function GroupCounts({ set, edited }: { set: number; edited: number }) {
  if (!set && !edited) return null;
  return (
    <span className="ml-auto flex items-center gap-2 text-[11px] text-muted-foreground">
      {edited > 0 && (
        <span className="inline-flex items-center gap-1 text-foreground">
          <span className="h-1.5 w-1.5 rounded-full bg-primary" aria-hidden />
          {edited} edited
        </span>
      )}
      {set > 0 && <span>{set} set</span>}
    </span>
  );
}
