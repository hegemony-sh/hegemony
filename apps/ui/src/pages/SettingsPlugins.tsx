// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsPlugins - the consolidated overview of installed out-of-tree plugins.
 *
 * Plugins that failed to load or wait for a restart are listed first, with what
 * to do. Below them, one table holds every plugin, grouped by kind, with the
 * types it adds; the search also finds a plugin by those types. A row opens a
 * side panel with the plugin's details.
 *
 * The page describes the API process only: workers load their own copies of the
 * plugins and do not report them yet.
 */
import { useEffect, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { AlertTriangle, CircleCheck, Puzzle, Search, X } from 'lucide-react';
import { useSearchParams } from 'react-router-dom';

import { getInstalledPlugins } from '@/api/client';
import { RequirePermission } from '@/auth';
import { DataTable, type Column, type TableGrouping } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { PluginDetailsSheet } from '@/components/plugins/PluginDetailsSheet';
import { PLUGIN_STATE_LABELS, PluginStateBadge } from '@/components/plugins/PluginStateBadge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { PageHeader } from '@/layout/PageHeader';
import {
  pluginProblem,
  pluginRows,
  rowMatches,
  typeMatches,
  type PluginRow,
} from '@/lib/installedPlugins';

/** How many types a row names before it counts the rest. */
const TYPES_SHOWN = 3;

const GROUPING: TableGrouping<PluginRow> = {
  groupOf: (row) => ({
    key: row.group,
    label: row.groupLabel,
    hint: row.groupHint,
    rank: row.groupRank,
  }),
};

function AddedTypes({ row, query }: { row: PluginRow; query: string }) {
  if (row.types.length === 0) {
    return <span className="text-muted-foreground">Nothing until it is loaded</span>;
  }
  const isHit = (type: PluginRow['types'][number]) => query !== '' && typeMatches(type, query);
  // Matches first, or the reason a row was found could be hidden in "and 2 more".
  const ordered = [...row.types.filter(isHit), ...row.types.filter((type) => !isHit(type))];
  const more = ordered.length - TYPES_SHOWN;
  return (
    <span>
      {ordered.slice(0, TYPES_SHOWN).map((type, index) => (
        <span key={type.type_name}>
          {index > 0 && ', '}
          {isHit(type) ? (
            <mark className="rounded-sm bg-primary/20 px-0.5 font-medium text-foreground">
              {type.display_name}
            </mark>
          ) : (
            type.display_name
          )}
        </span>
      ))}
      {more > 0 && <span className="text-muted-foreground"> and {more} more</span>}
    </span>
  );
}

function VersionCell({ row }: { row: PluginRow }) {
  const { plugin } = row;
  if (plugin.state === 'restart_required' && plugin.loaded) {
    return (
      <span className="whitespace-nowrap">
        <span className="text-muted-foreground">{plugin.loaded_version ?? 'unknown'} → </span>
        {plugin.version ?? 'removed'}
      </span>
    );
  }
  return plugin.version ?? <span className="text-muted-foreground">unknown</span>;
}

function PluginProblems({
  rows,
  total,
  onOpen,
}: {
  rows: PluginRow[];
  total: number;
  onOpen: (row: PluginRow) => void;
}) {
  if (rows.length === 0) {
    return (
      <p className="flex items-center gap-2 text-sm">
        <CircleCheck aria-hidden="true" className="h-4 w-4 shrink-0 text-success" />
        All {total} plugins are loaded.
      </p>
    );
  }
  return (
    <section
      aria-labelledby="plugin-problems"
      className="rounded-md border border-warning/30 bg-card"
    >
      <h2
        id="plugin-problems"
        className="flex items-center gap-2 px-4 py-3 text-sm font-medium text-foreground"
      >
        <AlertTriangle aria-hidden="true" className="h-4 w-4 shrink-0 text-warning" />
        {rows.length} of {total} plugins {rows.length === 1 ? 'needs' : 'need'} attention
      </h2>
      <ul className="divide-y divide-border border-t border-border">
        {rows.map((row) => (
          <li key={row.key} className="flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-2.5">
            <span className="w-36 shrink-0">
              <PluginStateBadge state={row.plugin.state} />
            </span>
            <span className="w-44 shrink-0 text-sm">
              <span className="block font-medium">{row.plugin.name}</span>
              <span className="block text-xs text-muted-foreground">{row.groupLabel}</span>
            </span>
            <span className="line-clamp-2 min-w-48 flex-1 break-words text-sm text-muted-foreground">
              {pluginProblem(row.plugin)?.what}
            </span>
            <Button
              variant="outline"
              size="sm"
              aria-label={`How to fix ${row.plugin.name}`}
              onClick={() => onOpen(row)}
            >
              How to fix
            </Button>
          </li>
        ))}
      </ul>
    </section>
  );
}

function SettingsPluginsContent() {
  const [params, setParams] = useSearchParams();
  const [search, setSearch] = useState(() => params.get('q') ?? '');
  const [openKey, setOpenKey] = useState(() => params.get('plugin'));
  const query = search.trim().toLowerCase();

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['installed-plugins'],
    queryFn: getInstalledPlugins,
  });

  const rows = useMemo(() => pluginRows(data?.groups ?? []), [data]);
  const visibleRows = useMemo(
    () => (query === '' ? rows : rows.filter((row) => rowMatches(row, query))),
    [query, rows],
  );
  const problems = useMemo(
    () => [
      ...rows.filter((row) => row.plugin.state === 'failed'),
      ...rows.filter((row) => row.plugin.state === 'restart_required'),
    ],
    [rows],
  );
  const openRow = rows.find((row) => row.key === openKey) ?? null;

  // The query string follows the search and the open plugin, so either can be
  // linked. It is not where they live: the router applies a change a moment
  // later, and an input that waits for it loses letters typed quickly.
  useEffect(() => {
    const next = new URLSearchParams(params);
    if (search === '') next.delete('q');
    else next.set('q', search);
    if (openKey === null) next.delete('plugin');
    else next.set('plugin', openKey);
    if (next.toString() !== params.toString()) setParams(next, { replace: true });
  }, [openKey, params, search, setParams]);

  const openDetails = (row: PluginRow) => setOpenKey(row.key);

  const columns = useMemo<Column<PluginRow>[]>(
    () => [
      {
        id: 'plugin',
        header: 'Plugin',
        // A link-like button, so the row also opens from the keyboard; the
        // click itself is the row's own.
        accessor: ({ plugin }) => (
          <button
            type="button"
            className="rounded-sm text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <span className="block font-medium">{plugin.name}</span>
            <span className="block text-xs text-muted-foreground">
              {plugin.distribution ?? 'unknown package'}
            </span>
          </button>
        ),
        sortValue: ({ plugin }) => plugin.name,
        className: 'w-[280px]',
      },
      {
        id: 'adds',
        header: 'Adds',
        accessor: (row) => <AddedTypes row={row} query={query} />,
      },
      {
        id: 'version',
        header: 'Version',
        accessor: (row) => <VersionCell row={row} />,
        className: 'w-[160px]',
      },
      {
        id: 'status',
        header: 'Status',
        accessor: ({ plugin }) => <PluginStateBadge state={plugin.state} />,
        sortValue: ({ plugin }) => PLUGIN_STATE_LABELS[plugin.state],
        filterValue: ({ plugin }) => PLUGIN_STATE_LABELS[plugin.state],
        filterType: 'select',
        className: 'w-[180px]',
      },
    ],
    [query],
  );

  return (
    <div className="space-y-6">
      <PageHeader title="Installed Plugins" backTo={{ label: 'Settings', to: '/settings' }} />
      <p className="text-sm text-muted-foreground">
        The plugins this API runs and what each one adds. Whoever operates the platform installs
        them; this page only shows them. Workers need most of the same plugins, but are not checked
        here.
      </p>

      {isError ? (
        <EmptyState
          icon={<Puzzle className="h-8 w-8" />}
          title="Could not load installed plugins"
          description="The API did not answer. Try again in a moment."
          action={
            <Button variant="outline" size="sm" onClick={() => void refetch()}>
              Try again
            </Button>
          }
        />
      ) : isLoading ? (
        <p role="status" className="text-sm text-muted-foreground">
          Loading…
        </p>
      ) : rows.length === 0 ? (
        <EmptyState
          icon={<Puzzle className="h-8 w-8" />}
          title="No plugins installed"
          description="Without plugins there are no steps, secret backends or notification types to use."
        />
      ) : (
        <>
          <PluginProblems rows={problems} total={rows.length} onOpen={openDetails} />
          <div className="relative w-full sm:w-80">
            <Search
              aria-hidden="true"
              className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground"
            />
            <Input
              aria-label="Search plugins"
              placeholder="Search plugins and what they add"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              className="h-9 pl-8 pr-8"
            />
            {search !== '' && (
              <button
                type="button"
                aria-label="Clear search"
                onClick={() => setSearch('')}
                className="absolute right-2 top-1/2 -translate-y-1/2 rounded-sm p-0.5 text-muted-foreground opacity-70 hover:opacity-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
          <DataTable
            columns={columns}
            data={visibleRows}
            keyAccessor="key"
            onRowClick={openDetails}
            grouping={GROUPING}
            emptyMessage="No plugin matches."
          />
        </>
      )}

      <PluginDetailsSheet row={openRow} onClose={() => setOpenKey(null)} />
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
