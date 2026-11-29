// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Flows List Page - View and manage flow definitions
 *
 * All flow editing uses the graph editor (FlowGraphPage).
 *
 * Search, grouping and the chosen view live in the query string
 * (`flowListUrlState`), so a filtered view can be linked. Grouping is by a
 * tag key, or by something derived from the list response - git location,
 * name prefix, draft/commit state (`flowListView`).
 *
 * Two renderings of that one filtered, grouped list: the table (default,
 * dense, sortable) and the library (cards with descriptions, tags, live
 * signals and a Run button). Both read the same state; only the deleted tab
 * is table-only, since restoring and purging is not browsing.
 */
import { usePermissions } from '@/auth';
import { useState, useEffect, useCallback, useMemo } from 'react';
import { useNavigate, Link, useSearchParams } from 'react-router-dom';
import { Search, X } from 'lucide-react';
import {
  deleteFlow,
  duplicateFlow,
  getFlowDeleteConflictDetail,
  restoreDeletedFlow,
  permanentDeleteFlow,
} from '../api/client';
import { useActiveFlows, useDeletedFlows, useInvalidateQueries } from '@/lib/queries';
import type { Flow, FlowDeleteConflictDetail } from '../api/contract';
import { DataTable, Column, type TableGrouping } from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { PageHeader } from '../layout/PageHeader';
import { formatDateTime } from '../lib/formatters';
import { MutedCell, CrudActions, SharedBadge } from '../lib/table-cells';
import { useSharedOrgSwitch } from '../lib/useSharedOrgSwitch';
import { PermissionButton } from '@/components/PermissionButton';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { TableTabs } from '../components/TableTabsContainer';
import { ToggleButtonGroup } from '../components/ToggleButtonGroup';
import { DeletedTabActions } from '../components/DeletedTabActions';
import { GitSyncBadge } from '@/components/git/GitSyncBadge';
import { TagList } from '@/components/TagBadge';
import { FlowLibrary } from '@/components/flows/FlowLibrary';
import FlowDeleteBlockedAlert from '@/components/flows/FlowDeleteBlockedAlert';
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  FLOW_GROUP_MODES,
  TAG_GROUP_PREFIX,
  FLOW_SORT_MODES,
  flowGroup,
  flowMatchesSearch,
  flowSearchTerms,
  flowTagKeys,
  flowTagText,
  groupModeTagKey,
  flowVersionLabel as versionLabel,
  type FlowGroupMode,
  type FlowSortMode,
} from '@/lib/flowListView';
import {
  parseFlowsUrlState,
  writeFlowsUrlState,
  type FlowsTab,
  type FlowsUrlState,
  type FlowsView,
} from '@/lib/flowListUrlState';
import { usePinnedFlows } from '@/lib/flowPins';

/** Shown when the tab holds flows but none of them match the search. */
function NoSearchMatches({ search, onClear }: { search: string; onClear: () => void }) {
  return (
    <EmptyState
      title="No flows match your search"
      description={`Nothing matches "${search}". Try fewer words, or search for a git repository or folder name.`}
      action={
        <Button variant="outline" onClick={onClear}>
          Show all flows
        </Button>
      }
    />
  );
}

export default function Flows() {
  const { can: canRoute, isLoading: routesLoading } = usePermissions();
  const canEditFlow = !routesLoading && canRoute('PUT', '/flows/{flow_id}');
  const canDuplicateFlow = !routesLoading && canRoute('POST', '/flows/{flow_id}/duplicate');
  const canDeleteFlow = !routesLoading && canRoute('DELETE', '/flows/{flow_id}');
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();
  const [deletingFlow, setDeletingFlow] = useState<string | null>(null);
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);
  const [duplicatingFlow, setDuplicatingFlow] = useState<string | null>(null);
  const [restoringFlow, setRestoringFlow] = useState<string | null>(null);
  const [error, setError] = useState<string | FlowDeleteConflictDetail | null>(null);

  // The query string is the single source of truth for search, grouping and
  // the tab, so a searched or grouped list can be linked and bookmarked.
  const [searchParams, setSearchParams] = useSearchParams();
  const { tab: activeTab, search, group, view, sort } = parseFlowsUrlState(searchParams);

  const updateView = useCallback(
    (patch: Partial<FlowsUrlState>) => {
      setSearchParams(
        (current) => writeFlowsUrlState(current, { ...parseFlowsUrlState(current), ...patch }),
        // Search fires per keystroke; without replace every character would
        // become its own history entry.
        { replace: true },
      );
    },
    [setSearchParams],
  );

  // React Query hooks - automatic caching, deduplication, and smart polling
  const {
    data: activeFlows = [],
    isLoading: activeLoading,
    error: activeQueryError,
  } = useActiveFlows();
  const {
    data: deletedFlows = [],
    isLoading: deletedLoading,
    error: deletedQueryError,
  } = useDeletedFlows();
  const { invalidateFlows } = useInvalidateQueries();

  const pins = usePinnedFlows(activeFlows, invalidateFlows);

  const searchTerms = useMemo(() => flowSearchTerms(search), [search]);
  const matchingActiveFlows = useMemo(
    () => activeFlows.filter((flow) => flowMatchesSearch(flow, searchTerms)),
    [activeFlows, searchTerms],
  );
  const matchingDeletedFlows = useMemo(
    () => deletedFlows.filter((flow) => flowMatchesSearch(flow, searchTerms)),
    [deletedFlows, searchTerms],
  );

  // Only the keys actually in use are offered: a "Group by team" option is
  // noise on an install where nothing carries a team tag.
  const tagKeys = useMemo(() => {
    const keys = flowTagKeys(activeTab === 'active' ? activeFlows : deletedFlows);
    // ...except the key currently grouped by, which stays on the list even
    // when this tab has nothing tagged with it. Dropping it would leave the
    // selector showing a value it has no option for, which renders blank
    // while the list is still grouped by it.
    const selected = groupModeTagKey(group);
    if (selected !== null && !keys.includes(selected)) {
      return [...keys, selected].sort((a, b) => a.localeCompare(b));
    }
    return keys;
  }, [activeFlows, activeTab, deletedFlows, group]);

  const grouping = useMemo<TableGrouping<Flow> | undefined>(
    () => (group === 'none' ? undefined : { groupOf: (flow: Flow) => flowGroup(flow, group) }),
    [group],
  );

  const loading = activeLoading || deletedLoading;
  const queryError = activeQueryError || deletedQueryError;

  // Set error from query
  useEffect(() => {
    if (queryError) {
      setError(queryError instanceof Error ? queryError.message : 'Failed to load data');
    }
  }, [queryError]);

  const handleDuplicateFlow = async (flowId: string) => {
    setDuplicatingFlow(flowId);
    setError(null);

    try {
      const duplicated = await duplicateFlow(flowId);
      invalidateFlows();
      navigate(`/flows/${duplicated.id}/edit`);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to duplicate flow');
    } finally {
      setDuplicatingFlow(null);
    }
  };

  const handleRestoreFlow = async (flowId: string) => {
    setRestoringFlow(flowId);
    setError(null);

    try {
      await restoreDeletedFlow(flowId);
      invalidateFlows();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to restore flow');
    } finally {
      setRestoringFlow(null);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading flows...
      </div>
    );
  }

  // Define table columns for active flows list
  const activeColumns: Column<Flow>[] = [
    {
      header: 'Name',
      accessor: (flow) => (
        <div className="flex items-center gap-2">
          <Link
            to={`/flows/${flow.id}`}
            className="font-medium text-foreground hover:text-primary hover:underline"
          >
            {flow.name}
          </Link>
          <span className="text-muted-foreground">
            ({versionLabel(flow)}
            {flow.has_draft_changes && (
              <span className="font-medium text-warning"> + uncommitted</span>
            )}
            )
          </span>
          {flow.shared && <SharedBadge onClick={switchToSharedOrg} />}
          <GitSyncBadge git={flow.git} />
        </div>
      ),
      sortValue: (flow) => flow.name,
      filterValue: (flow) =>
        `${flow.name} ${versionLabel(flow)} ${flow.has_draft_changes ? 'uncommitted' : ''}`.trim(),
    },
    {
      header: 'Description',
      accessor: (flow) => flow.description || <MutedCell>No description</MutedCell>,
      sortValue: (flow) => flow.description || '',
      filterValue: (flow) => flow.description || '',
    },
    {
      header: 'Tags',
      accessor: (flow) => <TagList tags={flow.tags ?? {}} maxVisible={2} emptyText="—" />,
      sortValue: (flow) => flowTagText(flow),
      filterValue: (flow) => flowTagText(flow),
      className: 'w-[200px]',
    },
    {
      header: 'Created',
      accessor: (flow) => formatDateTime(flow.created_at),
      sortValue: (flow) => flow.created_at,
      filterValue: (flow) => formatDateTime(flow.created_at),
      className: 'w-[190px]',
    },
    {
      header: 'Updated',
      accessor: (flow) =>
        flow.updated_at ? formatDateTime(flow.updated_at) : <MutedCell>Never</MutedCell>,
      sortValue: (flow) => flow.updated_at ?? '',
      filterValue: (flow) => (flow.updated_at ? formatDateTime(flow.updated_at) : 'never'),
      className: 'w-[190px]',
    },
    {
      header: 'Actions',
      accessor: (flow) =>
        flow.shared ? (
          // Shared-org flows are read-only here: no edit/delete, but
          // duplicating into this org is how you fork a shared template.
          <CrudActions
            onDuplicate={canDuplicateFlow ? () => handleDuplicateFlow(flow.id) : undefined}
            duplicating={duplicatingFlow === flow.id}
          />
        ) : (
          <CrudActions
            onEdit={canEditFlow ? () => navigate(`/flows/${flow.id}/edit`) : undefined}
            onDuplicate={canDuplicateFlow ? () => handleDuplicateFlow(flow.id) : undefined}
            onDelete={canDeleteFlow ? () => setDeleteConfirmId(flow.id) : undefined}
            duplicating={duplicatingFlow === flow.id}
            deleting={deletingFlow === flow.id}
          />
        ),
      className: 'w-[50px]',
      sortable: false,
      filterable: false,
    },
  ];

  // Define table columns for deleted flows
  const deletedColumns: Column<Flow>[] = [
    {
      header: 'Name',
      accessor: (flow) => (
        <div className="flex items-center gap-2">
          <Link
            to={`/flows/${flow.id}`}
            className="font-medium text-muted-foreground line-through hover:underline"
          >
            {flow.name}
          </Link>
          <span className="text-muted-foreground">({versionLabel(flow)})</span>
          <span className="text-xs px-1.5 py-0.5 bg-destructive/10 text-destructive rounded">
            Deleted
          </span>
        </div>
      ),
      sortValue: (flow) => flow.name,
      filterValue: (flow) => `${flow.name} ${versionLabel(flow)}`,
    },
    {
      header: 'Description',
      accessor: (flow) => <span className="text-muted-foreground">{flow.description || '-'}</span>,
      sortValue: (flow) => flow.description || '',
      filterValue: (flow) => flow.description || '',
    },
    {
      header: 'Created',
      accessor: (flow) => (
        <span className="text-muted-foreground">{formatDateTime(flow.created_at)}</span>
      ),
      sortValue: (flow) => flow.created_at,
      filterValue: (flow) => formatDateTime(flow.created_at),
      className: 'w-[190px]',
    },
    {
      header: 'Deleted',
      accessor: (flow) => (
        <span className="text-muted-foreground">
          {flow.deleted_at ? formatDateTime(flow.deleted_at) : '-'}
        </span>
      ),
      sortValue: (flow) => flow.deleted_at ?? '',
      filterValue: (flow) => (flow.deleted_at ? formatDateTime(flow.deleted_at) : ''),
      className: 'w-[190px]',
    },
    {
      header: 'Actions',
      accessor: (flow) => (
        <DeletedTabActions
          onRestore={() => handleRestoreFlow(flow.id)}
          onDelete={() => setDeleteConfirmId(`${flow.id}:force`)}
          isRestoring={restoringFlow === flow.id}
          isDeleting={deletingFlow === flow.id}
          restoreTooltip="Restore flow"
          deleteTooltip="Permanently delete"
        />
      ),
      className: 'w-[100px]',
      sortable: false,
      filterable: false,
    },
  ];

  // Parse delete confirmation ID (may include :force suffix)
  const parseDeleteId = (id: string | null) => {
    if (!id) return { flowId: null, force: false };
    if (id.endsWith(':force')) {
      return { flowId: id.slice(0, -6), force: true };
    }
    return { flowId: id, force: false };
  };

  const handleConfirmDelete = async () => {
    const { flowId, force } = parseDeleteId(deleteConfirmId);
    if (!flowId) return;

    setDeletingFlow(flowId);
    setError(null);

    try {
      if (force) {
        // Permanent delete for already soft-deleted flows
        await permanentDeleteFlow(flowId);
      } else {
        // Soft delete
        await deleteFlow(flowId);
      }
      invalidateFlows();
    } catch (err) {
      setError(
        getFlowDeleteConflictDetail(err) ??
          (err instanceof Error ? err.message : 'Failed to delete flow'),
      );
    } finally {
      setDeletingFlow(null);
      setDeleteConfirmId(null);
    }
  };

  const { force: isForceDelete } = parseDeleteId(deleteConfirmId);

  return (
    <div className="space-y-6">
      <PageHeader title="Flows">
        <div className="flex items-center gap-4">
          {/* Library is the default and the browsing view; table is the
              dense, bulk-friendly one. It sits immediately left of the tabs
              because the two together say what the list is showing. Deleted
              flows are restore or purge work, not browsing, so that tab stays
              a table and the toggle is not offered there. */}
          <div className="flex items-center gap-2">
            <ToggleButtonGroup<FlowsView>
              label="List view"
              hidden={activeTab !== 'active'}
              options={[
                { value: 'library', label: 'Library' },
                { value: 'table', label: 'Table' },
              ]}
              value={view}
              onValueChange={(candidate) => updateView({ view: candidate })}
            />
            <TableTabs
              tabs={[
                { label: 'Active', value: 'active', count: activeFlows.length },
                { label: 'Deleted', value: 'deleted', count: deletedFlows.length },
              ]}
              activeTab={activeTab}
              onTabChange={(v) => updateView({ tab: v as FlowsTab })}
            />
          </div>
          <PermissionButton
            requires={{ method: 'POST', path: '/flows' }}
            onClick={() => navigate('/flows/new')}
          >
            + New Flow
          </PermissionButton>
        </div>
      </PageHeader>

      {error &&
        (typeof error === 'string' ? (
          <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
            {error}
          </div>
        ) : (
          <FlowDeleteBlockedAlert conflict={error} />
        ))}

      {/* Flows List */}
      <Card>
        <CardContent className="pt-6">
          {/* Nothing to search or group through until the tab has rows - but
              a search still in the URL keeps the toolbar up whatever the tab
              holds, or the box that filtered the list away would be the one
              thing not on screen to clear it with. */}
          {((activeTab === 'active' ? activeFlows : deletedFlows).length > 0 || search !== '') && (
            <div className="mb-4 flex flex-wrap items-center gap-3">
              <div className="relative w-full sm:w-72">
                <Search
                  aria-hidden="true"
                  className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground"
                />
                <Input
                  type="search"
                  aria-label="Search flows"
                  placeholder="Search flows..."
                  value={search}
                  onChange={(event) => updateView({ search: event.target.value })}
                  className="h-9 pl-8 pr-8"
                />
                {search !== '' && (
                  <button
                    type="button"
                    aria-label="Clear search"
                    onClick={() => updateView({ search: '' })}
                    className="absolute right-2 top-1/2 -translate-y-1/2 rounded-sm p-0.5 text-muted-foreground opacity-70 hover:opacity-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>
              <div className="flex items-center gap-2">
                <span className="text-sm text-muted-foreground">Group by</span>
                <Select
                  value={group}
                  onValueChange={(value) => updateView({ group: value as FlowGroupMode })}
                >
                  <SelectTrigger className="h-9 w-[170px]" aria-label="Group flows by">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {FLOW_GROUP_MODES.map((mode) => (
                      <SelectItem key={mode.value} value={mode.value}>
                        {mode.label}
                      </SelectItem>
                    ))}
                    {tagKeys.map((key) => (
                      <SelectItem key={key} value={`${TAG_GROUP_PREFIX}${key}`}>
                        Tag: {key}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              {/* Cards have no column headers to click, so the library
                  carries its own order control. The table sorts by its
                  columns, so it is not offered there. */}
              <div className="flex items-center gap-2" hidden={view !== 'library'}>
                <span className="text-sm text-muted-foreground">Sort by</span>
                <Select
                  value={sort}
                  onValueChange={(value) => updateView({ sort: value as FlowSortMode })}
                >
                  <SelectTrigger className="h-9 w-[170px]" aria-label="Sort flows by">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {FLOW_SORT_MODES.map((mode) => (
                      <SelectItem key={mode.value} value={mode.value}>
                        {mode.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </div>
          )}

          {activeTab === 'active' && (
            <>
              {activeFlows.length === 0 ? (
                <EmptyState
                  title="No flows yet"
                  description="Create your first flow to get started with automation."
                  action={
                    <PermissionButton
                      requires={{ method: 'POST', path: '/flows' }}
                      onClick={() => navigate('/flows/new')}
                    >
                      + New Flow
                    </PermissionButton>
                  }
                />
              ) : matchingActiveFlows.length === 0 ? (
                <NoSearchMatches search={search} onClear={() => updateView({ search: '' })} />
              ) : view === 'library' ? (
                <FlowLibrary
                  sort={sort}
                  flows={matchingActiveFlows}
                  group={group}
                  pins={pins}
                  onDuplicate={canDuplicateFlow ? handleDuplicateFlow : undefined}
                  onEdit={canEditFlow ? (flowId) => navigate(`/flows/${flowId}/edit`) : undefined}
                  onDelete={canDeleteFlow ? setDeleteConfirmId : undefined}
                  duplicatingFlowId={duplicatingFlow}
                  deletingFlowId={deletingFlow}
                  onSharedBadgeClick={switchToSharedOrg}
                />
              ) : (
                <DataTable
                  columns={activeColumns}
                  data={matchingActiveFlows}
                  keyAccessor="id"
                  grouping={grouping}
                />
              )}
            </>
          )}
          {activeTab === 'deleted' && (
            <>
              {deletedFlows.length === 0 ? (
                <EmptyState
                  title="No deleted flows"
                  description="Deleted flows will appear here."
                />
              ) : matchingDeletedFlows.length === 0 ? (
                <NoSearchMatches search={search} onClear={() => updateView({ search: '' })} />
              ) : (
                <DataTable
                  columns={deletedColumns}
                  data={matchingDeletedFlows}
                  keyAccessor="id"
                  grouping={grouping}
                />
              )}
            </>
          )}
        </CardContent>
      </Card>

      {/* Delete Confirmation Dialog */}
      <ConfirmDialog
        open={deleteConfirmId !== null}
        onOpenChange={(open) => !open && setDeleteConfirmId(null)}
        title={isForceDelete ? 'Permanently Delete Flow' : 'Delete Flow'}
        description={
          isForceDelete
            ? 'This will permanently delete the flow and all its version history. This cannot be undone, and deletion will be blocked if schedules or webhook endpoints still reference the flow.'
            : 'Are you sure you want to delete this flow? Flows with committed versions will be soft-deleted and can be restored later, unless schedules or webhook endpoints still reference the flow.'
        }
        confirmLabel={isForceDelete ? 'Permanently Delete' : 'Delete'}
        onConfirm={handleConfirmDelete}
        loading={deletingFlow !== null}
        variant="destructive"
      />
    </div>
  );
}
