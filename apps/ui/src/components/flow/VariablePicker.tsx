// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * VariablePicker — categorised, searchable slide-in drawer for inserting variable references.
 *
 * Uses a Sheet (right-side drawer) + Command + Collapsible to display scopes returned by
 * `/variable-contexts` with collapsible scope headers and optional per-node
 * sub-groups (for Step Outputs).
 *
 * UX notes:
 *  - Each entry shows a human name + description/preview as the primary surface.
 *    The raw Jinja `insert_text` is revealed on hover/focus via Tooltip and
 *    inserted on click. Power users can flip a "Show raw" toggle in the header
 *    to render the Jinja inline (persisted per-user via localStorage).
 *  - Lazy fetch (`enabled: open`) + 5-min staleTime + prefetch-on-hover keep
 *    repeated opens snappy. Radix Collapsible unmounts collapsed children, so
 *    deep step-output groups never cost render time until expanded.
 */
import { useState, useCallback, useMemo, useEffect, useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Braces, ChevronRight, HelpCircle, Eye, EyeOff, Copy, GripVertical } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
  SheetTrigger,
} from '@/components/ui/sheet';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { listVariableContexts } from '@/api/client';
import type { VariableEntry } from '@/api/contract';

const SHOW_RAW_STORAGE_KEY = 'hegemony.variablePicker.showRaw';
const WIDTH_STORAGE_KEY = 'hegemony.variablePicker.width';
const VARIABLE_CONTEXTS_STALE_MS = 5 * 60 * 1000;
const MIN_WIDTH_PX = 320;
const MAX_WIDTH_PX = 1100;
const DEFAULT_WIDTH_PX = 480;
const KEYBOARD_RESIZE_STEP_PX = 32;

function clampWidth(value: number, viewport: number) {
  // On very narrow viewports, MIN_WIDTH_PX may exceed 95vw — in that case the
  // drawer should be allowed to shrink below MIN_WIDTH_PX so it never overflows.
  const upper = Math.min(MAX_WIDTH_PX, Math.floor(viewport * 0.95));
  const lower = Math.min(MIN_WIDTH_PX, upper);
  return Math.min(upper, Math.max(lower, Math.round(value)));
}

const SYNTAX_FLOW = `{{ vars.NAME }}              Global variable
{{ inputs.NAME }}            Flow input
{{ steps.NODE_ID.field }}    Previous step output
{{ device.hostname }}        Current device

{{ secret('backend://path/key') }}  Secret from backend

{{ vars.HOST | upper }}             Uppercase
{{ vars.HOST | lower }}             Lowercase
{{ vars.HOST | default('x') }}      Default value
{{ vars.PORT | int }}               Cast to integer
{{ inputs.NAME | quote }}           Shell-quote (shell commands)

{{ vars.X if vars.X else 'fallback' }}`;

// Notification message templates (approval node, flow subscription defaults)
// resolve in a single pass with the full scope: per-event fields plus
// vars / secret().
const SYNTAX_NOTIFICATION_TEMPLATE = `{{ event }}                  Notification event
{{ event_display }}          Human-readable event
{{ ui_base_url }}            UI base URL
{{ run.name }}               Run name
{{ run.flow_name }}          Flow name (also run.flow_version)
{{ run.status }}             Run status
{{ run.started_at }}         Start / finish (run.finished_at)
{{ run.error_message }}      Error (run.failed_at_step_id)

{% for line in target_lines %}{{ line }}\\n{% endfor %}   Target device lines

{{ vars.NAME }}              Global variable
{{ secret('backend://path/key') }}  Secret from backend`;

// Approval node templates additionally expose the approval.* fields (these only
// resolve for approval notifications).
const SYNTAX_APPROVAL_TEMPLATE = `${SYNTAX_NOTIFICATION_TEMPLATE}

{{ approval.title }}         Approval title
{{ approval.message }}       Approval message
{{ approval.status }}        Approval status
{{ approval.decided_by }}    Decision actor
{{ approval.decision_comment }}  Decision comment`;

// The in-flow notification handler additionally exposes preceding step outputs.
const SYNTAX_NOTIFICATION_STEP = `${SYNTAX_NOTIFICATION_TEMPLATE}

{{ steps['node_id'].summary }}   Preceding step output`;

// Destination message fields (email subject/body, shoutrrr title/message, webhook
// payload) splice in only the already-rendered title/body.
const SYNTAX_DESTINATION_MESSAGE = `{{ title }}   Rendered notification title
{{ body }}    Rendered notification body

Only these two placeholders are substituted into the destination message.`;

const SYNTAX_CONFIG = `{{ vars.NAME }}              Global variable
{{ secret('backend://path/key') }}  Secret from backend`;

const SYNTAX_DEVICE = `{{ vars.NAME }}                     Global variable
{{ secret('backend://path/key') }}  Secret from backend`;

type PickerContext =
  | 'flow'
  | 'notification'
  | 'notification_template'
  | 'approval_template'
  | 'notification_step'
  | 'destination_message'
  | 'config'
  | 'device';

function getSyntaxHelp(ctx?: PickerContext) {
  // Destination-config fields (SMTP host, URLs, auth refs) resolve secret/vars.
  if (ctx === 'notification') return SYNTAX_CONFIG;
  if (ctx === 'notification_template') return SYNTAX_NOTIFICATION_TEMPLATE;
  if (ctx === 'approval_template') return SYNTAX_APPROVAL_TEMPLATE;
  if (ctx === 'notification_step') return SYNTAX_NOTIFICATION_STEP;
  if (ctx === 'destination_message') return SYNTAX_DESTINATION_MESSAGE;
  if (ctx === 'device') return SYNTAX_DEVICE;
  if (ctx === 'config') return SYNTAX_CONFIG;
  return SYNTAX_FLOW;
}

interface VariablePickerProps {
  /** Flow ID to include flow-specific scopes (inputs, step outputs). */
  flowId?: string;
  /** Current node ID — filters step outputs to topological predecessors. */
  nodeId?: string;
  /** Context controls which scopes are returned. */
  context?: PickerContext;
  /**
   * In-memory flow definition override. When provided, step outputs and flow
   * inputs come from this (unsaved) graph instead of the persisted flow.
   * Caller is responsible for memoizing the object to avoid refetch churn.
   */
  definitionOverride?: Record<string, unknown>;
  /** Called when the user selects an entry. Receives the `insert_text` string. */
  onInsert: (insertText: string) => void;
  /** Disable the trigger button. */
  disabled?: boolean;
}

function EntryItem({
  scope,
  entry,
  groupLabel,
  showRaw,
  nested = false,
  onSelect,
  onCopy,
}: {
  scope: string;
  entry: VariableEntry;
  groupLabel?: string;
  showRaw: boolean;
  /** True when rendered inside a sub-group (e.g. per-secret or per-node). Adds left padding. */
  nested?: boolean;
  onSelect: (insertText: string) => void;
  onCopy: (insertText: string) => void;
}) {
  const accessibleName = `${entry.name} ${entry.insert_text}`;
  const row = (
    <CommandItem
      key={`${scope}-${entry.name}`}
      // Include insert_text in the cmdk filter value so search by `vars.` etc.
      // still works even when the raw Jinja is hidden in the row.
      value={`${scope} ${groupLabel ?? ''} ${entry.name} ${entry.insert_text} ${entry.description ?? ''}`}
      aria-label={accessibleName}
      onSelect={() => onSelect(entry.insert_text)}
      className={`group ${nested ? 'pl-8' : 'pl-5'}`}
    >
      <div className="flex w-full items-center gap-2 overflow-hidden">
        <div className="flex min-w-0 flex-1 flex-col gap-0.5 overflow-hidden">
          <div className="flex items-center gap-1.5">
            <span className="truncate text-sm font-medium">{entry.name}</span>
            {entry.type && (
              <span className="shrink-0 rounded bg-muted px-1 py-0.5 text-[10px] text-muted-foreground">
                {entry.type}
              </span>
            )}
          </div>
          {entry.description && (
            <span className="truncate text-xs text-muted-foreground">{entry.description}</span>
          )}
          {entry.preview && (
            <span className="truncate font-mono text-[10px] text-muted-foreground/70">
              = {entry.preview}
            </span>
          )}
          {showRaw && (
            <span className="break-all font-mono text-[10px] text-muted-foreground/80">
              {entry.insert_text}
            </span>
          )}
        </div>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label={`Copy ${entry.insert_text}`}
          title="Copy raw template"
          className="h-6 w-6 shrink-0 opacity-0 transition-opacity group-hover:opacity-100 focus-visible:opacity-100"
          onClick={(e) => {
            e.preventDefault();
            e.stopPropagation();
            onCopy(entry.insert_text);
          }}
        >
          <Copy className="h-3 w-3" />
        </Button>
      </div>
    </CommandItem>
  );

  // Skip the tooltip when raw is already shown inline to avoid redundancy.
  if (showRaw) return row;

  return (
    <Tooltip>
      <TooltipTrigger asChild>{row}</TooltipTrigger>
      <TooltipContent side="left" className="max-w-sm">
        <div className="flex flex-col gap-1">
          <span className="break-all font-mono text-xs">{entry.insert_text}</span>
          <span className="text-[10px] text-muted-foreground">Click to insert</span>
        </div>
      </TooltipContent>
    </Tooltip>
  );
}

export function VariablePicker({
  flowId,
  nodeId,
  context,
  definitionOverride,
  onInsert,
  disabled,
}: VariablePickerProps) {
  const [open, setOpen] = useState(false);
  const [searchValue, setSearchValue] = useState('');
  const [expandedScopes, setExpandedScopes] = useState<Set<string>>(() => new Set());
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(() => new Set());
  const [syntaxOpen, setSyntaxOpen] = useState(false);
  const [showRaw, setShowRaw] = useState<boolean>(() => {
    if (typeof window === 'undefined') return false;
    return window.localStorage.getItem(SHOW_RAW_STORAGE_KEY) === '1';
  });

  useEffect(() => {
    if (typeof window === 'undefined') return;
    window.localStorage.setItem(SHOW_RAW_STORAGE_KEY, showRaw ? '1' : '0');
  }, [showRaw]);

  // Resizable drawer width — persisted per-user. Clamped against viewport on
  // every change so a stale localStorage value can't push the panel offscreen.
  const [width, setWidth] = useState<number>(() => {
    if (typeof window === 'undefined') return DEFAULT_WIDTH_PX;
    const stored = Number(window.localStorage.getItem(WIDTH_STORAGE_KEY));
    const initial = Number.isFinite(stored) && stored > 0 ? stored : DEFAULT_WIDTH_PX;
    return clampWidth(initial, window.innerWidth);
  });
  const resizingRef = useRef(false);

  // Re-clamp on viewport resize while open.
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const onResize = () => setWidth((w) => clampWidth(w, window.innerWidth));
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  const persistWidth = useCallback((next: number) => {
    if (typeof window === 'undefined') return;
    window.localStorage.setItem(WIDTH_STORAGE_KEY, String(next));
  }, []);

  const handleResizePointerDown = useCallback(
    (e: React.PointerEvent<HTMLDivElement>) => {
      e.preventDefault();
      const target = e.currentTarget;
      target.setPointerCapture(e.pointerId);
      resizingRef.current = true;
      document.body.style.cursor = 'ew-resize';
      document.body.style.userSelect = 'none';

      const onMove = (ev: PointerEvent) => {
        if (!resizingRef.current) return;
        const next = clampWidth(window.innerWidth - ev.clientX, window.innerWidth);
        setWidth(next);
      };
      const onUp = (ev: PointerEvent) => {
        resizingRef.current = false;
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
        try {
          target.releasePointerCapture(ev.pointerId);
        } catch {
          // ignore — pointer may already be released
        }
        target.removeEventListener('pointermove', onMove);
        target.removeEventListener('pointerup', onUp);
        target.removeEventListener('pointercancel', onUp);
        setWidth((w) => {
          persistWidth(w);
          return w;
        });
      };
      target.addEventListener('pointermove', onMove);
      target.addEventListener('pointerup', onUp);
      target.addEventListener('pointercancel', onUp);
    },
    [persistWidth],
  );

  const handleResizeKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLDivElement>) => {
      let next: number | null = null;
      if (typeof window === 'undefined') return;
      const vw = window.innerWidth;
      if (e.key === 'ArrowLeft') next = clampWidth(width + KEYBOARD_RESIZE_STEP_PX, vw);
      else if (e.key === 'ArrowRight') next = clampWidth(width - KEYBOARD_RESIZE_STEP_PX, vw);
      else if (e.key === 'Home') next = clampWidth(MAX_WIDTH_PX, vw);
      else if (e.key === 'End') next = clampWidth(MIN_WIDTH_PX, vw);
      if (next != null) {
        e.preventDefault();
        setWidth(next);
        persistWidth(next);
      }
    },
    [width, persistWidth],
  );

  const isSearching = searchValue.trim().length > 0;
  const queryClient = useQueryClient();

  const overrideKey = useMemo(
    () => (definitionOverride ? JSON.stringify(definitionOverride) : ''),
    [definitionOverride],
  );

  const queryKey = useMemo(
    () => ['variable-contexts', flowId ?? '', context ?? '', nodeId ?? '', overrideKey],
    [flowId, context, nodeId, overrideKey],
  );

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey,
    queryFn: () => listVariableContexts(flowId, context, nodeId, definitionOverride),
    enabled: open,
    staleTime: VARIABLE_CONTEXTS_STALE_MS,
  });

  // Prefetch on trigger hover/focus so the first open feels instant.
  const handlePrefetch = useCallback(() => {
    if (disabled) return;
    queryClient.prefetchQuery({
      queryKey,
      queryFn: () => listVariableContexts(flowId, context, nodeId, definitionOverride),
      staleTime: VARIABLE_CONTEXTS_STALE_MS,
    });
  }, [queryClient, queryKey, flowId, context, nodeId, definitionOverride, disabled]);

  const handleSelect = useCallback(
    (insertText: string) => {
      onInsert(insertText);
      setOpen(false);
    },
    [onInsert],
  );

  const handleCopy = useCallback((insertText: string) => {
    if (typeof navigator !== 'undefined' && navigator.clipboard) {
      void navigator.clipboard.writeText(insertText);
    }
  }, []);

  const toggleScope = useCallback((scopeId: string) => {
    setExpandedScopes((prev) => {
      const next = new Set(prev);
      if (next.has(scopeId)) next.delete(scopeId);
      else next.add(scopeId);
      return next;
    });
  }, []);

  const toggleGroup = useCallback((groupKey: string) => {
    setExpandedGroups((prev) => {
      const next = new Set(prev);
      if (next.has(groupKey)) next.delete(groupKey);
      else next.add(groupKey);
      return next;
    });
  }, []);

  // Determine which scopes have content (flat variables or groups with entries).
  const nonEmptyScopes = useMemo(
    () =>
      data?.scopes?.filter(
        (s) =>
          (s.variables?.length ?? 0) > 0 ||
          (s.groups && s.groups.some((g) => g.entries && g.entries.length > 0)),
      ) ?? [],
    [data],
  );

  return (
    <Sheet open={open} onOpenChange={setOpen}>
      <SheetTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="h-6 w-6 shrink-0"
          disabled={disabled}
          aria-label="Insert variable"
          title="Insert variable reference"
          onMouseEnter={handlePrefetch}
          onFocus={handlePrefetch}
        >
          <Braces className="h-3.5 w-3.5" />
        </Button>
      </SheetTrigger>

      <SheetContent
        side="right"
        showCloseButton={false}
        // pl-2 leaves clear space for the absolute-positioned resize handle on
        // the left edge so it doesn't overlap collapsible chevrons / hit areas.
        className="flex flex-col p-0 pl-2 sm:max-w-none"
        style={{ width: `${width}px` }}
        onOpenAutoFocus={(e) => {
          // Override Radix's default — the resize handle is the first focusable
          // child, so without this the caret lands there. Focus the cmdk search
          // input instead. Insertion still targets the original field via the
          // parent's saved ref + requestAnimationFrame re-focus in onInsert.
          e.preventDefault();
          const root = e.currentTarget as HTMLElement;
          const input =
            root.querySelector<HTMLInputElement>('[data-slot="command-input"]') ??
            root.querySelector<HTMLInputElement>('input[type="text"], input:not([type])');
          input?.focus();
        }}
      >
        {/* Resize handle on the left edge — drag to resize, arrows for keyboard. */}
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize variable picker"
          aria-valuemin={MIN_WIDTH_PX}
          aria-valuemax={MAX_WIDTH_PX}
          aria-valuenow={width}
          tabIndex={0}
          onPointerDown={handleResizePointerDown}
          onKeyDown={handleResizeKeyDown}
          className="group/resize absolute inset-y-0 left-0 z-10 flex w-1.5 cursor-ew-resize items-center justify-center hover:bg-accent focus-visible:bg-accent focus-visible:outline-none"
          title="Drag to resize (← / → to adjust, Home/End for max/min)"
        >
          <GripVertical className="h-4 w-4 -translate-x-px text-muted-foreground/0 transition-colors group-hover/resize:text-muted-foreground group-focus-visible/resize:text-muted-foreground" />
        </div>

        <SheetHeader className="shrink-0 flex-row items-center gap-2">
          <Braces className="h-4 w-4 text-muted-foreground" />
          <SheetTitle className="flex-1">Variable Picker</SheetTitle>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 gap-1 text-xs"
            aria-pressed={showRaw}
            aria-label={showRaw ? 'Hide raw template syntax' : 'Show raw template syntax'}
            title={showRaw ? 'Hide raw template syntax' : 'Show raw template syntax'}
            onClick={() => setShowRaw((v) => !v)}
          >
            {showRaw ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
            <span className="hidden sm:inline">{showRaw ? 'Hide raw' : 'Show raw'}</span>
          </Button>
        </SheetHeader>
        <SheetDescription className="sr-only">
          Search for an available variable and select it to insert it.
        </SheetDescription>

        <Command
          className="flex flex-1 flex-col overflow-hidden"
          // Replace cmdk's default fuzzy/subsequence matcher with strict
          // substring matching across the full item value. The default scorer
          // matches characters in order across the whole string, so a query
          // like "cisco" would match "Se(c)rets WebexI(c)oming" via scattered
          // letters. We split the query on whitespace and require every token
          // to appear as a literal substring (case-insensitive).
          filter={(value, search) => {
            const haystack = value.toLowerCase();
            const tokens = search.toLowerCase().trim().split(/\s+/).filter(Boolean);
            if (tokens.length === 0) return 1;
            return tokens.every((t) => haystack.includes(t)) ? 1 : 0;
          }}
        >
          <CommandInput
            placeholder="Search variables…"
            value={searchValue}
            onValueChange={setSearchValue}
            className="shrink-0"
          />
          <CommandList className="max-h-none flex-1 overflow-y-auto">
            {isLoading && <div className="px-4 py-3 text-sm text-muted-foreground">Loading…</div>}
            {isError && (
              <div className="px-4 py-3 text-sm text-destructive">
                Failed to load.{' '}
                <Button variant="link" size="sm" className="h-auto p-0" onClick={() => refetch()}>
                  Retry
                </Button>
              </div>
            )}
            {!isLoading && !isError && isSearching && (
              <CommandEmpty>No variables match your search</CommandEmpty>
            )}

            {nonEmptyScopes.map((scope) => {
              const hasGroups = scope.groups && scope.groups.length > 0;
              const scopeOpen = isSearching || expandedScopes.has(scope.scope);

              return (
                <Collapsible
                  key={scope.scope}
                  open={scopeOpen}
                  onOpenChange={() => toggleScope(scope.scope)}
                >
                  <CollapsibleTrigger className="flex w-full items-center gap-1 px-2 py-1.5 text-xs font-medium text-muted-foreground hover:bg-accent">
                    <ChevronRight
                      className={`h-3.5 w-3.5 shrink-0 transition-transform ${scopeOpen ? 'rotate-90' : ''}`}
                    />
                    {scope.label}
                  </CollapsibleTrigger>
                  <CollapsibleContent>
                    {hasGroups ? (
                      /* Nested sub-groups (e.g. per-node step outputs) */
                      scope.groups!.map((group) => {
                        const groupKey = `${scope.scope}:${group.group_id}`;
                        const groupOpen = isSearching || expandedGroups.has(groupKey);
                        return (
                          <Collapsible
                            key={groupKey}
                            open={groupOpen}
                            onOpenChange={() => toggleGroup(groupKey)}
                          >
                            <CollapsibleTrigger className="flex w-full items-center gap-1 py-1 pl-5 pr-2 text-xs font-medium text-muted-foreground hover:bg-accent">
                              <ChevronRight
                                className={`h-3 w-3 shrink-0 transition-transform ${groupOpen ? 'rotate-90' : ''}`}
                              />
                              {group.label}
                            </CollapsibleTrigger>
                            <CollapsibleContent>
                              <CommandGroup>
                                {group.entries?.map((entry) => (
                                  <EntryItem
                                    key={`${scope.scope}-${group.label}-${entry.name}`}
                                    scope={scope.label}
                                    entry={entry}
                                    groupLabel={group.label}
                                    showRaw={showRaw}
                                    nested
                                    onSelect={handleSelect}
                                    onCopy={handleCopy}
                                  />
                                ))}
                              </CommandGroup>
                            </CollapsibleContent>
                          </Collapsible>
                        );
                      })
                    ) : (
                      /* Flat scope (e.g. Flow Inputs, Built-in) */
                      <CommandGroup>
                        {scope.variables?.map((entry) => (
                          <EntryItem
                            key={`${scope.scope}-${entry.name}`}
                            scope={scope.label}
                            entry={entry}
                            showRaw={showRaw}
                            onSelect={handleSelect}
                            onCopy={handleCopy}
                          />
                        ))}
                      </CommandGroup>
                    )}
                  </CollapsibleContent>
                </Collapsible>
              );
            })}
          </CommandList>

          {/* Syntax cheatsheet */}
          <Collapsible open={syntaxOpen} onOpenChange={setSyntaxOpen} className="shrink-0 border-t">
            <CollapsibleTrigger className="flex w-full items-center gap-1 px-2 py-1.5 text-xs font-medium text-muted-foreground hover:bg-accent">
              <HelpCircle className="h-3.5 w-3.5 shrink-0" />
              Syntax Help
              <ChevronRight
                className={`ml-auto h-3.5 w-3.5 shrink-0 transition-transform ${syntaxOpen ? 'rotate-90' : ''}`}
              />
            </CollapsibleTrigger>
            <CollapsibleContent>
              <pre className="max-h-64 overflow-auto whitespace-pre bg-muted/50 px-3 py-2 font-mono text-[10px] leading-relaxed text-muted-foreground">
                {getSyntaxHelp(context)}
              </pre>
            </CollapsibleContent>
          </Collapsible>
        </Command>
      </SheetContent>
    </Sheet>
  );
}
