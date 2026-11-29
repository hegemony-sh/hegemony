// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * AuditLog - the filterable record of who changed what.
 *
 * Every row answers when, who, what object, which action, with what outcome;
 * the detail dialog adds the request, the details, and a field-level diff.
 * The query string is the single source of truth for the view (filters, date
 * range, sort, page, open entry), so an investigation can be linked to.
 *
 * Read-only by design: entries are written by the API and are not editable or
 * deletable from the UI, which is the whole point of having them.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { History, Trash2, BarChart3, X } from 'lucide-react';
import { runAuditLogCleanup, type AuditLogEntry, type AuditLogListParams } from '../api/client';
import {
  useAuditLogEntry,
  useAuditLogs,
  useAuditLogFilterOptions,
  useAuditLogStats,
  useInvalidateQueries,
} from '../lib/queries';
import { formatDateWithOffset, formatTimeAgo } from '../lib/formatters';
import {
  DataTable,
  hasActiveTableFilters,
  selectFilterValues,
  textFilterValue,
  type Column,
  type ColumnFilterOption,
  type TableFilterState,
} from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { PageHeader } from '../layout/PageHeader';
import { AuditEntryDetailDialog } from '../components/audit/AuditEntryDetailDialog';
import {
  DEFAULT_SORT,
  SINCE_OPTIONS,
  dateRangeForView,
  isoToLocalInput,
  localInputToIso,
  parseAuditLogUrlState,
  writeAuditLogUrlState,
  type AuditLogUrlState,
  type AuditSortColumn,
  type SinceToken,
} from '../lib/auditLogUrlState';
import { summarizeChanges } from '../lib/auditDiff';
import {
  actionBadgeVariant,
  actorLabel,
  humanizeAction,
  humanizeAuthMethod,
  humanizeResourceType,
  outcomeBadgeVariant,
  resourceRoute,
  shortId,
} from '../lib/auditPresentation';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Card, CardContent } from '@/components/ui/card';
import { MultiSelect } from '@/components/ui/multi-select';
import { useAuth, usePermissions } from '@/auth';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog';

const SINCE_PRESETS: SinceToken[] = ['24h', '7d', '30d'];

export default function AuditLog() {
  const [statsOpen, setStatsOpen] = useState(false);
  const [cleanupLoading, setCleanupLoading] = useState(false);
  const [cleanupMessage, setCleanupMessage] = useState<string | null>(null);

  // Resolve org_id → name for the Organization column (platform admins see all orgs).
  const { orgs } = useAuth();
  const orgNameById = useMemo(() => new Map(orgs.map((o) => [o.id, o.name])), [orgs]);

  // Members of an organization read its entries; retention cleanup spans every
  // organization and stays with platform admins. can() answers true while the
  // capabilities load, so the control stays hidden until the answer is known.
  const { can, isLoading: permissionsLoading, isError: permissionsFailed } = usePermissions();
  const canCleanup =
    !permissionsLoading && !permissionsFailed && can('POST', '/audit-logs/cleanup');

  // The URL is the view state; nothing here is a second copy of it.
  const [searchParams, setSearchParams] = useSearchParams();
  const view = parseAuditLogUrlState(searchParams);
  const { page, perPage, sort, filters, since, from, to, entry: entryId } = view;

  const updateView = useCallback(
    (patch: Partial<AuditLogUrlState>) => {
      setSearchParams(
        (current) =>
          writeAuditLogUrlState(current, { ...parseAuditLogUrlState(current), ...patch }),
        // Filter typing fires per keystroke; without replace every character
        // would become its own history entry.
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const dateRange = useMemo(() => dateRangeForView({ since, from, to }), [since, from, to]);

  const queryParams = useMemo((): AuditLogListParams => {
    return {
      page,
      per_page: perPage,
      sort_by: (sort.columnId as AuditSortColumn | null) ?? undefined,
      sort_dir: sort.direction,
      org_ids: selectFilterValues(filters, 'org'),
      actions: selectFilterValues(filters, 'action'),
      resource_types: selectFilterValues(filters, 'resource_type'),
      outcomes: selectFilterValues(filters, 'outcome'),
      event_types: selectFilterValues(filters, 'event_type'),
      actor: textFilterValue(filters, 'actor'),
      resource: textFilterValue(filters, 'resource'),
      ...dateRange,
    };
  }, [dateRange, filters, page, perPage, sort]);

  const { data: logsData, isLoading: loading, error: queryError } = useAuditLogs(queryParams);
  const { data: filterOptions } = useAuditLogFilterOptions();
  const { data: stats, isLoading: statsLoading } = useAuditLogStats();
  const { invalidateAuditLogs } = useInvalidateQueries();

  // The open entry comes from the URL; it is usually on the current page, and
  // otherwise (a shared link) fetched on its own.
  const entries = logsData?.items ?? [];
  const entryFromPage = entryId ? (entries.find((item) => item.id === entryId) ?? null) : null;
  const { data: fetchedEntry, isError: entryMissing } = useAuditLogEntry(
    entryId && !entryFromPage ? entryId : null,
  );
  const selectedEntry: AuditLogEntry | null = entryFromPage ?? fetchedEntry ?? null;

  // A stale `?entry=` (deleted by retention, or mistyped) shows a banner once.
  // It has to clear when a different entry opens: dismissing it calls
  // `updateView({ entry: null })`, which would otherwise close the dialog the
  // user had just opened from a row.
  const [missingEntryId, setMissingEntryId] = useState<string | null>(null);
  useEffect(() => {
    if (entryMissing && entryId) setMissingEntryId(entryId);
    else if (!entryMissing) setMissingEntryId((current) => (current === entryId ? current : null));
  }, [entryMissing, entryId]);

  const orgFilterOptions = useMemo(
    (): ColumnFilterOption[] =>
      (filterOptions?.org_ids ?? []).map((value) => ({
        value,
        label: value === 'platform' ? 'Platform' : (orgNameById.get(value) ?? shortId(value)),
      })),
    [filterOptions, orgNameById],
  );
  const toOptions = (
    values: string[] | undefined,
    labelFor: (value: string) => string = (value) => value,
  ): ColumnFilterOption[] => (values ?? []).map((value) => ({ value, label: labelFor(value) }));

  const total = logsData?.total ?? 0;
  const error = queryError instanceof Error ? queryError.message : null;
  const hasActiveFilters =
    hasActiveTableFilters(filters) || since !== null || from !== null || to !== null;

  const handleCleanup = async () => {
    setCleanupLoading(true);
    setCleanupMessage(null);
    try {
      const result = await runAuditLogCleanup();
      setCleanupMessage(result.message);
      invalidateAuditLogs();
    } catch (err) {
      setCleanupMessage(err instanceof Error ? err.message : 'Cleanup failed');
    } finally {
      setCleanupLoading(false);
    }
  };

  const setFilters = (next: TableFilterState) => updateView({ filters: next, page: 1 });

  const columns: Column<AuditLogEntry>[] = [
    {
      id: 'ts',
      header: 'Time',
      accessor: (entry) => (
        <div className="flex flex-col whitespace-nowrap">
          <span data-testid="audit-time">{formatDateWithOffset(entry.ts, { seconds: true })}</span>
          <span className="text-xs text-muted-foreground">{formatTimeAgo(entry.ts)}</span>
        </div>
      ),
      sortable: true,
      filterable: false,
    },
    {
      id: 'org',
      header: 'Organization',
      accessor: (entry) =>
        entry.org_id ? (
          <span className="text-sm">
            {orgNameById.get(entry.org_id) ?? (
              <span className="font-mono text-xs text-muted-foreground">
                {shortId(entry.org_id)}
              </span>
            )}
          </span>
        ) : (
          <span className="text-xs text-muted-foreground">Platform</span>
        ),
      sortable: false,
      filterType: 'select',
      filterOptions: orgFilterOptions,
    },
    {
      id: 'action',
      header: 'Action',
      accessor: (entry) => (
        <div className="flex flex-col gap-0.5">
          <Badge variant={actionBadgeVariant(entry.action)} className="w-fit">
            {humanizeAction(entry.action)}
          </Badge>
          <span className="font-mono text-[11px] text-muted-foreground">{entry.event_type}</span>
        </div>
      ),
      sortable: true,
      filterType: 'select',
      filterOptions: toOptions(filterOptions?.actions, humanizeAction),
    },
    {
      id: 'resource_type',
      header: 'Object',
      accessor: (entry) => {
        const route = resourceRoute(entry.resource_type, entry.resource_id, entry.action);
        return (
          <div className="flex flex-col">
            <span className="font-medium">{humanizeResourceType(entry.resource_type)}</span>
            {entry.resource_name &&
              (route ? (
                <Link
                  to={route}
                  onClick={(event) => event.stopPropagation()}
                  className="max-w-[220px] truncate text-sm underline-offset-2 hover:underline"
                  data-testid="audit-object-link"
                >
                  {entry.resource_name}
                </Link>
              ) : (
                <span className="max-w-[220px] truncate text-sm">{entry.resource_name}</span>
              ))}
            {entry.resource_id && (
              <span className="max-w-[220px] truncate font-mono text-xs text-muted-foreground">
                {entry.resource_id}
              </span>
            )}
          </div>
        );
      },
      sortable: true,
      filterType: 'select',
      filterOptions: toOptions(filterOptions?.resource_types, humanizeResourceType),
    },
    {
      id: 'changes',
      header: 'Changes',
      accessor: (entry) => {
        const summary = summarizeChanges(entry.details_json);
        return summary ? (
          <span className="text-sm" data-testid="audit-changes">
            {summary}
          </span>
        ) : (
          <span className="text-xs text-muted-foreground">—</span>
        );
      },
      sortable: false,
      filterable: false,
    },
    {
      id: 'actor',
      header: 'Actor',
      accessor: (entry) => {
        const method = humanizeAuthMethod(entry.actor_auth_method);
        return (
          <div className="flex flex-col">
            <span>{actorLabel(entry)}</span>
            {entry.actor_sub && entry.actor_sub !== entry.actor_username && (
              <span className="max-w-[160px] truncate text-xs text-muted-foreground">
                {entry.actor_sub}
              </span>
            )}
            <span className="flex flex-wrap items-center gap-1 text-xs text-muted-foreground">
              {method && (
                <Badge
                  variant="outline"
                  className="px-1 py-0 text-[10px]"
                  data-testid="audit-auth-badge"
                >
                  {method}
                </Badge>
              )}
              {entry.client_ip && <span>{entry.client_ip}</span>}
            </span>
          </div>
        );
      },
      sortable: true,
      filterable: true,
    },
    {
      id: 'outcome',
      header: 'Outcome',
      accessor: (entry) => (
        <Badge variant={outcomeBadgeVariant(entry.outcome)} className="capitalize">
          {entry.outcome}
        </Badge>
      ),
      sortable: true,
      filterType: 'select',
      filterOptions: toOptions(filterOptions?.outcomes),
    },
  ];

  if (loading && entries.length === 0 && !logsData) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading audit log...
      </div>
    );
  }

  const eventTypeOptions = (filterOptions?.event_types ?? []).map((value) => ({
    value,
    label: value,
  }));
  const selectedEventTypes = selectFilterValues(filters, 'event_type') ?? [];

  return (
    <div className="space-y-6">
      <PageHeader title="Audit Log" backTo={{ label: 'Settings', to: '/settings' }}>
        <Button variant="outline" onClick={() => setStatsOpen(!statsOpen)} className="gap-2">
          <BarChart3 className="h-4 w-4" />
          {canCleanup ? 'Stats & Cleanup' : 'Stats'}
        </Button>
      </PageHeader>

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      {missingEntryId && (
        <div
          className="flex items-center justify-between rounded-md border border-warning/40 bg-warning/10 px-4 py-3 text-sm"
          data-testid="audit-entry-missing"
        >
          <span>
            Audit entry <span className="font-mono text-xs">{missingEntryId}</span> was not found.
            It may have been removed by retention.
          </span>
          <button
            type="button"
            className="text-muted-foreground hover:text-foreground"
            aria-label="Dismiss"
            onClick={() => {
              setMissingEntryId(null);
              updateView({ entry: null });
            }}
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      )}

      {/* Stats & Cleanup */}
      {statsOpen && (
        <div className="rounded-lg border border-border bg-card p-4 space-y-4">
          {statsLoading ? (
            <div className="text-muted-foreground">Loading stats...</div>
          ) : stats ? (
            <div className="grid grid-cols-1 md:grid-cols-5 gap-4 text-sm">
              <div className="space-y-1">
                <Label className="text-muted-foreground">Total Entries</Label>
                <p className="text-xl font-semibold">{stats.total_entries.toLocaleString()}</p>
              </div>
              <div className="space-y-1">
                <Label className="text-muted-foreground">Oldest Entry</Label>
                <p>{stats.oldest_entry ? formatDateWithOffset(stats.oldest_entry) : 'N/A'}</p>
              </div>
              <div className="space-y-1">
                <Label className="text-muted-foreground">Newest Entry</Label>
                <p>{stats.newest_entry ? formatDateWithOffset(stats.newest_entry) : 'N/A'}</p>
              </div>
              <div className="space-y-1">
                <Label className="text-muted-foreground">Retention Period</Label>
                <p>{stats.retention_days ? `${stats.retention_days} days` : 'Keep forever'}</p>
              </div>
              <div className="space-y-1">
                <Label className="text-muted-foreground">Eligible for Cleanup</Label>
                <p
                  className={
                    stats.entries_eligible_for_cleanup > 0 ? 'text-warning font-semibold' : ''
                  }
                >
                  {stats.entries_eligible_for_cleanup.toLocaleString()}
                </p>
              </div>
            </div>
          ) : (
            <div className="text-muted-foreground">Could not load stats</div>
          )}

          {cleanupMessage && (
            <div className="rounded-md border border-border bg-muted px-4 py-2 text-sm">
              {cleanupMessage}
            </div>
          )}

          <div className="flex gap-2">
            <Button variant="outline" onClick={() => invalidateAuditLogs()} disabled={statsLoading}>
              Refresh Stats
            </Button>
            {canCleanup && (
              <AlertDialog>
                <AlertDialogTrigger asChild>
                  <Button
                    variant="destructive"
                    disabled={cleanupLoading || !stats?.entries_eligible_for_cleanup}
                    className="gap-2"
                  >
                    <Trash2 className="h-4 w-4" />
                    Run Cleanup
                  </Button>
                </AlertDialogTrigger>
                <AlertDialogContent>
                  <AlertDialogHeader>
                    <AlertDialogTitle>Run Audit Log Cleanup?</AlertDialogTitle>
                    <AlertDialogDescription>
                      This will permanently delete{' '}
                      {stats?.entries_eligible_for_cleanup.toLocaleString()} audit log entries older
                      than {stats?.retention_days} days. This action cannot be undone.
                    </AlertDialogDescription>
                  </AlertDialogHeader>
                  <AlertDialogFooter>
                    <AlertDialogCancel>Cancel</AlertDialogCancel>
                    <AlertDialogAction
                      onClick={handleCleanup}
                      disabled={cleanupLoading}
                      className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                    >
                      Delete Old Entries
                    </AlertDialogAction>
                  </AlertDialogFooter>
                </AlertDialogContent>
              </AlertDialog>
            )}
          </div>
        </div>
      )}

      {/* Toolbar: date range, event types, clear */}
      <div
        className="flex flex-wrap items-end gap-3 rounded-lg border border-border bg-card p-3"
        data-testid="audit-toolbar"
      >
        <div className="flex items-center gap-1">
          {SINCE_PRESETS.map((token) => (
            <Button
              key={token}
              type="button"
              size="sm"
              variant={since === token && !from && !to ? 'default' : 'outline'}
              onClick={() =>
                updateView({ since: since === token ? null : token, from: null, to: null, page: 1 })
              }
              data-testid={`audit-since-${token}`}
            >
              {SINCE_OPTIONS[token].label.replace('last ', '')}
            </Button>
          ))}
        </div>
        <div className="space-y-1">
          <Label htmlFor="audit-from" className="text-xs text-muted-foreground">
            From (local time)
          </Label>
          <Input
            id="audit-from"
            type="datetime-local"
            className="h-8 w-[200px]"
            value={isoToLocalInput(from)}
            onChange={(event) =>
              updateView({ from: localInputToIso(event.target.value), since: null, page: 1 })
            }
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor="audit-to" className="text-xs text-muted-foreground">
            To (local time)
          </Label>
          <Input
            id="audit-to"
            type="datetime-local"
            className="h-8 w-[200px]"
            value={isoToLocalInput(to)}
            onChange={(event) =>
              updateView({ to: localInputToIso(event.target.value), since: null, page: 1 })
            }
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor="audit-object" className="text-xs text-muted-foreground">
            Object (type, name or id)
          </Label>
          <Input
            id="audit-object"
            className="h-8 w-[220px]"
            placeholder="core-router-01"
            value={(filters.resource as string) ?? ''}
            data-testid="audit-object-filter"
            onChange={(event) => {
              const nextFilters = { ...filters };
              if (event.target.value) nextFilters.resource = event.target.value;
              else delete nextFilters.resource;
              setFilters(nextFilters);
            }}
          />
        </div>
        <div className="min-w-[220px] space-y-1">
          <Label className="text-xs text-muted-foreground">Event types</Label>
          <MultiSelect
            options={eventTypeOptions}
            selected={selectedEventTypes}
            onChange={(next) => {
              const nextFilters = { ...filters };
              if (next.length > 0) nextFilters.event_type = next;
              else delete nextFilters.event_type;
              setFilters(nextFilters);
            }}
            placeholder="All event types"
            ariaLabel="Filter by event type"
            className="h-8"
          />
        </div>
        {hasActiveFilters && (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="gap-1"
            onClick={() => updateView({ filters: {}, since: null, from: null, to: null, page: 1 })}
            data-testid="audit-clear-filters"
          >
            <X className="h-3.5 w-3.5" />
            Clear filters
          </Button>
        )}
      </div>

      {/* Results */}
      <Card>
        <CardContent className="pt-6">
          {entries.length === 0 && !hasActiveFilters ? (
            <EmptyState
              icon={<History className="h-12 w-12" />}
              title="No audit entries found"
              description="Audit entries will appear here as changes are made to the system."
            />
          ) : (
            <DataTable
              columns={columns}
              data={entries}
              keyAccessor="id"
              onRowClick={(entry) => updateView({ entry: entry.id })}
              emptyMessage="No audit entries match the current filters."
              remoteOperations
              sortState={sort}
              onSortStateChange={(next) =>
                updateView({ sort: next.columnId ? next : DEFAULT_SORT, page: 1 })
              }
              filterState={filters}
              onFilterStateChange={setFilters}
              pagination={{
                currentPage: page,
                pageSize: perPage,
                total,
                onPageChange: (next) => updateView({ page: next }),
                onPageSizeChange: (size) => updateView({ perPage: size, page: 1 }),
              }}
            />
          )}
        </CardContent>
      </Card>

      <AuditEntryDetailDialog
        entry={selectedEntry}
        open={!!entryId && !!selectedEntry}
        onOpenChange={(open) => {
          if (!open) updateView({ entry: null });
        }}
        orgNameById={orgNameById}
      />
    </div>
  );
}
