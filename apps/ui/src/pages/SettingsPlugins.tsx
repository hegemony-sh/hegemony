// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsPlugins - the consolidated overview of installed out-of-tree plugins.
 *
 * For each entry-point group (inventory providers, notification transports, secret
 * backends) it lists the plugin packages discovered in the API environment and the full
 * metadata of every type registered in the running process. Type rows are collapsed to
 * one line (display name + state badges) and expand to the type code, description,
 * subsystem badges, and config fields, so a group with many types stays scannable.
 *
 * Types are shown per group, not per plugin: one entry point may register several type
 * strings, so the registries do not record which distribution a given type came from.
 */
import { useQuery } from '@tanstack/react-query';
import { ChevronRight, Puzzle } from 'lucide-react';

import { getInstalledPlugins } from '@/api/client';
import type { InstalledPluginGroup, InstalledPluginTypeInfo } from '@/api/contract';
import { RequirePermission } from '@/auth';
import { EmptyState } from '@/components/EmptyState';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { PageHeader } from '@/layout/PageHeader';

function TypeRow({ type }: { type: InstalledPluginTypeInfo }) {
  const fields = type.config_fields ?? [];
  return (
    <Collapsible>
      <CollapsibleTrigger className="group flex w-full items-center gap-2 p-2.5 text-left text-sm transition-colors hover:bg-accent">
        <ChevronRight className="h-4 w-4 shrink-0 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
        <span className="min-w-0 flex-1 truncate font-medium">{type.display_name}</span>
        <span className="flex shrink-0 items-center gap-1">
          {type.hidden && <Badge variant="warning">Hidden (legacy)</Badge>}
          {type.base_transport ? (
            <Badge variant="secondary">Preset → {type.base_transport}</Badge>
          ) : null}
        </span>
      </CollapsibleTrigger>
      <CollapsibleContent>
        <div className="space-y-2 pb-3 pl-9 pr-3">
          <div className="flex flex-wrap gap-1">
            <Badge variant="outline">{type.type_name}</Badge>
            {(type.capabilities ?? []).map((capability) => (
              <Badge key={capability} variant="secondary">
                {capability}
              </Badge>
            ))}
            {(type.supported_resources ?? []).map((resource) => (
              <Badge key={resource} variant="outline">
                {resource}
              </Badge>
            ))}
          </div>
          {type.description && <p className="text-xs text-muted-foreground">{type.description}</p>}
          {fields.length > 0 && (
            <div className="space-y-1">
              <p className="text-xs font-medium text-muted-foreground">Config fields</p>
              <div className="flex flex-wrap gap-1">
                {fields.map((field) => (
                  <Badge key={field} variant="outline" className="text-xs font-normal">
                    {field}
                  </Badge>
                ))}
              </div>
            </div>
          )}
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}

function PluginGroupCard({ group }: { group: InstalledPluginGroup }) {
  const types = group.types ?? [];
  return (
    <Card>
      <CardHeader>
        <div className="flex items-start justify-between gap-2">
          <CardTitle className="text-base">{group.label}</CardTitle>
          <span className="shrink-0 text-xs text-muted-foreground">
            {group.plugins.length} plugin{group.plugins.length === 1 ? '' : 's'} · {types.length}{' '}
            type{types.length === 1 ? '' : 's'}
          </span>
        </div>
        <CardDescription>
          <code className="text-xs">{group.group}</code>
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {group.plugins.length === 0 ? (
          <EmptyState
            title="No plugins installed"
            description="Install plugin wheels advertising this entry-point group to add types."
          />
        ) : (
          <div className="divide-y divide-border rounded-md border border-border">
            {group.plugins.map((plugin) => (
              <div key={plugin.name} className="space-y-1 p-2.5">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <p className="min-w-24 flex-1 truncate text-sm font-medium">{plugin.name}</p>
                  <span className="flex flex-wrap items-center gap-1">
                    {plugin.version ? (
                      <Badge variant="secondary">v{plugin.version}</Badge>
                    ) : (
                      <Badge variant="outline">version unknown</Badge>
                    )}
                    {plugin.restart_required ? (
                      <Badge variant="warning">
                        {plugin.loaded && plugin.loaded_version
                          ? `Restart required — running v${plugin.loaded_version}`
                          : 'Restart required'}
                      </Badge>
                    ) : (
                      <Badge variant="success">Loaded</Badge>
                    )}
                  </span>
                </div>
                <p className="truncate text-xs text-muted-foreground">
                  {plugin.distribution ?? 'unknown package'}
                </p>
              </div>
            ))}
          </div>
        )}
        {types.length > 0 && (
          <div className="space-y-2">
            <p className="text-sm font-medium">Registered types</p>
            <div className="divide-y divide-border rounded-md border border-border">
              {types.map((type) => (
                <TypeRow key={type.type_name} type={type} />
              ))}
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function SettingsPluginsContent() {
  const { data, isLoading, isError } = useQuery({
    queryKey: ['installed-plugins'],
    queryFn: getInstalledPlugins,
  });

  const groups = data?.groups ?? [];

  return (
    <div className="space-y-6">
      <PageHeader title="Installed Plugins" backTo={{ label: 'Settings', to: '/settings' }} />
      <p className="text-sm text-muted-foreground">
        Out-of-tree plugin packages discovered in this API environment, grouped by subsystem, with
        every registered type and its configuration fields (expand a type for details). Workers
        install the same wheels; restart both after installing so each registry reloads its entry
        points.
      </p>

      {isError ? (
        <EmptyState
          icon={<Puzzle className="h-8 w-8" />}
          title="Could not load installed plugins"
          description="The installed-plugins endpoint is unavailable."
        />
      ) : isLoading ? (
        <p className="text-sm text-muted-foreground">Loading…</p>
      ) : (
        <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-2 xl:grid-cols-3">
          {groups.map((group) => (
            <PluginGroupCard key={group.group} group={group} />
          ))}
        </div>
      )}
    </div>
  );
}

/**
 * Gate on the server-computed capability for GET /settings/plugins (the plugin:view
 * action) rather than a hardcoded role, so reallocating the action under
 * Settings → Permissions → Actions changes who sees this page without a UI change.
 * The content only mounts once access is confirmed, so the plugin query never fires
 * for a caller the backend would reject.
 */
export default function SettingsPlugins() {
  return (
    <RequirePermission
      method="GET"
      path="/settings/plugins"
      message="You do not have permission to view installed plugins."
    >
      <SettingsPluginsContent />
    </RequirePermission>
  );
}
