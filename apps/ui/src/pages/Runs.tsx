// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Runs - the run list, with live status and the deleted view.
 *
 * Rows show what triggered each run, since "why did this run" is the first
 * question asked of any run list. Deleting is soft: a run moves to the deleted
 * view, from where it can be restored or removed for good.
 *
 * Child runs (started by a parent flow's `flow.run` step) are grouped by
 * default: the active list shows top-level runs only, each with a summary of
 * every run below it, and a row opens into that tree (ChildRunRows). One
 * action can start a dozen runs, and as rows of their own they buried
 * everything else. Grouped rows trade the Finished column for that summary.
 * "Child runs: Flat" is the old list, one row per run. The
 * mode lives in the URL like the filters (`children=flat`), and this browser
 * remembers the last choice for a bare /runs. The Subflow trigger filter
 * means nothing in grouped mode, so it is not offered there; a link that asks
 * for it opens flat. The deleted view is always flat.
 */

import { useCallback, useState, useEffect } from 'react';
import { useNavigate, Link, useSearchParams } from 'react-router-dom';
import { Play, Trash2, X } from 'lucide-react';
import { deleteRun, restoreRun, permanentDeleteRun } from '../api/client';
import { useRunsPage, useRunFilterOptions, useInvalidateQueries } from '@/lib/queries';
import type { RunListParams } from '../api/client';
import type { RunListItem } from '../api/contract';
import {
  DataTable,
  hasActiveTableFilters,
  selectFilterValues,
  textFilterValue,
  type Column,
  type ColumnFilterOption,
  type TableFilterState,
  type TableRowExpansion,
} from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { runStatusVariant } from '../lib/runStatus';
import { StatusBadge } from '../components/StatusBadge';
import { PageHeader } from '../layout/PageHeader';
import { Button } from '@/components/ui/button';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent } from '@/components/ui/card';
import { TableTabs } from '../components/TableTabsContainer';
import { ToggleButtonGroup } from '../components/ToggleButtonGroup';
import { DeletedTabActions } from '../components/DeletedTabActions';
import { ChildRunRows } from '../components/runs/ChildRunRows';
import { RunsInsideSummary } from '../components/runs/RunsInsideSummary';
import { MaintenanceWindowDetails } from '../components/runs/MaintenanceWindowDetails';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { SharedBadge } from '../lib/table-cells';
import { useSharedOrgSwitch } from '../lib/useSharedOrgSwitch';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { formatDuration, calculateDuration } from '../lib/formatters';
import {
  DEFAULT_SORT,
  SINCE_OPTIONS,
  parseRunsUrlState,
  readStoredChildRunsMode,
  sinceCutoffIso,
  storeChildRunsMode,
  writeRunsUrlState,
  type ChildRunsMode,
  type RunsTab,
  type RunsUrlState,
} from '../lib/runListUrlState';

function getRunDuration(run: RunListItem): string {
  if (run.finished_at && run.duration !== null && run.duration !== undefined) {
    return formatDuration(run.duration);
  }
  if (run.started_at && !run.finished_at) {
    return calculateDuration(run.started_at, null);
  }
  return '-';
}

function formatDate(dateStr: string): string {
  return new Date(dateStr).toLocaleString();
}

function renderTriggeredBy(run: RunListItem): React.ReactNode {
  if (run.parent_run_id) {
    const parentRunLabel = run.parent_run_name || `Run ${run.parent_run_id.slice(0, 8)}`;
    return (
      <span className="inline-flex items-center gap-1 text-sm text-muted-foreground">
        {run.parent_flow_id ? (
          <Link
            to={`/flows/${run.parent_flow_id}`}
            className="font-medium text-info hover:text-foreground hover:underline"
            onClick={(e) => e.stopPropagation()}
          >
            {run.parent_flow_name || 'Parent flow'}
          </Link>
        ) : (
          <span className="font-medium text-muted-foreground">
            {run.parent_flow_name || 'Parent flow'}
          </span>
        )}
        {run.parent_flow_definition_version ? (
          <span className="text-xs text-muted-foreground">
            v{run.parent_flow_definition_version}
          </span>
        ) : null}
        <span>·</span>
        <Link
          to={`/runs/${run.parent_run_id}`}
          className="font-medium text-info hover:text-foreground hover:underline"
          onClick={(e) => e.stopPropagation()}
        >
          {parentRunLabel}
        </Link>
      </span>
    );
  }

  if (run.webhook_endpoint_name && run.webhook_endpoint_id) {
    return (
      <Link
        to={`/webhooks/${run.webhook_endpoint_id}`}
        className="text-sm text-foreground/70 hover:text-foreground hover:underline"
        onClick={(e) => e.stopPropagation()}
      >
        {run.webhook_endpoint_name}
      </Link>
    );
  }

  if (run.schedule_name && run.schedule_id) {
    return (
      <span className="inline-flex items-center gap-1 text-sm text-muted-foreground">
        <Link
          to={`/schedules/${run.schedule_id}`}
          className="font-medium text-info hover:text-foreground hover:underline"
          onClick={(e) => e.stopPropagation()}
        >
          {run.schedule_name}
        </Link>
        {run.created_by ? <span>· by {run.created_by}</span> : null}
      </span>
    );
  }

  if (run.schedule_name) {
    return (
      <span className="inline-flex items-center gap-1 text-sm text-muted-foreground">
        <span className="font-medium text-info">{run.schedule_name}</span>
        {run.created_by ? <span>· by {run.created_by}</span> : null}
      </span>
    );
  }

  if (run.created_by) {
    return (
      <span className="text-sm text-muted-foreground" title={`Manual run by ${run.created_by}`}>
        {run.created_by}
      </span>
    );
  }

  return <span className="text-xs text-muted-foreground italic">Manual</span>;
}

// Format display targets for table cell
function formatDisplayTargets(
  displayTargets: Record<string, unknown> | null | undefined,
): React.ReactNode {
  if (!displayTargets) return '-';
  const entries = Object.entries(displayTargets);
  if (entries.length === 0) return '-';

  return (
    <div className="display-targets">
      {entries.map(([role, devices]) => {
        const deviceList = Array.isArray(devices) ? (devices as string[]) : [];
        if (deviceList.length === 0) return null;
        return (
          <div key={role} className="target-group">
            <span className="target-role">{role}:</span>
            {deviceList.map((device, idx) => (
              <span key={idx} className="target-device">
                {device}
              </span>
            ))}
          </div>
        );
      })}
    </div>
  );
}

// Get display targets as plain text for sorting/filtering
function getDisplayTargetsText(displayTargets: Record<string, unknown> | null | undefined): string {
  if (!displayTargets) return '';
  const entries = Object.entries(displayTargets);
  if (entries.length === 0) return '';
  return entries
    .map(([role, devices]) => {
      const deviceList = Array.isArray(devices) ? (devices as string[]) : [];
      return `${role}: ${deviceList.join(', ')}`;
    })
    .join('; ');
}

const TRIGGERED_BY_LABELS: Record<string, string> = {
  manual: 'Manual',
  schedule: 'Schedule',
  webhook: 'Webhook',
  subflow: 'Subflow',
};

const CHILD_RUNS_MODES = [
  { value: 'grouped', label: 'Grouped' },
  { value: 'flat', label: 'Flat' },
] as const;

/** The filters without the Subflow trigger, which only flat mode can show. */
function withoutSubflowTrigger(filters: TableFilterState): TableFilterState {
  const triggers = filters.triggered_by;
  if (!Array.isArray(triggers) || !triggers.includes('subflow')) return filters;
  const next = { ...filters };
  const kept = triggers.filter((trigger) => trigger !== 'subflow');
  if (kept.length > 0) next.triggered_by = kept;
  else delete next.triggered_by;
  return next;
}

/** Map server-provided filter facets to dropdown options. */
function toFilterOptions(
  values: string[] | undefined,
  labels?: Record<string, string>,
): ColumnFilterOption[] {
  return (values ?? []).map((value) => ({ value, label: labels?.[value] ?? value }));
}

export default function Runs() {
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();

  // The query string is the single source of truth for this view, so a
  // filtered list can be linked to and bookmarked. Nothing is mirrored into
  // component state: that would just be a second copy to keep in sync.
  const [searchParams, setSearchParams] = useSearchParams();
  // A URL without `children` opens the way this browser last left the list.
  const [preferredChildren, setPreferredChildren] =
    useState<ChildRunsMode>(readStoredChildRunsMode);
  const view = parseRunsUrlState(searchParams, preferredChildren);
  const { tab: activeTab, page, perPage, sort, filters, since } = view;
  // The mode of the active list; the deleted view is always flat.
  const groupChildren = view.children === 'grouped';
  const showGrouped = groupChildren && activeTab === 'active';

  const updateView = useCallback(
    (patch: Partial<RunsUrlState>) => {
      setSearchParams(
        (current) => {
          const merged = { ...parseRunsUrlState(current, preferredChildren), ...patch };
          return writeRunsUrlState(current, merged);
        },
        // Filter typing fires per keystroke; without replace every character
        // would become its own history entry.
        { replace: true },
      );
    },
    [preferredChildren, setSearchParams],
  );

  const setChildRunsMode = useCallback(
    (mode: ChildRunsMode) => {
      storeChildRunsMode(mode);
      setPreferredChildren(mode);
      // Grouping changes what a page holds, so start over at page 1. A Subflow
      // filter would leave the grouped list empty, so it goes.
      updateView({
        children: mode,
        page: 1,
        filters: mode === 'grouped' ? withoutSubflowTrigger(filters) : filters,
      });
    },
    [filters, updateView],
  );

  // Open groups (top-level runs) and, inside them, child runs whose own
  // children are folded away. Neither belongs in the URL: they are a glance,
  // not a view anyone links to.
  const [expandedRunIds, setExpandedRunIds] = useState<ReadonlySet<string>>(() => new Set());
  const [collapsedChildIds, setCollapsedChildIds] = useState<ReadonlySet<string>>(() => new Set());
  const toggleInSet = (current: ReadonlySet<string>, id: string, present: boolean) => {
    const next = new Set(current);
    if (present) next.add(id);
    else next.delete(id);
    return next;
  };

  const setActiveTab = useCallback(
    (next: RunsTab) => {
      // Sort defaults differ per tab, so a tab switch carrying the previous
      // tab's default would silently pin the wrong column.
      const carriedSort =
        sort.columnId === DEFAULT_SORT[activeTab].columnId &&
        sort.direction === DEFAULT_SORT[activeTab].direction
          ? DEFAULT_SORT[next]
          : sort;
      updateView({ tab: next, page: 1, sort: carriedSort });
    },
    [activeTab, sort, updateView],
  );

  // The trailing window is not a column filter (there is no completion-time
  // column), so it is applied as a request bound and shown as a chip.
  const finishedAfter = sinceCutoffIso(since);
  const createdByFilter = selectFilterValues(filters, 'created_by') ?? [];

  // React Query hooks - automatic caching, deduplication, and smart polling
  const {
    data: runsPage,
    isLoading: runsLoading,
    error: runsError,
  } = useRunsPage({
    deletedOnly: false,
    // Both tabs stay mounted so the tab bar can show both counts, but only
    // the visible one is paged: the other just needs its total.
    page: activeTab === 'active' ? page : 1,
    perPage: activeTab === 'active' ? perPage : 1,
    sortBy: (sort.columnId as RunListParams['sort_by'] | null) ?? undefined,
    sortDir: sort.direction,
    statuses: selectFilterValues(filters, 'status'),
    name: textFilterValue(filters, 'name'),
    flowNames: selectFilterValues(filters, 'flow_name'),
    triggeredBy: selectFilterValues(filters, 'triggered_by'),
    createdBy: selectFilterValues(filters, 'created_by'),
    finishedAfter,
    // Grouped, the tab count and pages count top-level runs too, whichever
    // tab is showing; the summaries are only worth fetching for the rows.
    topLevel: groupChildren,
    includeDescendants: showGrouped,
  });
  const {
    data: deletedRunsPage,
    isLoading: deletedRunsLoading,
    error: deletedRunsError,
  } = useRunsPage({
    deletedOnly: true,
    page: activeTab === 'deleted' ? page : 1,
    perPage: activeTab === 'deleted' ? perPage : 1,
    sortBy: (sort.columnId as RunListParams['sort_by'] | null) ?? undefined,
    sortDir: sort.direction,
    statuses: selectFilterValues(filters, 'status'),
    name: textFilterValue(filters, 'name'),
    flowNames: selectFilterValues(filters, 'flow_name'),
    // Filters are shared across tabs now that they come from the URL, so the
    // deleted tab has to honour ?trigger= too even though it shows no column
    // for it — otherwise the filter is silently ignored on that tab.
    triggeredBy: selectFilterValues(filters, 'triggered_by'),
    createdBy: selectFilterValues(filters, 'created_by'),
    finishedAfter,
  });
  // Existing values for the dropdown filters, scoped per tab.
  const { data: activeFilterOptions } = useRunFilterOptions(false, groupChildren);
  const { data: deletedFilterOptions } = useRunFilterOptions(true);
  const { invalidateRuns } = useInvalidateQueries();

  const runs = runsPage?.items ?? [];
  const runsTotal = runsPage?.total ?? 0;
  const deletedRuns = deletedRunsPage?.items ?? [];
  const deletedRunsTotal = deletedRunsPage?.total ?? 0;

  const loading = runsLoading || deletedRunsLoading;
  const [error, setError] = useState<string | null>(null);
  const [restoring, setRestoring] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [permanentDeleteConfirmId, setPermanentDeleteConfirmId] = useState<string | null>(null);
  const [softDeleteConfirmId, setSoftDeleteConfirmId] = useState<string | null>(null);

  // Set error from queries
  useEffect(() => {
    const queryError = runsError || deletedRunsError;
    if (queryError) {
      setError(queryError instanceof Error ? queryError.message : 'Failed to load data');
    }
  }, [runsError, deletedRunsError]);

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading runs...
      </div>
    );
  }

  const handleRestoreRun = async (runId: string) => {
    setRestoring(runId);
    setError(null);
    try {
      await restoreRun(runId);
      invalidateRuns();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to restore run');
    } finally {
      setRestoring(null);
    }
  };

  const handlePermanentDeleteRun = async (runId: string) => {
    setDeleting(runId);
    setError(null);
    try {
      await permanentDeleteRun(runId);
      invalidateRuns();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to permanently delete run');
    } finally {
      setDeleting(null);
      setPermanentDeleteConfirmId(null);
    }
  };

  const handleSoftDeleteRun = async (runId: string) => {
    setDeleting(runId);
    setError(null);
    try {
      await deleteRun(runId);
      invalidateRuns();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete run');
    } finally {
      setDeleting(null);
      setSoftDeleteConfirmId(null);
    }
  };

  // Define table columns
  const columns: Column<RunListItem>[] = [
    {
      id: 'status',
      header: 'Status',
      accessor: (run) => {
        const badge = (
          <StatusBadge status={runStatusVariant(run.status)} showDot>
            {run.status}
          </StatusBadge>
        );
        // A run waiting for its maintenance window shows the window on hover.
        if (run.status !== 'WAITING_WINDOW' || !run.maintenance_window) return badge;
        return (
          <Tooltip>
            <TooltipTrigger asChild>
              {/* A button: focusable and announced, and a click or tap shows
                  the details instead of opening the run. */}
              <button
                type="button"
                onClick={(event) => event.stopPropagation()}
                className="inline-flex cursor-help"
                aria-label="WAITING_WINDOW: show the maintenance window"
              >
                {badge}
              </button>
            </TooltipTrigger>
            <TooltipContent>
              <MaintenanceWindowDetails window={run.maintenance_window} />
            </TooltipContent>
          </Tooltip>
        );
      },
      sortValue: (run) => run.status,
      filterValue: (run) => run.status,
      filterType: 'select',
      filterOptions: toFilterOptions(activeFilterOptions?.statuses),
    },
    {
      id: 'name',
      header: 'Name',
      accessor: (run) => (
        <span className="inline-flex items-center gap-2">
          <span className="font-mono text-sm" title={run.name}>
            {run.name}
          </span>
          {run.shared && <SharedBadge onClick={switchToSharedOrg} />}
        </span>
      ),
      className: 'max-w-[200px] truncate',
      sortValue: (run) => run.name,
      filterValue: (run) => run.name,
    },
    {
      id: 'flow_name',
      header: 'Flow',
      accessor: (run) => (
        <div className="flex items-center gap-1">
          <span>{run.flow_name}</span>
          {run.flow_definition_version && (
            <span className="text-xs text-muted-foreground">v{run.flow_definition_version}</span>
          )}
          {!run.flow_definition_version && (
            <span className="text-xs text-muted-foreground italic">legacy unversioned</span>
          )}
        </div>
      ),
      sortValue: (run) => run.flow_name,
      filterValue: (run) => run.flow_name,
      filterType: 'select',
      filterOptions: toFilterOptions(activeFilterOptions?.flow_names),
    },
    {
      id: 'triggered_by',
      header: 'Triggered By',
      accessor: (run) => renderTriggeredBy(run),
      sortable: false,
      filterType: 'select',
      filterOptions: toFilterOptions(activeFilterOptions?.triggered_by, TRIGGERED_BY_LABELS),
    },
    {
      id: 'targets',
      header: 'Targets',
      accessor: (run) => formatDisplayTargets(run.display_targets_json || {}),
      className: 'max-w-[250px]',
      sortValue: (run) => getDisplayTargetsText(run.display_targets_json || {}),
      filterValue: (run) => getDisplayTargetsText(run.display_targets_json || {}),
      sortable: false,
      filterable: false,
    },
    {
      id: 'created_at',
      header: 'Created',
      accessor: (run) => formatDate(run.created_at),
      sortValue: (run) => run.created_at,
      filterValue: (run) => run.created_at,
      filterable: false,
    },
    // Grouped rows make room for Runs inside by leaving Finished out; the list
    // still sorts unfinished runs first, and Flat shows the column.
    ...(showGrouped
      ? []
      : [
          {
            id: 'finished_at',
            header: 'Finished',
            accessor: (run: RunListItem) =>
              run.finished_at ? (
                formatDate(run.finished_at)
              ) : (
                <span className="text-warning">—</span>
              ),
            sortValue: (run: RunListItem) => run.finished_at ?? '',
            filterValue: (run: RunListItem) => run.finished_at ?? '',
            filterable: false,
          },
        ]),
    {
      id: 'duration',
      header: 'Duration',
      accessor: (run) => getRunDuration(run),
      sortValue: (run) => run.duration ?? 0,
      filterValue: (run) => String(run.duration ?? ''),
      filterable: false,
    },
    ...(showGrouped
      ? [
          {
            id: 'runs_inside',
            header: 'Runs inside',
            accessor: (run: RunListItem) => (
              <RunsInsideSummary
                summary={run.descendants}
                runStatus={run.status}
                maintenanceWindow={run.maintenance_window}
              />
            ),
            className: 'min-w-36',
            sortable: false,
            filterable: false,
          },
        ]
      : []),
    {
      header: 'Actions',
      accessor: (run) =>
        run.shared ? null : (
          <div className="flex gap-1">
            <Button
              size="sm"
              variant="ghost"
              className="text-destructive hover:text-destructive"
              onClick={(e) => {
                e.stopPropagation();
                setSoftDeleteConfirmId(run.id);
              }}
              disabled={deleting === run.id}
              title="Delete run"
            >
              <Trash2 className="h-3 w-3" />
            </Button>
          </div>
        ),
      className: 'w-[50px]',
      sortable: false,
      filterable: false,
    },
  ];

  // Child rows line up under these, so they need the same order and sizes.
  const childColumns = columns.map((column) => ({
    id: column.id ?? column.header,
    className: column.className,
  }));
  const canExpand = (run: RunListItem) => (run.descendants?.total ?? 0) > 0;
  const expansion: TableRowExpansion<RunListItem> | undefined = showGrouped
    ? {
        canExpand,
        expandedKeys: expandedRunIds,
        onExpandedChange: (runId, expanded) =>
          setExpandedRunIds((current) => toggleInSet(current, runId, expanded)),
        toggleLabel: (run, expanded) =>
          `${expanded ? 'Collapse' : 'Expand'} the runs inside ${run.name}`,
        renderExpanded: (run, layout) => (
          <ChildRunRows
            run={run}
            layout={layout}
            columns={childColumns}
            collapsed={collapsedChildIds}
            onCollapsedChange={(runId, collapse) =>
              setCollapsedChildIds((current) => toggleInSet(current, runId, collapse))
            }
            onOpenRun={(runId) => navigate(`/runs/${runId}`)}
            renderTargets={(targets) => formatDisplayTargets(targets || {})}
          />
        ),
      }
    : undefined;
  const expandableRunIds = runs.filter(canExpand).map((run) => run.id);
  const expandAll = () => {
    setExpandedRunIds((current) => new Set([...current, ...expandableRunIds]));
    setCollapsedChildIds(new Set());
  };
  const collapseAll = () => {
    setExpandedRunIds(new Set());
    setCollapsedChildIds(new Set());
  };

  // Columns for deleted runs
  const deletedColumns: Column<RunListItem>[] = [
    {
      id: 'name',
      header: 'Name',
      accessor: (run) => (
        <div className="flex items-center gap-2">
          <span className="font-mono text-sm text-muted-foreground line-through" title={run.name}>
            {run.name}
          </span>
          <span className="text-xs px-1.5 py-0.5 bg-destructive/10 text-destructive rounded">
            Deleted
          </span>
        </div>
      ),
      className: 'max-w-[200px] truncate',
      sortValue: (run) => run.name,
      filterValue: (run) => run.name,
    },
    {
      id: 'flow_name',
      header: 'Flow',
      accessor: (run) => <span className="text-muted-foreground">{run.flow_name}</span>,
      sortValue: (run) => run.flow_name,
      filterValue: (run) => run.flow_name,
      filterType: 'select',
      filterOptions: toFilterOptions(deletedFilterOptions?.flow_names),
    },
    {
      id: 'status',
      header: 'Status (at delete)',
      accessor: (run) => (
        <StatusBadge status={runStatusVariant(run.status)} showDot>
          {run.status}
        </StatusBadge>
      ),
      sortValue: (run) => run.status,
      filterValue: (run) => run.status,
      filterType: 'select',
      filterOptions: toFilterOptions(deletedFilterOptions?.statuses),
    },
    {
      id: 'created_at',
      header: 'Created',
      accessor: (run) => (
        <span className="text-muted-foreground">{formatDate(run.created_at)}</span>
      ),
      sortValue: (run) => run.created_at,
      filterValue: (run) => run.created_at,
      filterable: false,
    },
    {
      id: 'deleted_at',
      header: 'Deleted At',
      accessor: (run) =>
        run.deleted_at ? (
          <span className="text-muted-foreground">{new Date(run.deleted_at).toLocaleString()}</span>
        ) : (
          <span className="text-muted-foreground italic">—</span>
        ),
      sortValue: (run) => run.deleted_at || '',
      filterValue: (run) => run.deleted_at || '',
      sortable: false,
      filterable: false,
    },
    {
      header: 'Actions',
      accessor: (run) => (
        <DeletedTabActions
          onRestore={(e) => {
            e.stopPropagation();
            handleRestoreRun(run.id);
          }}
          onDelete={(e) => {
            e.stopPropagation();
            setPermanentDeleteConfirmId(run.id);
          }}
          isRestoring={restoring === run.id}
          isDeleting={deleting === run.id}
          restoreTooltip="Restore run"
          deleteTooltip="Permanently delete"
        />
      ),
      className: 'w-[100px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div className="space-y-6">
      <PageHeader title="Runs">
        <div className="flex items-center gap-4">
          {/* Filtering down to zero rows keeps the table mounted, so the tab
              switcher has to stay too — otherwise the filter that emptied the
              page also removes the way back to the other tab. The window lives
              outside `filters`, so it needs saying separately. */}
          {(runsTotal > 0 ||
            deletedRunsTotal > 0 ||
            hasActiveTableFilters(filters) ||
            since !== null) && (
            <TableTabs
              tabs={[
                { label: 'Active', value: 'active', count: runsTotal },
                { label: 'Deleted', value: 'deleted', count: deletedRunsTotal },
              ]}
              activeTab={activeTab}
              onTabChange={(v) => setActiveTab(v as RunsTab)}
            />
          )}
          <PermissionButton
            requires={{ method: 'POST', path: '/runs' }}
            onClick={() => navigate('/runs/new')}
            className="gap-2"
          >
            <Play className="h-4 w-4" /> New Run
          </PermissionButton>
        </div>
      </PageHeader>

      {createdByFilter.length > 0 && (
        <div className="flex items-center gap-2 text-sm">
          <span className="text-muted-foreground">Showing runs started by</span>
          <span className="inline-flex items-center gap-1.5 rounded-md border border-border bg-muted px-2 py-1 text-xs font-medium">
            {createdByFilter.join(', ')}
            <button
              type="button"
              onClick={() => {
                const next = { ...filters };
                delete next.created_by;
                updateView({ filters: next, page: 1 });
              }}
              className="text-muted-foreground hover:text-foreground"
              aria-label="Clear the creator filter"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </span>
        </div>
      )}

      {since !== null && (
        <div className="flex items-center gap-2 text-sm">
          <span className="text-muted-foreground">Showing runs that finished in the</span>
          <span className="inline-flex items-center gap-1.5 rounded-md border border-border bg-muted px-2 py-1 text-xs font-medium">
            {SINCE_OPTIONS[since].label}
            <button
              type="button"
              onClick={() => updateView({ since: null, page: 1 })}
              className="text-muted-foreground hover:text-foreground"
              aria-label="Clear the time window filter"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </span>
        </div>
      )}

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      {/* Runs Table. While filters are active, a zero-result response keeps
          the table (and its filter row) mounted so filters can be cleared. */}
      {runsTotal === 0 &&
      deletedRunsTotal === 0 &&
      !hasActiveTableFilters(filters) &&
      since === null ? (
        <EmptyState
          title="No runs yet"
          description="Click the 'New Run' button above to get started."
        />
      ) : (
        <Card>
          <CardContent className="pt-6">
            {activeTab === 'active' && (
              <div className="mb-4 flex flex-wrap items-center justify-end gap-3">
                <div className="flex items-center gap-2">
                  <span className="text-sm text-muted-foreground">Child runs</span>
                  <ToggleButtonGroup
                    label="Child runs"
                    options={CHILD_RUNS_MODES}
                    value={view.children}
                    onValueChange={setChildRunsMode}
                  />
                </div>
                {showGrouped && (
                  <div className="flex items-center gap-2">
                    <Button
                      size="sm"
                      variant="outline"
                      className="h-8"
                      onClick={expandAll}
                      disabled={expandableRunIds.length === 0}
                    >
                      Expand all
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      className="h-8"
                      onClick={collapseAll}
                      disabled={expandedRunIds.size === 0 && collapsedChildIds.size === 0}
                    >
                      Collapse all
                    </Button>
                  </div>
                )}
              </div>
            )}
            {activeTab === 'active' && (
              <>
                {runs.length === 0 && !hasActiveTableFilters(filters) && since === null ? (
                  <EmptyState
                    title="No active runs"
                    description="All runs have been deleted. Check the Deleted tab to restore them."
                  />
                ) : (
                  <DataTable
                    columns={columns}
                    data={runs}
                    keyAccessor="id"
                    onRowClick={(run) => navigate(`/runs/${run.id}`)}
                    emptyMessage="No runs match the current filters."
                    expansion={expansion}
                    remoteOperations
                    sortState={sort}
                    onSortStateChange={(next) => updateView({ sort: next, page: 1 })}
                    filterState={filters}
                    onFilterStateChange={(next) => updateView({ filters: next, page: 1 })}
                    pagination={{
                      currentPage: page,
                      pageSize: perPage,
                      total: runsTotal,
                      onPageChange: (next) => updateView({ page: next }),
                      onPageSizeChange: (size) => updateView({ perPage: size, page: 1 }),
                    }}
                  />
                )}
              </>
            )}

            {activeTab === 'deleted' && (
              <>
                {deletedRuns.length === 0 && !hasActiveTableFilters(filters) && since === null ? (
                  <EmptyState
                    title="No deleted runs"
                    description="Deleted runs will appear here."
                  />
                ) : (
                  <DataTable
                    columns={deletedColumns}
                    data={deletedRuns}
                    keyAccessor="id"
                    emptyMessage="No runs match the current filters."
                    remoteOperations
                    sortState={sort}
                    onSortStateChange={(next) => updateView({ sort: next, page: 1 })}
                    filterState={filters}
                    onFilterStateChange={(next) => updateView({ filters: next, page: 1 })}
                    pagination={{
                      currentPage: page,
                      pageSize: perPage,
                      total: deletedRunsTotal,
                      onPageChange: (next) => updateView({ page: next }),
                      onPageSizeChange: (size) => updateView({ perPage: size, page: 1 }),
                    }}
                  />
                )}
              </>
            )}
          </CardContent>
        </Card>
      )}

      {/* Permanent Delete Confirmation Dialog */}
      <ConfirmDialog
        open={permanentDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setPermanentDeleteConfirmId(null)}
        title="Permanently Delete Run"
        description="Are you sure you want to permanently delete this run? This action cannot be undone."
        confirmLabel="Permanently Delete"
        onConfirm={() => {
          if (permanentDeleteConfirmId) handlePermanentDeleteRun(permanentDeleteConfirmId);
        }}
        loading={deleting !== null}
        variant="destructive"
      />

      {/* Soft Delete Confirmation Dialog */}
      <ConfirmDialog
        open={softDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setSoftDeleteConfirmId(null)}
        title="Delete Run"
        description="Are you sure you want to delete this run? You can restore it from the Deleted tab."
        confirmLabel="Delete"
        onConfirm={() => {
          if (softDeleteConfirmId) handleSoftDeleteRun(softDeleteConfirmId);
        }}
        loading={deleting !== null}
        variant="destructive"
      />
    </div>
  );
}
