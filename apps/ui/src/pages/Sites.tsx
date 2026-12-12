// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Sites - the site hierarchy, with the deleted view.
 *
 * Sites nest, so this renders a tree rather than a list, and a site's identity
 * is its path through that tree. Provider-owned sites are read-only here.
 */

import { usePermissions } from '@/auth';
import { useState, useEffect, useCallback, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  ChevronDown,
  ChevronRight,
  Plus,
  RotateCcw,
  Trash2,
} from 'lucide-react';
import {
  getSiteTree,
  deleteSite,
  listSites,
  restoreSite,
  permanentDeleteSite,
  bulkDeleteSites,
  bulkRestoreSites,
  bulkPermanentDeleteSites,
} from '../api/client';
import type { BulkResourceActionResponse, Site, SiteTreeNode } from '../api/contract';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { BulkActionToolbar } from '../components/BulkActionToolbar';
import { EmptyState } from '../components/EmptyState';
import { TagList } from '../components/TagBadge';
import { PageHeader } from '../layout/PageHeader';
import { CrudActions, SharedBadge } from '../lib/table-cells';
import { useSharedOrgSwitch } from '../lib/useSharedOrgSwitch';
import { Button } from '@/components/ui/button';
import { PermissionButton } from '@/components/PermissionButton';
import { Input } from '@/components/ui/input';
import { Card, CardContent } from '@/components/ui/card';
import { TableTabs } from '../components/TableTabsContainer';
import { DataTable, Column } from '../components/DataTable';
import { DeletedTabActions } from '../components/DeletedTabActions';
import { isExternalSource } from '../lib/inventory-source';
import { siteDisplayTags, siteNodeType, siteNodeTypeLabel } from '../lib/siteNodes';
import { useProviderNames } from '../lib/useProviderNames';
import { Badge } from '@/components/ui/badge';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

// Flatten tree nodes into a list with depth info for table rendering
interface FlattenedSite extends SiteTreeNode {
  depth: number;
  hasChildren: boolean;
  /** 'region', 'site_group', ... for a provider aggregation node; null for a place. */
  nodeType: string | null;
  /** Devices in this node and every site beneath it. */
  descendantDeviceCount: number;
}

function subtreeDeviceCount(node: SiteTreeNode): number {
  return (
    (node.device_count ?? 0) +
    (node.children ?? []).reduce((sum, child) => sum + subtreeDeviceCount(child), 0)
  );
}

type SiteSortKey = 'name' | 'description' | 'location' | 'devices';
type SiteSort = { key: SiteSortKey; dir: 'asc' | 'desc' };

/** The count the Devices column shows: an aggregation node shows its whole subtree. */
function shownDeviceCount(node: SiteTreeNode): number {
  return siteNodeType(node) ? subtreeDeviceCount(node) : (node.device_count ?? 0);
}

function siteSortValue(node: SiteTreeNode, key: SiteSortKey): string | number {
  if (key === 'devices') return shownDeviceCount(node);
  return (node[key] ?? '').toLowerCase();
}

/**
 * Siblings in the requested order. The tree is kept: a site stays under its parent and
 * only the sites sharing a parent are reordered, so sorting never splits a subtree.
 * Ties fall back to the name, so the order is stable whatever the column.
 */
function sortSiblings(nodes: SiteTreeNode[], sort: SiteSort): SiteTreeNode[] {
  const direction = sort.dir === 'asc' ? 1 : -1;
  return [...nodes].sort((a, b) => {
    const left = siteSortValue(a, sort.key);
    const right = siteSortValue(b, sort.key);
    const order =
      typeof left === 'number' && typeof right === 'number'
        ? left - right
        : String(left).localeCompare(String(right));
    return order !== 0 ? order * direction : a.name.localeCompare(b.name);
  });
}

function flattenTree(
  nodes: SiteTreeNode[],
  expandedIds: Set<string>,
  sort: SiteSort,
  depth = 0,
): FlattenedSite[] {
  const result: FlattenedSite[] = [];
  for (const node of sortSiblings(nodes, sort)) {
    const hasChildren = (node.children?.length ?? 0) > 0;
    result.push({
      ...node,
      depth,
      hasChildren,
      nodeType: siteNodeType(node),
      descendantDeviceCount: subtreeDeviceCount(node),
    });
    if (hasChildren && expandedIds.has(node.id)) {
      result.push(...flattenTree(node.children!, expandedIds, sort, depth + 1));
    }
  }
  return result;
}

// Collect all node IDs for expand all functionality
function collectAllIds(nodes: SiteTreeNode[]): string[] {
  const ids: string[] = [];
  for (const node of nodes) {
    ids.push(node.id);
    if (node.children?.length) {
      ids.push(...collectAllIds(node.children));
    }
  }
  return ids;
}

export default function Sites() {
  const { can: canRoute, isLoading: routesLoading } = usePermissions();
  const canEditSite = !routesLoading && canRoute('PATCH', '/sites/{site_id}');
  const canCreateSite = !routesLoading && canRoute('POST', '/sites');
  const canDeleteSite = !routesLoading && canRoute('DELETE', '/sites/{site_id}');
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();
  const [siteTree, setSiteTree] = useState<SiteTreeNode[]>([]);
  const [allSites, setAllSites] = useState<Site[]>([]);
  const [deletedSites, setDeletedSites] = useState<Site[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<'active' | 'deleted'>('active');
  const [sourceFilter, setSourceFilter] = useState<string>('all');
  const providerName = useProviderNames();

  // Expand/collapse state - start with all expanded
  const [expandedIds, setExpandedIds] = useState<Set<string>>(new Set());

  // Operation state
  const [deleting, setDeleting] = useState<string | null>(null);
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);
  const [permanentDeleteConfirmId, setPermanentDeleteConfirmId] = useState<string | null>(null);
  const [restoring, setRestoring] = useState<string | null>(null);
  const [bulkAction, setBulkAction] = useState<'delete' | 'restore' | 'permanent' | null>(null);
  const [bulkProcessing, setBulkProcessing] = useState(false);
  const [selectedActiveSiteIds, setSelectedActiveSiteIds] = useState<Set<string>>(new Set());
  const [selectedDeletedSiteIds, setSelectedDeletedSiteIds] = useState<Set<string>>(new Set());

  // Flatten tree for table rendering
  const [siteSort, setSiteSort] = useState<SiteSort>({ key: 'name', dir: 'asc' });
  const flattenedSites = useMemo(
    () => flattenTree(siteTree, expandedIds, siteSort),
    [siteTree, expandedIds, siteSort],
  );
  const toggleSiteSort = (key: SiteSortKey) =>
    setSiteSort((current) =>
      current.key === key
        ? { key, dir: current.dir === 'asc' ? 'desc' : 'asc' }
        : { key, dir: 'asc' },
    );
  const ariaSort = (key: SiteSortKey) =>
    siteSort.key === key ? (siteSort.dir === 'asc' ? 'ascending' : 'descending') : undefined;
  const sortHeader = (key: SiteSortKey, label: string) => (
    <button
      type="button"
      onClick={() => toggleSiteSort(key)}
      aria-label={`Sort by ${label}`}
      className="inline-flex items-center gap-1 text-sm font-medium hover:text-foreground"
    >
      {label}
      <span className="text-muted-foreground">
        {siteSort.key === key ? (
          siteSort.dir === 'asc' ? (
            <ArrowUp className="h-3 w-3" />
          ) : (
            <ArrowDown className="h-3 w-3" />
          )
        ) : (
          <ArrowUpDown className="h-3 w-3" />
        )}
      </span>
    </button>
  );
  const sourceOptions = useMemo(
    () => Array.from(new Set(['local', ...allSites.map((site) => site.provider_id || 'local')])),
    [allSites],
  );
  const [activeFilters, setActiveFilters] = useState({
    name: '',
    description: '',
    location: '',
    devices: '',
    tags: '',
  });

  const filteredActiveSites = useMemo(() => {
    const filters = Object.entries(activeFilters).filter(([, value]) => value.trim() !== '');
    return flattenedSites.filter((site) => {
      const source = site.provider_id || 'local';
      if (sourceFilter !== 'all' && source !== sourceFilter) return false;

      return filters.every(([key, value]) => {
        const lower = value.toLowerCase();
        if (key === 'name') return site.name.toLowerCase().includes(lower);
        if (key === 'description') return (site.description || '').toLowerCase().includes(lower);
        if (key === 'location') return (site.location || '').toLowerCase().includes(lower);
        if (key === 'devices') return String(site.device_count).includes(lower);
        if (key === 'tags') {
          const tagValues = Object.entries(site.tags || {})
            .map(([k, v]) => `${k}=${v}`)
            .join(' ')
            .toLowerCase();
          return tagValues.includes(lower);
        }
        return true;
      });
    });
  }, [activeFilters, flattenedSites, sourceFilter]);

  const toggleExpand = (id: string) => {
    setExpandedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  };

  const loadData = useCallback(async () => {
    try {
      const [tree, sites, deleted] = await Promise.all([
        getSiteTree(),
        listSites(undefined, true, false),
        listSites(undefined, true, true),
      ]);
      setSiteTree(tree);
      setAllSites(sites);
      setDeletedSites(deleted.filter((site) => site.deleted_at != null));
      // Expand all by default on first load
      if (expandedIds.size === 0) {
        setExpandedIds(new Set(collectAllIds(tree)));
      }
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load sites');
    } finally {
      setLoading(false);
    }
  }, [expandedIds.size]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  useEffect(() => {
    const visibleSelectableIds = new Set(
      filteredActiveSites
        .filter((site) => !isExternalSource(site) && !site.shared)
        .map((site) => site.id),
    );
    setSelectedActiveSiteIds((previous) => {
      const next = new Set([...previous].filter((id) => visibleSelectableIds.has(id)));
      return next.size === previous.size ? previous : next;
    });
  }, [filteredActiveSites]);

  useEffect(() => {
    const deletedIds = new Set(deletedSites.map((site) => site.id));
    setSelectedDeletedSiteIds((previous) => {
      const next = new Set([...previous].filter((id) => deletedIds.has(id)));
      return next.size === previous.size ? previous : next;
    });
  }, [deletedSites]);

  const handleDelete = async (id: string) => {
    setDeleting(id);
    setError(null);

    try {
      await deleteSite(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete site');
    } finally {
      setDeleting(null);
      setDeleteConfirmId(null);
    }
  };

  const handleRestore = async (id: string) => {
    setRestoring(id);
    setError(null);

    try {
      await restoreSite(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to restore site');
    } finally {
      setRestoring(null);
    }
  };

  const handlePermanentDelete = async (id: string) => {
    setDeleting(id);
    setError(null);

    try {
      await permanentDeleteSite(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to permanently delete site');
    } finally {
      setDeleting(null);
      setPermanentDeleteConfirmId(null);
    }
  };

  const formatBulkResultError = (
    response: BulkResourceActionResponse,
    resourceLabel: string,
  ): string | null => {
    if (response.failed === 0) return null;
    const failures = response.results.filter((result) => result.status === 'error');
    const failureDetails = failures
      .slice(0, 5)
      .map((result) => `${result.name || result.id}: ${result.detail || 'Unknown error'}`)
      .join('; ');
    const remaining = failures.length > 5 ? `; and ${failures.length - 5} more` : '';
    return `${response.succeeded} succeeded, ${response.failed} failed while processing selected ${resourceLabel}s. ${failureDetails}${remaining}`;
  };

  const handleBulkSiteAction = async (action: 'delete' | 'restore' | 'permanent') => {
    const selectedIds =
      action === 'delete' ? Array.from(selectedActiveSiteIds) : Array.from(selectedDeletedSiteIds);
    if (selectedIds.length === 0) return;

    setBulkProcessing(true);
    setError(null);

    try {
      const response =
        action === 'delete'
          ? await bulkDeleteSites(selectedIds)
          : action === 'restore'
            ? await bulkRestoreSites(selectedIds)
            : await bulkPermanentDeleteSites(selectedIds);
      const failedIds = new Set(
        response.results.filter((result) => result.status === 'error').map((result) => result.id),
      );

      await loadData();

      if (action === 'delete') {
        setSelectedActiveSiteIds(new Set(selectedIds.filter((id) => failedIds.has(id))));
      } else {
        setSelectedDeletedSiteIds(new Set(selectedIds.filter((id) => failedIds.has(id))));
      }

      const summary = formatBulkResultError(response, 'site');
      if (summary) setError(summary);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to process selected sites');
    } finally {
      setBulkProcessing(false);
      setBulkAction(null);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading sites...
      </div>
    );
  }

  const siteToDelete = allSites.find((s) => s.id === deleteConfirmId);
  const selectableActiveSiteIds = filteredActiveSites
    .filter((site) => !isExternalSource(site) && !site.shared)
    .map((site) => site.id);
  const selectedVisibleActiveSiteCount = selectableActiveSiteIds.filter((id) =>
    selectedActiveSiteIds.has(id),
  ).length;
  const allVisibleActiveSitesSelected =
    selectableActiveSiteIds.length > 0 &&
    selectedVisibleActiveSiteCount === selectableActiveSiteIds.length;
  const someVisibleActiveSitesSelected =
    selectedVisibleActiveSiteCount > 0 && !allVisibleActiveSitesSelected;
  const setActiveSiteSelected = (siteId: string, selected: boolean) => {
    setSelectedActiveSiteIds((previous) => {
      const next = new Set(previous);
      if (selected) {
        next.add(siteId);
      } else {
        next.delete(siteId);
      }
      return next;
    });
  };
  const setAllVisibleActiveSitesSelected = (selected: boolean) => {
    setSelectedActiveSiteIds((previous) => {
      const next = new Set(previous);
      for (const siteId of selectableActiveSiteIds) {
        if (selected) {
          next.add(siteId);
        } else {
          next.delete(siteId);
        }
      }
      return next;
    });
  };
  const selectedActiveSites = filteredActiveSites.filter((site) =>
    selectedActiveSiteIds.has(site.id),
  );
  const selectedDeletedSites = deletedSites.filter((site) => selectedDeletedSiteIds.has(site.id));
  const bulkSelectedSites = bulkAction === 'delete' ? selectedActiveSites : selectedDeletedSites;
  const bulkSiteSample = bulkSelectedSites
    .slice(0, 3)
    .map((site) => `"${site.name}"`)
    .join(', ');
  const bulkSiteRemainder =
    bulkSelectedSites.length > 3 ? `, and ${bulkSelectedSites.length - 3} more` : '';
  const bulkConfirmTitle =
    bulkAction === 'restore'
      ? 'Restore Selected Sites'
      : bulkAction === 'permanent'
        ? 'Permanently Delete Selected Sites'
        : 'Delete Selected Sites';
  const bulkConfirmDescription =
    bulkAction === 'restore'
      ? `Restore ${bulkSelectedSites.length} selected site${bulkSelectedSites.length === 1 ? '' : 's'}${bulkSiteSample ? ` (${bulkSiteSample}${bulkSiteRemainder})` : ''}? Parent sites are restored before child sites when both are selected.`
      : bulkAction === 'permanent'
        ? `Permanently delete ${bulkSelectedSites.length} selected site${bulkSelectedSites.length === 1 ? '' : 's'}${bulkSiteSample ? ` (${bulkSiteSample}${bulkSiteRemainder})` : ''}? This action cannot be undone.`
        : `Delete ${bulkSelectedSites.length} selected site${bulkSelectedSites.length === 1 ? '' : 's'}${bulkSiteSample ? ` (${bulkSiteSample}${bulkSiteRemainder})` : ''}? They will be moved to the Deleted tab and can be restored later.`;
  const bulkConfirmLabel =
    bulkAction === 'restore'
      ? 'Restore Selected'
      : bulkAction === 'permanent'
        ? 'Permanently Delete Selected'
        : 'Delete Selected';
  const deletedColumns: Column<Site>[] = [
    {
      header: 'Name',
      accessor: (site) => (
        <div className="flex items-center gap-2">
          <span className="text-muted-foreground line-through">{site.name}</span>
          <span className="text-xs px-1.5 py-0.5 bg-destructive/10 text-destructive rounded">
            Deleted
          </span>
        </div>
      ),
      sortValue: (site) => site.name,
      filterValue: (site) => site.name,
    },
    {
      header: 'Description',
      accessor: (site) => (
        <span className="text-muted-foreground max-w-50 truncate">{site.description || '-'}</span>
      ),
      sortValue: (site) => site.description || '',
      filterValue: (site) => site.description || '',
    },
    {
      header: 'Location',
      accessor: (site) => (
        <span className="text-muted-foreground max-w-37.5 truncate">{site.location || '-'}</span>
      ),
      sortValue: (site) => site.location || '',
      filterValue: (site) => site.location || '',
    },
    {
      header: 'Deleted At',
      accessor: (site) => (
        <span className="text-muted-foreground">
          {site.deleted_at ? new Date(site.deleted_at).toLocaleString() : '-'}
        </span>
      ),
      sortValue: (site) => site.deleted_at || '',
      filterValue: (site) => (site.deleted_at ? new Date(site.deleted_at).toLocaleString() : ''),
    },
    {
      header: 'Actions',
      accessor: (site) => (
        <DeletedTabActions
          onRestore={() => handleRestore(site.id)}
          onDelete={() => setPermanentDeleteConfirmId(site.id)}
          isRestoring={restoring === site.id}
          isDeleting={deleting === site.id}
          restoreTooltip="Restore site"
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
      <PageHeader title="Sites">
        <div className="flex items-center gap-4">
          {(flattenedSites.length > 0 || deletedSites.length > 0) && (
            <TableTabs
              tabs={[
                { label: 'Active', value: 'active', count: flattenedSites.length },
                { label: 'Deleted', value: 'deleted', count: deletedSites.length },
              ]}
              activeTab={activeTab}
              onTabChange={(v) => setActiveTab(v as 'active' | 'deleted')}
            />
          )}
          <PermissionButton
            requires={{ method: 'POST', path: '/sites' }}
            onClick={() => navigate('/sites/new')}
          >
            + Add Site
          </PermissionButton>
        </div>
      </PageHeader>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      {/* Sites Table */}
      {flattenedSites.length === 0 && deletedSites.length === 0 ? (
        <EmptyState
          title="No sites yet"
          description="Click the 'Add Site' button above to get started."
        />
      ) : (
        <Card>
          <CardContent className="pt-6">
            {activeTab === 'active' && (
              <>
                <div className="mb-4 flex flex-wrap items-center gap-2">
                  <Button
                    variant={sourceFilter === 'all' ? 'default' : 'outline'}
                    size="sm"
                    onClick={() => setSourceFilter('all')}
                  >
                    All Sources
                  </Button>
                  {sourceOptions.map((source) => (
                    <Button
                      key={source}
                      variant={sourceFilter === source ? 'default' : 'outline'}
                      size="sm"
                      onClick={() => setSourceFilter(source)}
                      title={source}
                    >
                      {providerName(source)}
                    </Button>
                  ))}
                </div>

                {filteredActiveSites.length === 0 ? (
                  <EmptyState
                    title="No active sites"
                    description="Try another source filter, adjust your table filters, or check the Deleted tab to restore sites."
                  />
                ) : (
                  <>
                    <BulkActionToolbar
                      selectedCount={selectedActiveSiteIds.size}
                      itemLabel="site"
                      onClearSelection={() => setSelectedActiveSiteIds(new Set())}
                      actions={[
                        {
                          label: 'Delete selected',
                          icon: <Trash2 className="h-4 w-4" />,
                          variant: 'destructive',
                          disabled: bulkProcessing,
                          onClick: () => setBulkAction('delete'),
                        },
                      ]}
                    />
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead className="w-10">
                            <Checkbox
                              aria-label="Select all visible sites"
                              checked={
                                someVisibleActiveSitesSelected
                                  ? 'indeterminate'
                                  : allVisibleActiveSitesSelected
                              }
                              disabled={selectableActiveSiteIds.length === 0}
                              onCheckedChange={(checked) =>
                                setAllVisibleActiveSitesSelected(checked === true)
                              }
                            />
                          </TableHead>
                          <TableHead className="w-75" aria-sort={ariaSort('name')}>
                            {sortHeader('name', 'Name')}
                          </TableHead>
                          <TableHead aria-sort={ariaSort('description')}>
                            {sortHeader('description', 'Description')}
                          </TableHead>
                          <TableHead aria-sort={ariaSort('location')}>
                            {sortHeader('location', 'Location')}
                          </TableHead>
                          <TableHead className="text-center w-20" aria-sort={ariaSort('devices')}>
                            {sortHeader('devices', 'Devices')}
                          </TableHead>
                          <TableHead>Tags</TableHead>
                          <TableHead className="w-25">Actions</TableHead>
                        </TableRow>
                        <TableRow>
                          <TableHead>
                            <div className="h-8" />
                          </TableHead>
                          <TableHead>
                            <Input
                              value={activeFilters.name}
                              onChange={(e) =>
                                setActiveFilters((prev) => ({ ...prev, name: e.target.value }))
                              }
                              placeholder="Filter"
                              className="h-8 text-xs"
                            />
                          </TableHead>
                          <TableHead>
                            <Input
                              value={activeFilters.description}
                              onChange={(e) =>
                                setActiveFilters((prev) => ({
                                  ...prev,
                                  description: e.target.value,
                                }))
                              }
                              placeholder="Filter"
                              className="h-8 text-xs"
                            />
                          </TableHead>
                          <TableHead>
                            <Input
                              value={activeFilters.location}
                              onChange={(e) =>
                                setActiveFilters((prev) => ({ ...prev, location: e.target.value }))
                              }
                              placeholder="Filter"
                              className="h-8 text-xs"
                            />
                          </TableHead>
                          <TableHead className="text-center">
                            <Input
                              value={activeFilters.devices}
                              onChange={(e) =>
                                setActiveFilters((prev) => ({ ...prev, devices: e.target.value }))
                              }
                              placeholder="Filter"
                              className="h-8 text-xs"
                            />
                          </TableHead>
                          <TableHead>
                            <Input
                              value={activeFilters.tags}
                              onChange={(e) =>
                                setActiveFilters((prev) => ({ ...prev, tags: e.target.value }))
                              }
                              placeholder="Filter"
                              className="h-8 text-xs"
                            />
                          </TableHead>
                          <TableHead>
                            <div className="h-8" />
                          </TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {filteredActiveSites.map((site) => (
                          <TableRow
                            key={site.id}
                            className="cursor-pointer hover:bg-muted/50"
                            onClick={() => navigate(`/sites/${site.id}`)}
                          >
                            <TableCell onClick={(event) => event.stopPropagation()}>
                              <Checkbox
                                aria-label={`Select ${site.name}`}
                                checked={selectedActiveSiteIds.has(site.id)}
                                disabled={isExternalSource(site) || site.shared}
                                onCheckedChange={(checked) =>
                                  setActiveSiteSelected(site.id, checked === true)
                                }
                              />
                            </TableCell>
                            <TableCell>
                              <div
                                className="flex items-center gap-2"
                                style={{ paddingLeft: `${site.depth * 24}px` }}
                              >
                                {site.hasChildren ? (
                                  <button
                                    type="button"
                                    aria-label={
                                      expandedIds.has(site.id)
                                        ? `Collapse ${site.name}`
                                        : `Expand ${site.name}`
                                    }
                                    className="p-0.5 rounded hover:bg-muted text-muted-foreground hover:text-foreground"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      toggleExpand(site.id);
                                    }}
                                  >
                                    {expandedIds.has(site.id) ? (
                                      <ChevronDown className="h-4 w-4" />
                                    ) : (
                                      <ChevronRight className="h-4 w-4" />
                                    )}
                                  </button>
                                ) : (
                                  <span className="w-5" />
                                )}
                                <span className="font-medium">{site.name}</span>
                                {site.shared && <SharedBadge onClick={switchToSharedOrg} />}
                                {isExternalSource(site) && (
                                  <Badge
                                    variant="secondary"
                                    className="text-xs font-normal"
                                    title={site.provider_id}
                                  >
                                    {providerName(site.provider_id)}
                                  </Badge>
                                )}
                                {site.nodeType && (
                                  <Badge
                                    variant="outline"
                                    className="text-xs font-normal"
                                    title="Groups the sites beneath it; holds no devices of its own"
                                  >
                                    {siteNodeTypeLabel(site.nodeType)}
                                  </Badge>
                                )}
                                {site.sync_status === 'stale' && (
                                  <Badge
                                    variant="outline"
                                    className="text-xs font-normal"
                                    title={
                                      site.last_seen_at
                                        ? `Not seen since ${new Date(site.last_seen_at).toLocaleString()}`
                                        : 'Not seen in last provider sync'
                                    }
                                  >
                                    Stale
                                  </Badge>
                                )}
                              </div>
                            </TableCell>
                            <TableCell className="text-muted-foreground max-w-50 truncate">
                              {site.description || '-'}
                            </TableCell>
                            <TableCell className="text-muted-foreground max-w-37.5 truncate">
                              {site.location || '-'}
                            </TableCell>
                            <TableCell className="text-center">
                              {site.nodeType ? (
                                <span
                                  title={`${site.descendantDeviceCount} in the sites beneath this ${siteNodeTypeLabel(site.nodeType).toLowerCase()}`}
                                >
                                  {site.descendantDeviceCount}
                                </span>
                              ) : (
                                site.device_count
                              )}
                            </TableCell>
                            <TableCell>
                              <TagList tags={siteDisplayTags(site.tags)} maxVisible={2} />
                            </TableCell>
                            <TableCell>
                              <CrudActions
                                onEdit={
                                  isExternalSource(site) || site.shared || !canEditSite
                                    ? undefined
                                    : () => navigate(`/sites/${site.id}/edit`)
                                }
                                onDuplicate={
                                  site.nodeType || !canCreateSite
                                    ? undefined
                                    : () => navigate(`/sites/${site.id}/duplicate`)
                                }
                                onDelete={
                                  isExternalSource(site) || site.shared || !canDeleteSite
                                    ? undefined
                                    : () => setDeleteConfirmId(site.id)
                                }
                                deleting={deleting === site.id}
                                extraActions={
                                  isExternalSource(site) || site.shared
                                    ? []
                                    : [
                                        {
                                          label: 'Add Child',
                                          icon: <Plus className="h-4 w-4" />,
                                          onClick: () => navigate(`/sites/new?parent=${site.id}`),
                                        },
                                      ]
                                }
                              />
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </>
                )}
              </>
            )}

            {activeTab === 'deleted' && (
              <>
                {deletedSites.length === 0 ? (
                  <EmptyState
                    title="No deleted sites"
                    description="Deleted sites will appear here."
                  />
                ) : (
                  <>
                    <BulkActionToolbar
                      selectedCount={selectedDeletedSiteIds.size}
                      itemLabel="site"
                      onClearSelection={() => setSelectedDeletedSiteIds(new Set())}
                      actions={[
                        {
                          label: 'Restore selected',
                          icon: <RotateCcw className="h-4 w-4" />,
                          variant: 'outline',
                          disabled: bulkProcessing,
                          onClick: () => setBulkAction('restore'),
                        },
                        {
                          label: 'Permanently delete selected',
                          icon: <Trash2 className="h-4 w-4" />,
                          variant: 'destructive',
                          disabled: bulkProcessing,
                          onClick: () => setBulkAction('permanent'),
                        },
                      ]}
                    />
                    <DataTable
                      columns={deletedColumns}
                      data={deletedSites}
                      keyAccessor="id"
                      selectedRowIds={selectedDeletedSiteIds}
                      onSelectedRowIdsChange={setSelectedDeletedSiteIds}
                      getSelectionLabel={(site) => site.name}
                    />
                  </>
                )}
              </>
            )}
          </CardContent>
        </Card>
      )}

      {/* Delete Confirmation Dialog */}
      <ConfirmDialog
        open={!!deleteConfirmId}
        onOpenChange={(open) => !open && setDeleteConfirmId(null)}
        title="Delete Site"
        description={`Delete site "${siteToDelete?.name}"? It will be moved to the Deleted tab and can be restored later.`}
        confirmLabel="Delete"
        onConfirm={() => {
          if (deleteConfirmId) handleDelete(deleteConfirmId);
        }}
        loading={deleting === deleteConfirmId}
        variant="destructive"
      />

      {/* Permanent Delete Confirmation Dialog */}
      <ConfirmDialog
        open={!!permanentDeleteConfirmId}
        onOpenChange={(open) => !open && setPermanentDeleteConfirmId(null)}
        title="Permanently Delete Site"
        description={`Permanently delete "${deletedSites.find((s) => s.id === permanentDeleteConfirmId)?.name || 'this site'}"? This action cannot be undone.`}
        confirmLabel="Permanently Delete"
        onConfirm={() => {
          if (permanentDeleteConfirmId) handlePermanentDelete(permanentDeleteConfirmId);
        }}
        loading={deleting === permanentDeleteConfirmId}
        variant="destructive"
      />

      {/* Bulk Action Confirmation Dialog */}
      <ConfirmDialog
        open={bulkAction !== null}
        onOpenChange={(open) => !open && setBulkAction(null)}
        title={bulkConfirmTitle}
        description={bulkConfirmDescription}
        confirmLabel={bulkConfirmLabel}
        onConfirm={() => {
          if (bulkAction) return handleBulkSiteAction(bulkAction);
        }}
        loading={bulkProcessing}
        variant="destructive"
      />
    </div>
  );
}
