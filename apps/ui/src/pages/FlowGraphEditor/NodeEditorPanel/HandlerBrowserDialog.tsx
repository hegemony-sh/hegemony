// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * HandlerBrowserDialog - the step editor's handler browser.
 *
 * A large dialog centred on the graph editor pane (see `editorPane.ts`) in
 * which a flow author picks the handler a step runs. Three columns:
 *
 * - groups: All, Used in this flow, Recent (this browser only), then the
 *   catalog's categories, each with a count;
 * - the handler list, one row per handler with its one-line description,
 *   filtered by the group and by the search box - which matches the name,
 *   the ID and the description, word by word, so "certificate expiry" or
 *   "vlan" find a handler whose name says neither;
 * - the highlighted handler's details: an Overview (what it targets, where
 *   it runs, its default timeout, every setting it takes with its help
 *   text, and which of the step's current settings a switch would drop) and,
 *   when its plugin ships one, its Documentation page rendered in place.
 *
 * Arrow keys move the highlight from the search box; Enter or "Use this
 * handler" picks it; Esc closes without changing the step. On a narrow pane
 * the group column folds into a row of buttons and the details stack under
 * the list.
 */

import { useQuery } from '@tanstack/react-query';
import { Command as CommandPrimitive } from 'cmdk';
import {
  Bell,
  BookOpen,
  Box,
  Check,
  Clock,
  Database,
  History,
  Layers,
  Play,
  Search,
  ShieldCheck,
  Target,
  Timer,
  Workflow,
  type LucideIcon,
} from 'lucide-react';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useState,
  type KeyboardEvent,
} from 'react';

import { fetchStepHandlerDoc } from '@/api/client';
import { PluginDocFrame, PluginDocMarkdown } from '@/components/help/PluginDocMarkdown';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogDescription,
  DialogPortal,
  DialogOverlay,
  DialogTitle,
} from '@/components/ui/dialog';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { readRecentHandlers } from '@/lib/recentHandlers';
import { cn } from '@/lib/utils';
import * as DialogPrimitive from '@radix-ui/react-dialog';

import { useEditorPaneRef } from '../editorPane';
import { selectorsForTargeting } from '../targetSelectors';
import type { AvailableHandler, HandlerSchema, HandlerTypeCatalog } from '../handlerTypes';

const CATEGORY_ICONS: Record<string, LucideIcon> = {
  Actions: Play,
  Checks: ShieldCheck,
  NetBox: Database,
  Notifications: Bell,
};

const ALL_GROUP = 'all';
const USED_GROUP = 'used';
const RECENT_GROUP = 'recent';

/** Below this pane width the details column hides and the groups fold into a row. */
const WIDE_MIN_WIDTH = 900;
const MEDIUM_MIN_WIDTH = 640;

function categoryIcon(category: string): LucideIcon {
  return CATEGORY_ICONS[category] ?? Box;
}

/** Plain word matching: every search word must appear in the name, ID or description. */
export function handlerMatchScore(handler: AvailableHandler, search: string): number {
  const words = search.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length === 0) return 1;
  const title = `${handler.label} ${handler.value}`.toLowerCase();
  const haystack = `${title} ${handler.description ?? ''} ${handler.category}`.toLowerCase();
  if (!words.every((word) => haystack.includes(word))) return 0;
  // Name or ID matches rank above description-only matches.
  return words.every((word) => title.includes(word)) ? 1 : 0.5;
}

/**
 * cmdk's root picks the highlighted handler on any Enter (and moves the
 * highlight on arrows) that bubbles up to it, so the browser's own buttons and
 * tabs keep their key presses to themselves. Escape still closes the dialog:
 * Radix listens for it on the document.
 */
function keepKeysLocal(event: KeyboardEvent) {
  event.stopPropagation();
}

function targetsLabel(schema: HandlerSchema | undefined): string {
  const targeting = schema?.targeting;
  if (!targeting) return 'Devices or IP addresses';
  if (targeting.roles && targeting.ips) return 'Devices or IP addresses';
  if (targeting.roles) return targeting.multiRole === false ? 'One device role' : 'Devices';
  if (targeting.ips) return 'IP addresses';
  return 'No targets';
}

/** Keep the dialog centred on the editor pane, re-measuring when it or the window resizes. */
function usePaneRect(open: boolean): DOMRect | null {
  const paneRef = useEditorPaneRef();
  const [rect, setRect] = useState<DOMRect | null>(null);

  useLayoutEffect(() => {
    const pane = paneRef?.current;
    if (!open || !pane) {
      setRect(null);
      return;
    }
    const measure = () => setRect(pane.getBoundingClientRect());
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(pane);
    window.addEventListener('resize', measure);
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, [open, paneRef]);

  return rect;
}

interface HandlerBrowserDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  catalog: HandlerTypeCatalog;
  catalogLoading: boolean;
  catalogError: boolean;
  /** The step's current handler, if any. */
  current?: string;
  /** The step's current settings, to say which a switch would drop. */
  currentParams?: Record<string, unknown>;
  /** The step's current targets, to say when a switch would drop some. */
  currentTargetSelectors?: Array<Record<string, unknown>>;
  /** Handlers the other steps of this flow use. */
  usedInFlow: string[];
  onSelect: (handlerId: string) => void;
}

export function HandlerBrowserDialog({
  open,
  onOpenChange,
  catalog,
  catalogLoading,
  catalogError,
  current,
  currentParams,
  currentTargetSelectors,
  usedInFlow,
  onSelect,
}: HandlerBrowserDialogProps) {
  const paneRect = usePaneRect(open);
  const [group, setGroup] = useState<string>(ALL_GROUP);
  const [search, setSearch] = useState('');
  const [active, setActive] = useState<string>('');
  const [detailTab, setDetailTab] = useState<'overview' | 'docs'>('overview');
  const [recent, setRecent] = useState<string[]>([]);

  // Each opening starts from a clean slate on the current handler.
  useEffect(() => {
    if (!open) return;
    setGroup(ALL_GROUP);
    setSearch('');
    setDetailTab('overview');
    setRecent(readRecentHandlers());
    setActive(current || catalog.availableHandlers[0]?.value || '');
  }, [open, current, catalog.availableHandlers]);

  // The list highlights its first row when it mounts; move the highlight to
  // the step's current handler once it has, and bring that row into view.
  useEffect(() => {
    if (!open || !current) return;
    let scrollFrame = 0;
    const frame = requestAnimationFrame(() => {
      setActive(current);
      scrollFrame = requestAnimationFrame(() => {
        document
          .querySelector(`[cmdk-item][data-value="${CSS.escape(current)}"]`)
          ?.scrollIntoView({ block: 'center' });
      });
    });
    return () => {
      cancelAnimationFrame(frame);
      cancelAnimationFrame(scrollFrame);
    };
  }, [open, current]);

  const known = useMemo(
    () => new Map(catalog.availableHandlers.map((handler) => [handler.value, handler])),
    [catalog.availableHandlers],
  );
  const usedIds = useMemo(
    () => Array.from(new Set(usedInFlow)).filter((id) => known.has(id)),
    [usedInFlow, known],
  );
  const recentIds = useMemo(() => recent.filter((id) => known.has(id)), [recent, known]);

  const groups = useMemo(() => {
    const entries: Array<{ id: string; label: string; icon: LucideIcon; ids: string[] }> = [
      {
        id: ALL_GROUP,
        label: 'All handlers',
        icon: Layers,
        ids: catalog.availableHandlers.map((handler) => handler.value),
      },
    ];
    if (usedIds.length > 0) {
      entries.push({ id: USED_GROUP, label: 'Used in this flow', icon: Workflow, ids: usedIds });
    }
    if (recentIds.length > 0) {
      entries.push({ id: RECENT_GROUP, label: 'Recent', icon: History, ids: recentIds });
    }
    for (const category of catalog.categories) {
      entries.push({
        id: `category:${category}`,
        label: category,
        icon: categoryIcon(category),
        ids: catalog.availableHandlers
          .filter((handler) => handler.category === category)
          .map((handler) => handler.value),
      });
    }
    return entries;
  }, [catalog, usedIds, recentIds]);

  const currentGroup = groups.find((entry) => entry.id === group) ?? groups[0];

  // Sections of the list: the "All" group keeps the catalog's categories as
  // headings; any other group is one flat section.
  const sections = useMemo(() => {
    const inGroup = new Set(currentGroup.ids);
    if (currentGroup.id === ALL_GROUP) {
      return catalog.categories.map((category) => ({
        heading: category,
        handlers: catalog.availableHandlers.filter(
          (handler) => handler.category === category && inGroup.has(handler.value),
        ),
      }));
    }
    return [
      {
        heading: currentGroup.label,
        handlers: currentGroup.ids
          .map((id) => known.get(id))
          .filter((handler): handler is AvailableHandler => handler !== undefined),
      },
    ];
  }, [catalog, currentGroup, known]);

  const activeHandler = known.get(active);
  const activeSchema = activeHandler ? catalog.getHandlerSchema(activeHandler.value) : undefined;
  const activeHasDocs = activeHandler ? catalog.docsAvailable.has(activeHandler.value) : false;

  useEffect(() => {
    if (!activeHasDocs) setDetailTab('overview');
  }, [activeHasDocs]);

  const docQuery = useQuery({
    queryKey: ['step-handler-doc', activeHandler?.value],
    queryFn: () => fetchStepHandlerDoc(activeHandler!.value),
    enabled: open && activeHasDocs && detailTab === 'docs',
    staleTime: 5 * 60 * 1000,
  });

  // Settings the step holds today that the highlighted handler does not take:
  // picking it drops them (see StepNodeFields' handler change).
  // Targets go the same way: the switch keeps only those the handler takes.
  const droppedSettings = useMemo(() => {
    if (!activeHandler || !activeSchema || activeHandler.value === current) return [];
    const dropped: string[] = [];
    if (current) {
      const currentFields = catalog.getHandlerSchema(current)?.fields ?? [];
      const nextKeys = new Set(activeSchema.fields.map((field) => field.key));
      for (const key of Object.keys(currentParams ?? {})) {
        if (!nextKeys.has(key)) {
          dropped.push(currentFields.find((field) => field.key === key)?.label ?? key);
        }
      }
    }
    const targetCount = currentTargetSelectors?.length ?? 0;
    const keptCount =
      selectorsForTargeting(currentTargetSelectors, activeSchema.targeting)?.length ?? 0;
    if (keptCount < targetCount) {
      dropped.push(
        keptCount === 0 ? 'Targets' : `${targetCount - keptCount} of ${targetCount} targets`,
      );
    }
    return dropped;
  }, [activeHandler, activeSchema, catalog, current, currentParams, currentTargetSelectors]);

  const choose = useCallback(
    (handlerId: string) => {
      onSelect(handlerId);
      onOpenChange(false);
    },
    [onOpenChange, onSelect],
  );

  // Size and place: centred on the editor pane with a margin, else the window.
  const margin = 16;
  const area = paneRect ?? new DOMRect(0, 0, window.innerWidth, window.innerHeight);
  const width = Math.max(Math.min(1180, area.width - 2 * margin), Math.min(area.width, 320));
  const height = Math.max(Math.min(760, area.height - 2 * margin), Math.min(area.height, 360));
  const layout = width >= WIDE_MIN_WIDTH ? 'wide' : width >= MEDIUM_MIN_WIDTH ? 'medium' : 'narrow';
  const style = {
    left: area.left + area.width / 2,
    top: area.top + area.height / 2,
    width,
    height,
  };

  // Until the catalog arrives every group is empty; a "0" would read as "no
  // handlers installed", so the counts wait for the real numbers.
  const showCounts = !catalogLoading && !catalogError;

  const listEmptyText = catalogError
    ? 'Failed to load the handler catalog. Check the API and reload.'
    : catalogLoading
      ? 'Loading handlers…'
      : search
        ? 'No handler matches this search.'
        : 'No handlers in this group.';

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogPortal>
        <DialogOverlay />
        <DialogPrimitive.Content
          // The graph editor deletes the selected node or edge on Delete and
          // Backspace from a document listener; browsing must not reach it.
          onKeyDown={(event) => {
            if (event.key === 'Delete' || event.key === 'Backspace') event.stopPropagation();
          }}
          style={style}
          className="fixed z-50 flex -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-lg border bg-background shadow-lg outline-none"
        >
          <CommandPrimitive
            value={active}
            onValueChange={setActive}
            filter={(value, query) => {
              const handler = known.get(value);
              return handler ? handlerMatchScore(handler, query) : 0;
            }}
            className="flex min-h-0 flex-1 flex-col"
            label="Search handlers"
          >
            <div className="flex items-center gap-3 border-b px-4 py-3">
              <div className="min-w-0">
                <DialogTitle className="text-base font-semibold">Choose a handler</DialogTitle>
                <DialogDescription className="sr-only">
                  The handler is what this step runs. Search or browse, then pick one.
                </DialogDescription>
              </div>
              <div className="flex flex-1 items-center gap-2 rounded-md border bg-muted/30 px-3">
                <Search className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />
                <CommandPrimitive.Input
                  value={search}
                  onValueChange={setSearch}
                  placeholder="Search by name, ID or what it does (certificate, VLAN, playbook…)"
                  className="h-9 w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
                />
              </div>
              <div onKeyDown={keepKeysLocal}>
                <DialogPrimitive.Close asChild>
                  <Button variant="ghost" size="sm">
                    Close
                  </Button>
                </DialogPrimitive.Close>
              </div>
            </div>

            {layout !== 'wide' && (
              <div
                className="flex gap-1 overflow-x-auto border-b px-3 py-2"
                role="group"
                aria-label="Handler groups"
                onKeyDown={keepKeysLocal}
              >
                {groups.map((entry) => (
                  <Button
                    key={entry.id}
                    type="button"
                    size="sm"
                    variant={entry.id === currentGroup.id ? 'default' : 'outline'}
                    className="h-7 shrink-0 gap-1 rounded-full px-2.5 text-xs"
                    aria-pressed={entry.id === currentGroup.id}
                    onClick={() => setGroup(entry.id)}
                  >
                    <entry.icon className="h-3 w-3" aria-hidden />
                    {entry.label}
                    {showCounts && <span className="opacity-60">{entry.ids.length}</span>}
                  </Button>
                ))}
              </div>
            )}

            <div className={cn('flex min-h-0 flex-1', layout === 'narrow' && 'flex-col')}>
              {layout === 'wide' && (
                <nav
                  aria-label="Handler groups"
                  onKeyDown={keepKeysLocal}
                  className="w-52 shrink-0 space-y-0.5 overflow-y-auto border-r p-2"
                >
                  {groups.map((entry, index) => (
                    <div key={entry.id}>
                      {index > 0 &&
                        entry.id.startsWith('category:') &&
                        !groups[index - 1].id.startsWith('category:') && (
                          <p className="px-2 pt-3 pb-1 text-xs font-medium text-muted-foreground">
                            Categories
                          </p>
                        )}
                      <button
                        type="button"
                        aria-pressed={entry.id === currentGroup.id}
                        onClick={() => setGroup(entry.id)}
                        className={cn(
                          'flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-sm hover:bg-accent',
                          entry.id === currentGroup.id && 'bg-accent font-medium',
                        )}
                      >
                        <entry.icon className="h-4 w-4 text-muted-foreground" aria-hidden />
                        <span className="flex-1 truncate">{entry.label}</span>
                        {showCounts ? (
                          <span className="text-xs text-muted-foreground">{entry.ids.length}</span>
                        ) : catalogLoading ? (
                          <span className="text-xs text-muted-foreground">Loading…</span>
                        ) : null}
                      </button>
                    </div>
                  ))}
                </nav>
              )}

              <CommandPrimitive.List
                className={cn(
                  'min-h-0 overflow-y-auto p-2',
                  layout === 'narrow'
                    ? 'max-h-[45%] shrink-0 border-b'
                    : layout === 'medium'
                      ? 'w-[45%] shrink-0 border-r'
                      : 'w-[380px] shrink-0 border-r',
                )}
              >
                <CommandPrimitive.Empty className="px-2 py-8 text-center text-sm text-muted-foreground">
                  <span className={catalogError ? 'text-destructive' : undefined}>
                    {listEmptyText}
                  </span>
                </CommandPrimitive.Empty>
                {sections.map((section) =>
                  section.handlers.length === 0 ? null : (
                    <CommandPrimitive.Group
                      key={section.heading}
                      heading={section.heading}
                      className="**:[[cmdk-group-heading]]:px-2 **:[[cmdk-group-heading]]:pt-2 **:[[cmdk-group-heading]]:pb-1 **:[[cmdk-group-heading]]:text-xs **:[[cmdk-group-heading]]:font-medium **:[[cmdk-group-heading]]:text-muted-foreground"
                    >
                      {section.handlers.map((handler) => {
                        const Icon = categoryIcon(handler.category);
                        const isCurrent = handler.value === current;
                        return (
                          <CommandPrimitive.Item
                            key={handler.value}
                            value={handler.value}
                            onSelect={() => choose(handler.value)}
                            className="flex cursor-pointer items-start gap-2.5 rounded-md px-2 py-2 text-sm data-[selected=true]:bg-accent"
                          >
                            <Icon
                              className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground"
                              aria-hidden
                            />
                            <span className="min-w-0 flex-1">
                              <span className="flex items-center gap-1.5">
                                <span className="font-medium">{handler.label}</span>
                                {isCurrent && (
                                  <span className="flex items-center gap-0.5 text-xs text-primary">
                                    <Check className="h-3.5 w-3.5" aria-hidden />
                                    Current
                                  </span>
                                )}
                              </span>
                              {handler.description && (
                                <span className="line-clamp-2 text-xs text-muted-foreground">
                                  {handler.description}
                                </span>
                              )}
                            </span>
                          </CommandPrimitive.Item>
                        );
                      })}
                    </CommandPrimitive.Group>
                  ),
                )}
              </CommandPrimitive.List>

              <section
                aria-label="Handler details"
                onKeyDown={keepKeysLocal}
                className="flex min-h-0 min-w-0 flex-1 flex-col"
              >
                {activeHandler ? (
                  <>
                    <div className="space-y-2 border-b px-5 pt-4 pb-3">
                      <div className="flex flex-wrap items-start justify-between gap-3">
                        <div className="min-w-0">
                          <h3 className="text-lg font-semibold">{activeHandler.label}</h3>
                          <div className="mt-1 flex flex-wrap items-center gap-2">
                            <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">
                              {activeHandler.value}
                            </code>
                            <Badge variant="outline">{activeHandler.category}</Badge>
                          </div>
                        </div>
                        <Button
                          type="button"
                          onClick={() => choose(activeHandler.value)}
                          disabled={activeHandler.value === current}
                        >
                          {activeHandler.value === current ? 'Current handler' : 'Use this handler'}
                        </Button>
                      </div>
                    </div>
                    <Tabs
                      value={detailTab}
                      onValueChange={(value) => setDetailTab(value as typeof detailTab)}
                      className="flex min-h-0 flex-1 flex-col"
                    >
                      <TabsList className="mx-5 mt-3 w-fit">
                        <TabsTrigger value="overview">Overview</TabsTrigger>
                        <TabsTrigger value="docs" disabled={!activeHasDocs}>
                          <BookOpen className="mr-1 h-3.5 w-3.5" aria-hidden />
                          Documentation
                        </TabsTrigger>
                      </TabsList>
                      <TabsContent
                        value="overview"
                        className="mt-0 min-h-0 flex-1 space-y-4 overflow-y-auto px-5 py-4"
                      >
                        {activeHandler.description && (
                          <p className="text-sm">{activeHandler.description}</p>
                        )}
                        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
                          <dt className="flex items-center gap-1.5 text-muted-foreground">
                            <Target className="h-4 w-4" aria-hidden />
                            Targets
                          </dt>
                          <dd>{targetsLabel(activeSchema)}</dd>
                          <dt className="flex items-center gap-1.5 text-muted-foreground">
                            <Box className="h-4 w-4" aria-hidden />
                            Runs in
                          </dt>
                          <dd>
                            {activeSchema?.containerBacked
                              ? 'A container on the sandbox'
                              : 'The worker'}
                          </dd>
                          <dt className="flex items-center gap-1.5 text-muted-foreground">
                            <Timer className="h-4 w-4" aria-hidden />
                            Default timeout
                          </dt>
                          <dd>
                            {activeSchema?.defaultTimeoutSeconds != null
                              ? `${activeSchema.defaultTimeoutSeconds} s, unless the step or flow sets one`
                              : 'The flow default'}
                          </dd>
                          {activeSchema?.runTimeout && (
                            <>
                              <dt className="flex items-center gap-1.5 text-muted-foreground">
                                <Clock className="h-4 w-4" aria-hidden />
                                Own time limit
                              </dt>
                              <dd>
                                Its{' '}
                                <span className="font-medium">
                                  {activeSchema.fields.find(
                                    (field) => field.key === activeSchema.runTimeout?.field,
                                  )?.label ?? activeSchema.runTimeout.field}
                                </span>{' '}
                                setting
                              </dd>
                            </>
                          )}
                        </dl>

                        {droppedSettings.length > 0 && (
                          <div
                            role="note"
                            className="rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-sm"
                          >
                            Switching keeps the settings both handlers share. These settings of this
                            step will be removed: {droppedSettings.join(', ')}.
                          </div>
                        )}

                        <div>
                          <h4 className="mb-2 text-sm font-medium">
                            Settings ({activeSchema?.fields.length ?? 0})
                          </h4>
                          {activeSchema && activeSchema.fields.length > 0 ? (
                            <ul className="divide-y rounded-md border">
                              {activeSchema.fields.map((field) => (
                                <li key={field.key} className="px-3 py-2">
                                  <p className="text-sm font-medium">{field.label}</p>
                                  {field.helperText && (
                                    <p className="line-clamp-3 text-xs text-muted-foreground">
                                      {field.helperText}
                                    </p>
                                  )}
                                </li>
                              ))}
                            </ul>
                          ) : (
                            <p className="text-sm text-muted-foreground">
                              This handler takes no settings.
                            </p>
                          )}
                        </div>
                      </TabsContent>
                      <TabsContent
                        value="docs"
                        className="mt-0 min-h-0 flex-1 overflow-y-auto px-5 py-4"
                      >
                        {docQuery.isLoading && (
                          <p className="text-sm text-muted-foreground">Loading documentation…</p>
                        )}
                        {docQuery.isError && (
                          <p className="text-sm text-destructive">
                            Failed to load this handler&apos;s documentation. Check the API and
                            retry.
                          </p>
                        )}
                        {docQuery.data && !docQuery.data.markdown.trim() && (
                          <p className="text-sm text-muted-foreground">
                            This handler&apos;s plugin ships an empty documentation page.
                          </p>
                        )}
                        {docQuery.data && docQuery.data.markdown.trim() && (
                          <PluginDocFrame
                            attribution={[
                              docQuery.data.distribution ?? docQuery.data.source_package,
                              docQuery.data.version,
                            ]
                              .filter(Boolean)
                              .join(' ')}
                          >
                            <PluginDocMarkdown markdown={docQuery.data.markdown} />
                          </PluginDocFrame>
                        )}
                      </TabsContent>
                    </Tabs>
                  </>
                ) : (
                  <p className="m-auto text-sm text-muted-foreground">
                    Highlight a handler to see what it does.
                  </p>
                )}
              </section>
            </div>

            <div className="border-t px-4 py-2 text-xs text-muted-foreground">
              <kbd className="font-sans">↑ ↓</kbd> move · <kbd className="font-sans">Enter</kbd> use
              the highlighted handler · <kbd className="font-sans">Esc</kbd> close without changing
              the step
            </div>
          </CommandPrimitive>
        </DialogPrimitive.Content>
      </DialogPortal>
    </Dialog>
  );
}
