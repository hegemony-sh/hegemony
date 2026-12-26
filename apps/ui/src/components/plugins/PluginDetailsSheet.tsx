// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * PluginDetailsSheet - one installed plugin in full: what is wrong and how to
 * fix it, its package and versions, and every type it adds with its settings.
 */
import type { ReactNode } from 'react';
import { ArrowRight, BookOpen, ChevronRight } from 'lucide-react';
import { Link } from 'react-router-dom';

import type { InstalledPluginTypeInfo } from '@/api/contract';
import { usePermissions } from '@/auth';
import { openHelp } from '@/components/help/helpBus';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { pluginProblem, type PluginRow } from '@/lib/installedPlugins';
import { cn } from '@/lib/utils';

import { PluginStateBadge } from './PluginStateBadge';

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 break-words">{children}</dd>
    </>
  );
}

function TypeRow({ type, onOpenDocs }: { type: InstalledPluginTypeInfo; onOpenDocs: () => void }) {
  const fields = type.config_fields ?? [];
  const capabilities = type.capabilities ?? [];
  const resources = type.supported_resources ?? [];
  const hasFacts =
    Boolean(type.base_transport) ||
    capabilities.length > 0 ||
    resources.length > 0 ||
    fields.length > 0;
  return (
    <Collapsible>
      <CollapsibleTrigger className="group flex w-full items-center gap-2 px-3 py-2 text-left text-sm transition-colors hover:bg-accent">
        <ChevronRight
          aria-hidden="true"
          className="h-4 w-4 shrink-0 text-muted-foreground transition-transform group-data-[state=open]:rotate-90"
        />
        <span className="min-w-0 flex-1 truncate font-medium">{type.display_name}</span>
        {type.hidden && <Badge variant="outline">Hidden</Badge>}
        <code className="shrink-0 text-xs text-muted-foreground">{type.type_name}</code>
      </CollapsibleTrigger>
      <CollapsibleContent>
        <div className="space-y-3 pb-3 pl-9 pr-3 pt-1 text-sm">
          {type.description && <p className="text-muted-foreground">{type.description}</p>}
          {type.hidden && (
            <p className="text-muted-foreground">
              Not offered when you add something new. The platform uses it itself, or it keeps older
              configuration working.
            </p>
          )}
          {hasFacts && (
            <dl className="grid grid-cols-[6rem_1fr] gap-x-3 gap-y-2 text-xs">
              {type.base_transport && <Fact label="Sends through">{type.base_transport}</Fact>}
              {capabilities.length > 0 && <Fact label="Supports">{capabilities.join(', ')}</Fact>}
              {resources.length > 0 && <Fact label="Syncs">{resources.join(', ')}</Fact>}
              {fields.length > 0 && (
                <Fact label="Settings">
                  <span className="font-mono">{fields.join(', ')}</span>
                </Fact>
              )}
            </dl>
          )}
          {type.has_docs && (
            <Button
              variant="link"
              size="sm"
              className="h-auto gap-1.5 p-0"
              aria-label={`Documentation for ${type.display_name}`}
              onClick={onOpenDocs}
            >
              <BookOpen className="h-4 w-4 text-muted-foreground" />
              Documentation
            </Button>
          )}
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}

function PluginDetails({ row, onClose }: { row: PluginRow; onClose: () => void }) {
  const { can } = usePermissions();
  const { plugin, types, usedOn } = row;
  const problem = pluginProblem(plugin);
  const failed = plugin.state === 'failed';
  // Still running although its package is gone; a missing version alone does not say so.
  const removed = plugin.state === 'restart_required' && plugin.loaded && !plugin.version;

  return (
    <>
      <SheetHeader className="block px-6 py-5">
        <div className="flex flex-wrap items-center gap-2 pr-8">
          <SheetTitle className="text-lg">{plugin.name}</SheetTitle>
          <PluginStateBadge state={plugin.state} />
        </div>
        <SheetDescription className="mt-2">{plugin.summary ?? row.groupLabel}</SheetDescription>
      </SheetHeader>
      <div className="flex-1 space-y-6 overflow-y-auto px-6 py-5">
        {problem && (
          <div
            role="note"
            className={cn(
              'rounded-md border px-3 py-2.5 text-sm',
              failed
                ? 'border-destructive/30 bg-destructive/10'
                : 'border-warning/30 bg-warning/10',
            )}
          >
            <p
              className={cn(
                'break-words font-medium',
                plugin.load_error && 'whitespace-pre-wrap font-mono text-xs leading-5',
              )}
            >
              {problem.what}
            </p>
            <p className="mt-1 text-muted-foreground">{problem.fix}</p>
          </div>
        )}
        <dl className="grid grid-cols-[7rem_1fr] gap-x-3 gap-y-2 text-sm">
          <Fact label="Kind">{row.groupLabel}</Fact>
          <Fact label="Package">{plugin.distribution ?? 'Unknown'}</Fact>
          <Fact label="Installed">
            {plugin.version ?? (removed ? 'Not installed' : 'Unknown version')}
          </Fact>
          <Fact label="Running">
            {plugin.loaded ? (plugin.loaded_version ?? 'Unknown version') : 'Not running'}
          </Fact>
        </dl>
        {types.length > 0 && (
          <section aria-labelledby="plugin-types">
            <h3 id="plugin-types" className="mb-2 text-sm font-medium">
              What it adds{' '}
              <span className="font-normal text-muted-foreground">({types.length})</span>
            </h3>
            <div className="divide-y divide-border rounded-md border border-border">
              {types.map((type) => (
                <TypeRow
                  key={type.type_name}
                  type={type}
                  onOpenDocs={() => {
                    // The Help drawer is a sheet of its own, so this one makes way.
                    onClose();
                    openHelp({ handlerId: type.type_name });
                  }}
                />
              ))}
            </div>
          </section>
        )}
        {usedOn && types.length > 0 && can(usedOn.requires.method, usedOn.requires.path) && (
          <Button asChild variant="outline" size="sm">
            <Link to={usedOn.to}>
              {usedOn.label}
              <ArrowRight className="ml-1 h-4 w-4" />
            </Link>
          </Button>
        )}
      </div>
    </>
  );
}

export function PluginDetailsSheet({
  row,
  onClose,
}: {
  row: PluginRow | null;
  onClose: () => void;
}) {
  return (
    <Sheet open={row !== null} onOpenChange={(open) => !open && onClose()}>
      <SheetContent className="w-full sm:w-[520px]">
        {row && <PluginDetails key={row.key} row={row} onClose={onClose} />}
      </SheetContent>
    </Sheet>
  );
}
