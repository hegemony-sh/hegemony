// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** UX prototype only: section card, nav chips and hints for the step panel. */
import { useState, type ReactNode } from 'react';
import {
  ChevronDown,
  CircleAlert,
  CircleHelp,
  Plus,
  RotateCcw,
  type LucideIcon,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { cn } from '@/lib/utils';

export function protoVariant(): string {
  try {
    return window.localStorage.getItem('__stepPanelProto') ?? 'current';
  } catch {
    return 'current';
  }
}

export interface SectionStatus {
  missing?: number;
  /** Fields with a value of their own ("set"). */
  changed?: number;
  /** Fields edited since the last save. */
  edited?: number;
}

function StatusBadges({ missing, changed, edited }: SectionStatus) {
  return (
    <>
      {missing ? (
        <Badge variant="destructive" className="gap-1 px-1.5 py-0 text-[11px] font-medium">
          <CircleAlert className="h-3 w-3" aria-hidden />
          {missing} missing
        </Badge>
      ) : null}
      {changed ? (
        <Badge variant="secondary" className="px-1.5 py-0 text-[11px] font-medium">
          {changed} set
        </Badge>
      ) : null}
      {edited ? (
        <Badge variant="outline" className="gap-1 px-1.5 py-0 text-[11px] font-medium">
          <span className="h-1.5 w-1.5 rounded-full bg-primary" aria-hidden />
          {edited} edited
        </Badge>
      ) : null}
    </>
  );
}

export function ProtoSection({
  id,
  icon: Icon,
  title,
  summary,
  status = {},
  defaultOpen = true,
  children,
}: {
  id: string;
  icon: LucideIcon;
  title: string;
  summary?: ReactNode;
  status?: SectionStatus;
  defaultOpen?: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <Card
      id={`proto-section-${id}`}
      className={cn('scroll-mt-24 shadow-none', status.missing ? 'border-destructive/60' : '')}
    >
      <Collapsible open={open} onOpenChange={setOpen}>
        <CollapsibleTrigger asChild>
          <button
            type="button"
            className={cn(
              'flex w-full items-start gap-2.5 px-3 py-2.5 text-left',
              open && 'border-b border-border bg-muted/30',
            )}
          >
            <Icon className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />
            <span className="min-w-0 flex-1">
              <span className="flex items-center gap-1.5">
                <span className="text-sm font-semibold">{title}</span>
                <StatusBadges {...status} />
              </span>
              {!open && summary && (
                <span className="mt-0.5 block truncate text-xs text-muted-foreground">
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
          </button>
        </CollapsibleTrigger>
        <CollapsibleContent>
          <div className="space-y-3 p-3">{children}</div>
        </CollapsibleContent>
      </Collapsible>
    </Card>
  );
}

/** A labelled group inside a section: a quieter boundary than a card. */
export function ProtoGroup({
  title,
  children,
  collapsible = false,
  summary,
}: {
  title: string;
  children: ReactNode;
  collapsible?: boolean;
  summary?: ReactNode;
}) {
  const [open, setOpen] = useState(!collapsible);
  return (
    <div className="space-y-2.5 border-l-2 border-border pl-3">
      {collapsible ? (
        <button
          type="button"
          onClick={() => setOpen(!open)}
          className="flex w-full items-center gap-1 text-left"
        >
          <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            {title}
          </span>
          {!open && summary && (
            <span className="ml-1 truncate text-xs text-muted-foreground">· {summary}</span>
          )}
          <ChevronDown
            className={cn(
              'ml-auto h-3.5 w-3.5 text-muted-foreground transition-transform',
              !open && '-rotate-90',
            )}
            aria-hidden
          />
        </button>
      ) : (
        <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
          {title}
        </p>
      )}
      {open && children}
    </div>
  );
}

export interface NavItem {
  id: string;
  label: string;
  status?: SectionStatus;
}

export function ProtoNav({ items }: { items: NavItem[] }) {
  return (
    <nav aria-label="Step sections" className="flex flex-wrap gap-1">
      {items.map((item) => (
        <button
          key={item.id}
          type="button"
          onClick={() =>
            document
              .getElementById(`proto-section-${item.id}`)
              ?.scrollIntoView({ behavior: 'smooth', block: 'start' })
          }
          className="inline-flex items-center gap-1 rounded-full border border-border px-2 py-0.5 text-xs hover:bg-muted"
        >
          {item.label}
          {item.status?.missing ? (
            <span className="h-1.5 w-1.5 rounded-full bg-destructive" aria-label="has problems" />
          ) : item.status?.edited ? (
            <span
              className="h-1.5 w-1.5 rounded-full bg-primary ring-2 ring-primary/30"
              aria-label="edited since last save"
            />
          ) : item.status?.changed ? (
            <span className="h-1.5 w-1.5 rounded-full bg-primary" aria-label="changed" />
          ) : null}
        </button>
      ))}
    </nav>
  );
}

/** One way to show "inherited vs overridden" for every inheritable field. */
export function InheritHint({
  overridden,
  inheritedLabel,
  onReset,
}: {
  overridden: boolean;
  inheritedLabel: string;
  onReset?: () => void;
}) {
  return overridden ? (
    <span className="inline-flex items-center gap-1.5">
      <Badge variant="default" className="px-1.5 py-0 text-[11px] font-medium">
        Set
      </Badge>
      {onReset && (
        <Button
          type="button"
          variant="link"
          size="sm"
          className="h-auto gap-1 p-0 text-xs"
          onClick={onReset}
        >
          <RotateCcw className="h-3 w-3" aria-hidden />
          Reset to {inheritedLabel}
        </Button>
      )}
    </span>
  ) : (
    <Badge variant="outline" className="px-1.5 py-0 text-[11px] font-normal text-muted-foreground">
      Inherited · {inheritedLabel}
    </Badge>
  );
}

/**
 * Field frame: tight label/input/help, a quiet divider between fields,
 * one-line help with "More", a changed marker with reset, and a clear
 * "required" state. The {} picker shows on hover or focus only.
 */
export function ProtoField({
  changed,
  missing,
  longHelp,
  onReset,
  children,
}: {
  changed?: boolean;
  missing?: boolean;
  longHelp?: boolean;
  onReset?: () => void;
  children: ReactNode;
}) {
  const [more, setMore] = useState(false);
  return (
    <div
      className={cn(
        'group/field relative py-2.5 pl-3 pr-1',
        '[&_[aria-label^=Insert]]:opacity-0 group-hover/field:[&_[aria-label^=Insert]]:opacity-100 focus-within:[&_[aria-label^=Insert]]:opacity-100',
        '[&_input::placeholder]:italic [&_textarea::placeholder]:italic [&_input::placeholder]:opacity-50 [&_textarea::placeholder]:opacity-50',
        !more && '[&_p.text-xs.text-muted-foreground]:line-clamp-1',
        missing && 'bg-destructive/5',
      )}
    >
      <span
        aria-hidden
        className={cn(
          'absolute inset-y-2 left-0 w-0.5 rounded-full',
          missing ? 'bg-destructive' : changed ? 'bg-primary' : 'bg-transparent',
        )}
      />
      {children}
      <div className="mt-1 flex items-center gap-3 text-xs">
        {missing && <span className="font-medium text-destructive">Required — enter a value</span>}
        {longHelp && (
          <button
            type="button"
            className="text-muted-foreground underline-offset-2 hover:underline"
            onClick={() => setMore(!more)}
          >
            {more ? 'Less' : 'More help'}
          </button>
        )}
        {changed && onReset && (
          <button
            type="button"
            className="ml-auto inline-flex items-center gap-1 text-muted-foreground opacity-0 transition-opacity hover:text-foreground group-hover/field:opacity-100 focus:opacity-100"
            onClick={onReset}
          >
            <RotateCcw className="h-3 w-3" aria-hidden />
            Reset
          </button>
        )}
      </div>
    </div>
  );
}

/** A group as a small panel: header strip, fields split by thin lines. */
export function ProtoPanelGroup({
  title,
  hint,
  changed,
  children,
  columns = 1,
}: {
  title: string;
  hint?: string;
  changed?: number;
  children: ReactNode;
  columns?: 1 | 2;
}) {
  return (
    <div className="overflow-hidden rounded-md border border-border">
      <div className="flex items-baseline gap-2 border-b border-border bg-muted/40 px-3 py-1.5">
        <span className="text-[13px] font-semibold">{title}</span>
        {hint && <span className="truncate text-xs text-muted-foreground">{hint}</span>}
        {changed ? (
          <span className="ml-auto text-[11px] text-muted-foreground">{changed} changed</span>
        ) : null}
      </div>
      <div
        className={cn(
          'px-2',
          columns === 2 ? 'grid grid-cols-2 gap-x-3' : 'divide-y divide-border/60',
        )}
      >
        {children}
      </div>
    </div>
  );
}

/** "All / Changed only" switch for a long list of fields. */
export function ProtoFieldFilter<T>({
  items,
  isChanged,
  render,
}: {
  items: T[];
  isChanged: (item: T) => boolean;
  render: (items: T[]) => ReactNode;
}) {
  const [onlyChanged, setOnlyChanged] = useState(false);
  const changedCount = items.filter(isChanged).length;
  return (
    <>
      <div className="flex items-center gap-1 text-xs" role="group" aria-label="Show fields">
        <span className="mr-1 text-muted-foreground">Show</span>
        {[
          ['All', false],
          [`Changed (${changedCount})`, true],
        ].map(([label, value]) => (
          <button
            key={String(label)}
            type="button"
            aria-pressed={onlyChanged === value}
            onClick={() => setOnlyChanged(value as boolean)}
            className={cn(
              'rounded-full border px-2 py-0.5',
              onlyChanged === value
                ? 'border-foreground/40 bg-muted text-foreground'
                : 'border-border text-muted-foreground hover:bg-muted',
            )}
          >
            {label as string}
          </button>
        ))}
      </div>
      {render(onlyChanged ? items.filter(isChanged) : items)}
    </>
  );
}

// ---- Polish round (variant "P") ---------------------------------------

/** Field frame with help on demand: shown while the field has focus, or by "Help". */
export function ProtoFieldCalm({
  id,
  changed,
  missing,
  helpText,
  edited,
  onReset,
  children,
}: {
  id: string;
  changed?: boolean;
  missing?: boolean;
  helpText?: string;
  edited?: { was: string; onUndo: () => void };
  onReset?: () => void;
  children: ReactNode;
}) {
  return (
    <div
      id={`proto-field-${id}`}
      className={cn(
        'group/field relative scroll-mt-28 py-3 pl-3 pr-1',
        '[&_[aria-label^=Insert]]:opacity-0 group-hover/field:[&_[aria-label^=Insert]]:opacity-100 focus-within:[&_[aria-label^=Insert]]:opacity-100',
        '[&_input::placeholder]:italic [&_textarea::placeholder]:italic [&_input::placeholder]:opacity-50 [&_textarea::placeholder]:opacity-50',
        !missing && '[&_p.text-xs.text-muted-foreground]:hidden',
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
      <div className="mt-1 flex min-h-4 flex-wrap items-center gap-x-3 gap-y-1 text-xs">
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
        {missing && <span className="font-medium text-destructive">Required — enter a value</span>}
        {helpText && !missing && (
          <Popover>
            <PopoverTrigger asChild>
              <button
                type="button"
                className="inline-flex items-center gap-1 text-muted-foreground/70 hover:text-foreground data-[state=open]:text-foreground"
              >
                <CircleHelp className="h-3 w-3" aria-hidden />
                Help
              </button>
            </PopoverTrigger>
            <PopoverContent align="start" className="w-80 text-xs leading-relaxed">
              {helpText}
            </PopoverContent>
          </Popover>
        )}
        {changed && onReset && (
          <button
            type="button"
            className="ml-auto inline-flex items-center gap-1 text-muted-foreground opacity-0 transition-opacity hover:text-foreground group-hover/field:opacity-100 focus:opacity-100"
            onClick={onReset}
          >
            <RotateCcw className="h-3 w-3" aria-hidden />
            Reset
          </button>
        )}
      </div>
    </div>
  );
}

interface AddableField {
  key: string;
  label: string;
  helperText?: string;
}

/**
 * Shows required and filled-in fields; the rest wait behind "Add setting",
 * a searchable list (cmdk, as in the variable picker) grouped like the card.
 */
export function ProtoAddableFields<F extends AddableField>({
  fields,
  initiallyShown,
  groupOf,
  hints,
  isChanged,
  renderField,
}: {
  fields: F[];
  initiallyShown: (f: F) => boolean;
  groupOf: (f: F) => string;
  hints: Record<string, string>;
  isChanged: (f: F) => boolean;
  renderField: (f: F) => ReactNode;
}) {
  const [added, setAdded] = useState<string[]>([]);
  const [showAll, setShowAll] = useState(false);
  const [open, setOpen] = useState(false);
  const shown = fields.filter((f) => showAll || initiallyShown(f) || added.includes(f.key));
  const hidden = fields.filter((f) => !shown.includes(f));
  const order = [...new Set(fields.map(groupOf))];
  const byGroup = (list: F[]) =>
    order
      .map((g) => [g, list.filter((f) => groupOf(f) === g)] as const)
      .filter(([, l]) => l.length > 0);
  return (
    <div className="space-y-4">
      {byGroup(shown).map(([group, list]) => (
        <section key={group}>
          <div className="flex items-baseline gap-2 pb-0.5">
            <h4 className="text-[13px] font-semibold">{group}</h4>
            {hints[group] && <span className="text-xs text-muted-foreground">{hints[group]}</span>}
            {list.some(isChanged) && (
              <span className="ml-auto text-[11px] text-muted-foreground">
                {list.filter(isChanged).length} set
              </span>
            )}
          </div>
          <div className="divide-y divide-border/60">{list.map(renderField)}</div>
        </section>
      ))}
      <div className="flex items-center gap-3 border-t border-border pt-3">
        {hidden.length > 0 && (
          <Popover open={open} onOpenChange={setOpen}>
            <PopoverTrigger asChild>
              <Button type="button" variant="outline" size="sm" className="gap-1.5">
                <Plus className="h-3.5 w-3.5" aria-hidden />
                Add setting
                <span className="text-muted-foreground">({hidden.length})</span>
              </Button>
            </PopoverTrigger>
            <PopoverContent align="start" className="w-[360px] p-0">
              <Command>
                <CommandInput placeholder="Search settings…" />
                <CommandList className="max-h-80">
                  <CommandEmpty>No matching setting.</CommandEmpty>
                  {byGroup(hidden).map(([group, list]) => (
                    <CommandGroup key={group} heading={group}>
                      {list.map((f) => (
                        <CommandItem
                          key={f.key}
                          value={`${f.label} ${f.key}`}
                          onSelect={() => {
                            setAdded((a) => [...a, f.key]);
                            setOpen(false);
                            window.setTimeout(
                              () =>
                                document
                                  .getElementById(`proto-field-${f.key}`)
                                  ?.scrollIntoView({ block: 'center' }),
                              50,
                            );
                          }}
                          className="flex flex-col items-start gap-0"
                        >
                          <span className="text-sm">{f.label}</span>
                          {f.helperText && (
                            <span className="line-clamp-1 text-xs text-muted-foreground">
                              {f.helperText}
                            </span>
                          )}
                        </CommandItem>
                      ))}
                    </CommandGroup>
                  ))}
                </CommandList>
              </Command>
            </PopoverContent>
          </Popover>
        )}
        <button
          type="button"
          className="text-xs text-muted-foreground underline-offset-2 hover:underline"
          onClick={() => setShowAll(!showAll)}
        >
          {showAll ? 'Show only used settings' : `Show all ${fields.length} settings`}
        </button>
      </div>
    </div>
  );
}

/** Thin bar under the header: what is wrong, and a jump to the first problem. */
export function ProtoProblemBar({
  count,
  label,
  targetId,
}: {
  count: number;
  label: string;
  targetId: string;
}) {
  if (!count) return null;
  return (
    <div className="flex items-center gap-2 rounded-md border border-destructive/50 bg-destructive/10 px-2.5 py-1.5 text-xs">
      <CircleAlert className="h-3.5 w-3.5 shrink-0 text-destructive" aria-hidden />
      <span className="flex-1">
        {count === 1 ? '1 required field is empty' : `${count} required fields are empty`}
      </span>
      <button
        type="button"
        className="font-medium underline-offset-2 hover:underline"
        onClick={() => {
          const el = document.getElementById(targetId);
          el?.scrollIntoView({ block: 'center' });
          el?.querySelector<HTMLElement>('input, textarea, button')?.focus();
        }}
      >
        Go to {label}
      </button>
    </div>
  );
}

/** Plain groups: bold title, hint, "N set"; rarely used options folded at the end. */
export function ProtoPlainGroups({
  groups,
  more,
}: {
  groups: Array<{ title: string; hint?: string; set: number; edited: number; items: ReactNode }>;
  more?: { count: number; set: number; items: ReactNode };
}) {
  const [open, setOpen] = useState(false);
  return (
    <div className="space-y-4">
      {groups.map((g) => (
        <section key={g.title}>
          <div className="flex items-baseline gap-2 pb-0.5">
            <h4 className="text-[13px] font-semibold">{g.title}</h4>
            {g.hint && <span className="text-xs text-muted-foreground">{g.hint}</span>}
            <span className="ml-auto flex items-center gap-2 text-[11px] text-muted-foreground">
              {g.edited > 0 && (
                <span className="inline-flex items-center gap-1 text-foreground">
                  <span className="h-1.5 w-1.5 rounded-full bg-primary" aria-hidden />
                  {g.edited} edited
                </span>
              )}
              {g.set > 0 && <span>{g.set} set</span>}
            </span>
          </div>
          <div className="divide-y divide-border/60">{g.items}</div>
        </section>
      ))}
      {more && more.count > 0 && (
        <section className="border-t border-border pt-3">
          <button
            type="button"
            onClick={() => setOpen(!open)}
            aria-expanded={open}
            className="flex w-full items-center gap-2 text-left"
          >
            <span className="text-[13px] font-semibold">More options</span>
            <span className="text-xs text-muted-foreground">
              {more.count} rarely used{more.set ? ` · ${more.set} set` : ' · all default'}
            </span>
            <ChevronDown
              className={cn(
                'ml-auto h-4 w-4 text-muted-foreground transition-transform',
                !open && '-rotate-90',
              )}
              aria-hidden
            />
          </button>
          {open && <div className="mt-1 divide-y divide-border/60">{more.items}</div>}
        </section>
      )}
    </div>
  );
}
