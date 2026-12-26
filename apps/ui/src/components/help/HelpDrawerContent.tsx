// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * HelpDrawerContent - the lazily loaded body of the Help drawer.
 *
 * Matches the current route against the generated ROUTE_HELP manifest
 * (compiled from docs/docs-map.yaml) and renders the mapped documentation
 * pages. Pages are code-split one chunk each (see HELP_LOADERS in the
 * generated manifest): the drawer fetches a page the first time it shows it
 * and caches it for the session, so help stays offline/air-gap-safe without
 * a monolithic embedded bundle.
 *
 * On routes mapped to the step-handler reference page (the flow editor), the
 * topic list additionally offers "Installed Handlers" - the live catalog of
 * this instance with each plugin's own documentation page (Pillar 8), which
 * the bundled reference page cannot know. The two views interconnect: on the
 * reference page, handler ids the live catalog has documentation for render
 * as links into the per-handler pages, and the step editor's Handler tab
 * deep-links here through the help bus (openHelp with a handler id).
 *
 * The documentation-site base URL comes from the public /auth/config payload
 * (fetched once per app session and memoized). The external "full
 * documentation" link renders only when a configured value arrives - never a
 * hardcoded fallback, so a locked-down deployment that sets
 * HEGEMONY_DOCS_BASE_URL to an empty string shows no external link at all.
 *
 * UX notes:
 * - Mapped pages render as a topic switcher, first topic active; the "All
 *   topics" chip is always last and opens the full index of bundled pages
 *   (HelpTopicIndex), so the whole corpus is reachable from any screen.
 * - Routes without mapped docs open straight into that index.
 */

import { useQuery } from '@tanstack/react-query';
import * as React from 'react';
import { matchRoutes, useLocation } from 'react-router-dom';

import { fetchStepHandlerTypes } from '@/api/client';
import { consumeHelpRequest, onOpenHelp } from '@/components/help/helpBus';
import { HelpMarkdown } from '@/components/help/HelpMarkdown';
import { HelpTopicIndex } from '@/components/help/HelpTopicIndex';
import { InstalledHandlersTopic } from '@/components/help/InstalledHandlersTopic';
import { Button } from '@/components/ui/button';
import { HELP_LOADERS, HELP_TITLES, ROUTE_HELP } from '@/generated/help-manifest';
import { cn } from '@/lib/utils';

/** One config fetch per app session, shared across drawer opens. */
let docsBaseUrlPromise: Promise<string> | null = null;

function fetchDocsBaseUrl(): Promise<string> {
  docsBaseUrlPromise ??= fetch('/api/auth/config')
    .then((response) => (response.ok ? response.json() : null))
    .then((config: { docs_base_url?: string } | null) =>
      (config?.docs_base_url ?? '').replace(/\/+$/, ''),
    )
    .catch(() => {
      // Allow a retry on the next drawer open instead of caching a failure.
      docsBaseUrlPromise = null;
      return '';
    });
  return docsBaseUrlPromise;
}

function useDocsBaseUrl(): string {
  const [docsBaseUrl, setDocsBaseUrl] = React.useState('');
  React.useEffect(() => {
    let active = true;
    void fetchDocsBaseUrl().then((url) => {
      if (active && url) setDocsBaseUrl(url);
    });
    return () => {
      active = false;
    };
  }, []);
  return docsBaseUrl;
}

// Route objects once; matchRoutes applies react-router's ranking, so literal
// segments beat :param siblings regardless of manifest order.
const ROUTE_OBJECTS = Object.keys(ROUTE_HELP).map((pattern) => ({ path: `/${pattern}` }));

// Stable identity for the no-docs case: the topic-reset effect depends on
// the returned array, and a fresh [] every render would loop it.
const NO_DOCS: readonly string[] = [];

function docsForPathname(pathname: string): readonly string[] {
  const matches = matchRoutes(ROUTE_OBJECTS, pathname);
  const matched = matches?.[0]?.route.path;
  if (!matched) return NO_DOCS;
  return ROUTE_HELP[matched.slice(1)] ?? NO_DOCS;
}

/** The synthetic topic id for the live handler catalog (not a doc path). */
const HANDLERS_TOPIC = 'installed-handlers';
/** The synthetic topic id for the all-topics index (always offered). */
const BROWSE_TOPIC = 'all-topics';
/** The bundled page whose presence makes the live-handlers topic relevant. */
const STEP_HANDLERS_PAGE = 'docs/reference/step-handlers.md';

/** Session-lifetime cache of loaded (already transformed) pages. */
const loadedPages = new Map<string, string>();

function useHelpPage(path: string | null): { markdown: string | null; failed: boolean } {
  const [state, setState] = React.useState<{
    path: string | null;
    markdown: string | null;
    failed: boolean;
  }>({ path: null, markdown: null, failed: false });

  React.useEffect(() => {
    if (!path) return undefined;
    const cached = loadedPages.get(path);
    if (cached !== undefined) {
      setState({ path, markdown: cached, failed: false });
      return undefined;
    }
    const loader = HELP_LOADERS[path];
    if (!loader) {
      setState({ path, markdown: null, failed: true });
      return undefined;
    }
    let active = true;
    loader()
      .then((markdown) => {
        loadedPages.set(path, markdown);
        if (active) setState({ path, markdown, failed: false });
      })
      .catch(() => {
        if (active) setState({ path, markdown: null, failed: true });
      });
    return () => {
      active = false;
    };
  }, [path]);

  if (!path || state.path !== path) return { markdown: null, failed: false };
  return { markdown: state.markdown, failed: state.failed };
}

export default function HelpDrawerContent() {
  const { pathname } = useLocation();
  const docsBaseUrl = useDocsBaseUrl();
  const docPaths = docsForPathname(pathname);
  const topics = React.useMemo(
    () => (docPaths.includes(STEP_HANDLERS_PAGE) ? [...docPaths, HANDLERS_TOPIC] : [...docPaths]),
    [docPaths],
  );
  const [activeTopic, setActiveTopic] = React.useState<string | null>(null);
  // A monotonic id makes re-requesting the same handler re-trigger the jump.
  const [handlerRequest, setHandlerRequest] = React.useState<{
    seq: number;
    handlerId: string;
  } | null>(null);
  const requestSeq = React.useRef(0);

  const openHandlerPage = React.useCallback((handlerId: string) => {
    requestSeq.current += 1;
    setHandlerRequest({ seq: requestSeq.current, handlerId });
    setActiveTopic(HANDLERS_TOPIC);
  }, []);

  // The topic a help link asked for, with the route it was asked on. The
  // route reset below honours it, so the topic still wins when the effects run
  // again (React's development double mount runs the reset after the request
  // was consumed).
  const requestedTopic = React.useRef<{ topic: string; pathname: string } | null>(null);

  // Reset the active topic whenever the route (and its doc set) changes.
  React.useEffect(() => {
    const requested = requestedTopic.current;
    if (requested && requested.pathname !== pathname) {
      // A request belongs to the route it was made on; another route starts afresh.
      requestedTopic.current = null;
    }
    setActiveTopic(
      requested && requested.pathname === pathname ? requested.topic : (topics[0] ?? null),
    );
  }, [pathname, topics]);

  // Deep-link requests from the help bus (the Handler tab's documentation
  // link): consume on mount and on every re-open while already mounted.
  // Declared after the route reset so the mount-time ordering lets the
  // deep link win over the default first topic.
  React.useEffect(() => {
    const apply = () => {
      const request = consumeHelpRequest();
      if (request?.handlerId) {
        requestedTopic.current = { topic: HANDLERS_TOPIC, pathname: window.location.pathname };
        openHandlerPage(request.handlerId);
      } else if (request?.page && HELP_TITLES[request.page] !== undefined) {
        requestedTopic.current = { topic: request.page, pathname: window.location.pathname };
        setActiveTopic(request.page);
      }
    };
    apply();
    return onOpenHelp(apply);
  }, [openHandlerPage]);

  // A link (or the all-topics index) may lead to any bundled page, not only
  // this route's topics - guides cross-reference the reference pages freely.
  // Such a page renders as a transient "visiting" topic with a chip of its
  // own, so the reader sees where they are and can click back to the route's
  // topics. The live handler catalog can be visited the same way, and the
  // "All topics" index is always the last chip.
  const visitingTopic =
    activeTopic &&
    !topics.includes(activeTopic) &&
    activeTopic !== BROWSE_TOPIC &&
    (HELP_TITLES[activeTopic] !== undefined || activeTopic === HANDLERS_TOPIC)
      ? activeTopic
      : null;
  const currentTopic =
    activeTopic &&
    (topics.includes(activeTopic) || visitingTopic !== null || activeTopic === BROWSE_TOPIC)
      ? activeTopic
      : (topics[0] ?? BROWSE_TOPIC);
  const chipTopics = [...topics, ...(visitingTopic ? [visitingTopic] : []), BROWSE_TOPIC];
  const currentPath =
    currentTopic === HANDLERS_TOPIC || currentTopic === BROWSE_TOPIC
      ? null
      : (currentTopic ?? null);
  const { markdown, failed } = useHelpPage(currentPath);

  // On the bundled step-handler reference page, handler ids the live catalog
  // has documentation for become links to the per-handler pages - the
  // reference stays the pinned-set snapshot, the links lead to this instance.
  const { data: handlerTypes } = useQuery({
    queryKey: ['step-handler-types'],
    queryFn: fetchStepHandlerTypes,
    staleTime: 5 * 60 * 1000,
    enabled: currentPath === STEP_HANDLERS_PAGE,
  });
  const handlerDocs = React.useMemo(() => {
    if (!handlerTypes) return undefined;
    const available: ReadonlySet<string> = new Set(
      handlerTypes.filter((item) => item.has_docs).map((item) => item.handler_id),
    );
    return available.size > 0 ? { available, open: openHandlerPage } : undefined;
  }, [handlerTypes, openHandlerPage]);

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex flex-wrap gap-1">
        {chipTopics.map((topic) => (
          <Button
            key={topic}
            variant={topic === currentTopic ? 'secondary' : 'ghost'}
            size="sm"
            className={cn('h-7 text-xs', topic !== currentTopic && 'text-muted-foreground')}
            onClick={() => setActiveTopic(topic)}
          >
            {topic === HANDLERS_TOPIC
              ? 'Installed Handlers'
              : topic === BROWSE_TOPIC
                ? 'All topics'
                : (HELP_TITLES[topic] ?? topic)}
          </Button>
        ))}
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto pr-1">
        {currentTopic === BROWSE_TOPIC ? (
          <HelpTopicIndex
            onOpenPage={setActiveTopic}
            onOpenHandlers={() => setActiveTopic(HANDLERS_TOPIC)}
          />
        ) : currentTopic === HANDLERS_TOPIC ? (
          <InstalledHandlersTopic requested={handlerRequest} />
        ) : currentPath ? (
          failed ? (
            <p className="text-sm text-destructive">
              Failed to load this help page. Reload the app and retry.
            </p>
          ) : markdown === null ? (
            <p className="text-sm text-muted-foreground">Loading help…</p>
          ) : (
            <HelpMarkdown
              docPath={currentPath}
              markdown={markdown}
              docsBaseUrl={docsBaseUrl}
              onNavigate={setActiveTopic}
              handlerDocs={handlerDocs}
            />
          )
        ) : (
          <p className="text-sm text-muted-foreground">
            No page-specific help for this screen yet.
            {docsBaseUrl ? ' Browse the full documentation for guides and reference material.' : ''}
          </p>
        )}
      </div>
      {docsBaseUrl && (
        <div className="border-t border-border pt-3">
          <a
            href={docsBaseUrl}
            target="_blank"
            rel="noreferrer"
            className="text-sm text-primary underline underline-offset-2"
          >
            Open full documentation
          </a>
        </div>
      )}
    </div>
  );
}
