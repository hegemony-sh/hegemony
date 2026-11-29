// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * InstalledHandlersTopic - the Help drawer's live step-handler catalog.
 *
 * The bundled step-handler reference page describes the demo set this release
 * pins; this topic is its runtime counterpart: the handlers actually
 * installed on this instance (the same catalog the editor's picker offers),
 * each with its one-line description, and - for handlers whose plugin wheel
 * ships a documentation page - the full page, fetched on demand and rendered
 * in the attributed plugin frame. This is the drawer half of Pillar 8; the
 * step editor's Handler tab deep-links to these pages (via the help bus),
 * and the bundled step-handler reference page links here for every handler
 * the live catalog has documentation for.
 */

import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, BookOpen } from 'lucide-react';
import * as React from 'react';

import { fetchStepHandlerDoc, fetchStepHandlerTypes } from '@/api/client';
import { PluginDocFrame, PluginDocMarkdown } from '@/components/help/PluginDocMarkdown';
import { Button } from '@/components/ui/button';

function HandlerPage({ handlerId, onBack }: { handlerId: string; onBack: () => void }) {
  const { data, isLoading, isError } = useQuery({
    queryKey: ['step-handler-doc', handlerId],
    queryFn: () => fetchStepHandlerDoc(handlerId),
    staleTime: 5 * 60 * 1000,
  });

  const attribution = data
    ? [data.distribution ?? data.source_package, data.version].filter(Boolean).join(' ')
    : '';

  return (
    <div className="space-y-2">
      <Button variant="ghost" size="sm" className="h-7 gap-1 px-2 text-xs" onClick={onBack}>
        <ArrowLeft className="h-3.5 w-3.5" />
        All handlers
      </Button>
      {isLoading && <p className="text-sm text-muted-foreground">Loading documentation…</p>}
      {isError && (
        <p className="text-sm text-destructive">
          Failed to load this handler&apos;s documentation. Check the API and retry.
        </p>
      )}
      {data && (
        <PluginDocFrame attribution={attribution}>
          <PluginDocMarkdown markdown={data.markdown} />
        </PluginDocFrame>
      )}
    </div>
  );
}

interface InstalledHandlersTopicProps {
  /** Deep-link request: jump straight to this handler's page (seq re-fires). */
  requested?: { seq: number; handlerId: string } | null;
}

export function InstalledHandlersTopic({ requested }: InstalledHandlersTopicProps) {
  const [selected, setSelected] = React.useState<string | null>(() => requested?.handlerId ?? null);
  React.useEffect(() => {
    if (requested) setSelected(requested.handlerId);
  }, [requested]);
  const { data, isLoading, isError } = useQuery({
    queryKey: ['step-handler-types'],
    queryFn: fetchStepHandlerTypes,
    staleTime: 5 * 60 * 1000,
  });

  if (selected) {
    return <HandlerPage handlerId={selected} onBack={() => setSelected(null)} />;
  }
  if (isLoading) {
    return <p className="text-sm text-muted-foreground">Loading the handler catalog…</p>;
  }
  if (isError || !data) {
    return (
      <p className="text-sm text-destructive">
        Failed to load the handler catalog. Check the API and retry.
      </p>
    );
  }

  const visible = data.filter((item) => !item.hidden);
  const categories = Array.from(new Set(visible.map((item) => item.category ?? 'Other')));

  return (
    <div className="space-y-3 text-sm">
      <p className="text-muted-foreground">
        The handlers installed on this instance — what the editor&apos;s picker offers. (The step
        handler reference page describes the demo set this release pins.) Handlers marked with a
        book ship their own documentation page.
      </p>
      {categories.map((category) => (
        <div key={category} className="space-y-1.5">
          <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            {category}
          </p>
          {visible
            .filter((item) => (item.category ?? 'Other') === category)
            .map((item) =>
              item.has_docs ? (
                <button
                  key={item.handler_id}
                  type="button"
                  onClick={() => setSelected(item.handler_id)}
                  className="block w-full rounded-md border border-border px-2.5 py-1.5 text-left hover:bg-muted/50"
                >
                  <span className="flex items-center gap-1.5 font-medium">
                    <BookOpen className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                    {item.display_name}
                    <code className="text-xs font-normal text-muted-foreground">
                      {item.handler_id}
                    </code>
                  </span>
                  {item.description && (
                    <span className="mt-0.5 block text-xs text-muted-foreground">
                      {item.description}
                    </span>
                  )}
                </button>
              ) : (
                <div key={item.handler_id} className="rounded-md px-2.5 py-1.5">
                  <span className="flex items-center gap-1.5 font-medium">
                    {item.display_name}
                    <code className="text-xs font-normal text-muted-foreground">
                      {item.handler_id}
                    </code>
                  </span>
                  {item.description && (
                    <span className="mt-0.5 block text-xs text-muted-foreground">
                      {item.description}
                    </span>
                  )}
                </div>
              ),
            )}
        </div>
      ))}
    </div>
  );
}
