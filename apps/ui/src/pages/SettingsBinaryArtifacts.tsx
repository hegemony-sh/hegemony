// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Artifacts → Binary Artifacts (at /binary-artifacts; the former
 * /settings/binary-artifacts address redirects here).
 *
 * Admin-only page listing every downloadable binary artifact produced by runs,
 * with total storage usage, per-row size, soft-deleted run / purged-content
 * indicators, single and bulk delete, and single and bulk download.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Download, HardDrive, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import {
  bulkDeleteBinaryArtifacts,
  deleteBinaryArtifact,
  downloadBinaryArtifactsZip,
  downloadRunArtifact,
  listBinaryArtifacts,
} from '../api/client';
import type { ListBinaryArtifactsParams } from '../api/client';
import type { BinaryArtifactListItem } from '../api/contract';
import {
  BulkActionToolbar,
  ConfirmDialog,
  DataTable,
  EmptyState,
  hasActiveTableFilters,
  RowActions,
  StatusBadge,
  textFilters,
  type Column,
  type SortState,
  type TableFilterState,
} from '../components';
import { PageHeader } from '../layout/PageHeader';
import { formatBytes, formatDateTime } from '../lib/formatters';
import { useAuth } from '@/auth';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';

const PER_PAGE = 50;

export default function SettingsBinaryArtifacts() {
  const { hasRole } = useAuth();
  const requestIdRef = useRef(0);
  const [items, setItems] = useState<BinaryArtifactListItem[]>([]);
  const [total, setTotal] = useState(0);
  const [totalSizeBytes, setTotalSizeBytes] = useState(0);
  const [page, setPage] = useState(1);
  const [perPage, setPerPage] = useState(PER_PAGE);
  const [sortState, setSortState] = useState<SortState>({
    columnId: 'created',
    direction: 'desc',
  });
  const [filterState, setFilterState] = useState<TableFilterState>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [deleteTarget, setDeleteTarget] = useState<BinaryArtifactListItem | null>(null);
  const [bulkDeleteOpen, setBulkDeleteOpen] = useState(false);
  const [processing, setProcessing] = useState(false);

  const load = useCallback(async () => {
    const id = ++requestIdRef.current;
    setLoading(true);
    setError(null);
    try {
      const resp = await listBinaryArtifacts({
        page,
        perPage,
        sortBy: sortState.columnId as ListBinaryArtifactsParams['sortBy'],
        sortDir: sortState.direction,
        filters: textFilters(filterState),
      });
      if (id !== requestIdRef.current) return;
      if (resp.items.length === 0 && resp.total > 0 && page > 1) {
        setPage(Math.max(1, resp.total_pages));
        return;
      }
      setItems(resp.items);
      setTotal(resp.total);
      setTotalSizeBytes(resp.total_size_bytes);
    } catch (err) {
      if (id !== requestIdRef.current) return;
      setError(err instanceof Error ? err.message : 'Failed to load binary artifacts');
    } finally {
      if (id === requestIdRef.current) setLoading(false);
    }
  }, [filterState, page, perPage, sortState]);

  useEffect(() => {
    void load();
  }, [load]);

  // Drop selections that are no longer visible on the current page.
  useEffect(() => {
    const visible = new Set(items.map((i) => i.id));
    setSelectedIds((prev) => {
      const next = new Set([...prev].filter((id) => visible.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [items]);

  const handleDownloadRow = useCallback(async (item: BinaryArtifactListItem) => {
    try {
      await downloadRunArtifact(item.run_id, item.id, item.name);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Download failed');
    }
  }, []);

  const confirmDelete = useCallback(async () => {
    if (!deleteTarget) return;
    setProcessing(true);
    try {
      await deleteBinaryArtifact(deleteTarget.id);
      toast.success('Binary artifact content deleted');
      setDeleteTarget(null);
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Delete failed');
    } finally {
      setProcessing(false);
    }
  }, [deleteTarget, load]);

  const confirmBulkDelete = useCallback(async () => {
    const ids = [...selectedIds];
    if (ids.length === 0) return;
    setProcessing(true);
    try {
      await bulkDeleteBinaryArtifacts(ids);
      toast.success(`Deleted content of ${ids.length} artifact${ids.length === 1 ? '' : 's'}`);
      setBulkDeleteOpen(false);
      setSelectedIds(new Set());
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Bulk delete failed');
    } finally {
      setProcessing(false);
    }
  }, [selectedIds, load]);

  const handleBulkDownload = useCallback(async () => {
    const ids = [...selectedIds];
    if (ids.length === 0) return;
    setProcessing(true);
    try {
      await downloadBinaryArtifactsZip(ids);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Bulk download failed');
    } finally {
      setProcessing(false);
    }
  }, [selectedIds]);

  const handleSortStateChange = useCallback((next: SortState) => {
    setSortState(next);
    setPage(1);
  }, []);

  const handleFilterStateChange = useCallback((next: TableFilterState) => {
    setFilterState(next);
    setPage(1);
  }, []);

  const columns = useMemo<Column<BinaryArtifactListItem>[]>(
    () => [
      {
        id: 'name',
        header: 'Name',
        accessor: (r) => <span className="font-mono text-xs break-all">{r.name}</span>,
        sortValue: (r) => r.name,
        filterValue: (r) => r.name,
        className: 'min-w-[220px]',
      },
      {
        id: 'size',
        header: 'Size',
        accessor: (r) => (r.content_deleted ? '—' : formatBytes(r.size_bytes)),
        sortValue: (r) => r.size_bytes ?? 0,
        filterValue: (r) => `${r.size_bytes ?? 0} ${formatBytes(r.size_bytes)}`,
        className: 'w-[110px]',
      },
      {
        id: 'run',
        header: 'Run',
        accessor: (r) => (
          <span className="flex items-center gap-2">
            <Link
              to={`/runs/${r.run_id}`}
              className="text-primary hover:underline"
              onClick={(e) => e.stopPropagation()}
            >
              {r.run_name}
            </Link>
            {r.run_deleted && (
              <Badge variant="outline" className="text-xs text-muted-foreground">
                deleted
              </Badge>
            )}
          </span>
        ),
        sortValue: (r) => r.run_name,
        filterValue: (r) => `${r.run_name} ${r.run_deleted ? 'deleted' : ''}`,
        className: 'min-w-[180px]',
      },
      {
        id: 'status',
        header: 'Status',
        accessor: (r) => (
          <StatusBadge status={r.content_deleted ? 'failed' : 'active'} showDot>
            {r.content_deleted ? 'deleted' : 'available'}
          </StatusBadge>
        ),
        sortValue: (r) => (r.content_deleted ? 'deleted' : 'available'),
        filterValue: (r) => (r.content_deleted ? 'deleted' : 'available'),
        className: 'w-[150px]',
      },
      {
        id: 'created',
        header: 'Created',
        accessor: (r) => formatDateTime(r.created_at),
        sortValue: (r) => r.created_at,
        filterValue: (r) => formatDateTime(r.created_at),
        className: 'w-[200px]',
      },
      {
        id: 'actions',
        header: 'Actions',
        accessor: (r) =>
          r.content_deleted ? null : (
            <RowActions
              actions={[
                {
                  label: 'Download',
                  icon: <Download className="h-4 w-4" />,
                  onClick: () => void handleDownloadRow(r),
                },
                {
                  label: 'Delete content',
                  icon: <Trash2 className="h-4 w-4" />,
                  variant: 'destructive',
                  onClick: () => setDeleteTarget(r),
                },
              ]}
            />
          ),
        className: 'w-[80px]',
        sortable: false,
        filterable: false,
      },
    ],
    [handleDownloadRow],
  );

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Settings." />;
  }

  return (
    <div>
      <PageHeader title="Binary Artifacts">
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <HardDrive className="h-4 w-4" />
          <span>
            Total usage:{' '}
            <span className="font-medium text-foreground">{formatBytes(totalSizeBytes)}</span>
          </span>
        </div>
      </PageHeader>
      <p className="mb-4 text-sm text-muted-foreground">
        Downloadable binary artifacts produced by runs. Deleting an artifact purges its stored
        content; the run detail keeps showing the artifact marked as deleted.
      </p>

      {error ? (
        <Card>
          <CardContent className="p-4 text-sm text-destructive">{error}</CardContent>
        </Card>
      ) : loading ? (
        <Card>
          <CardContent className="p-4 text-sm text-muted-foreground">Loading…</CardContent>
        </Card>
      ) : items.length === 0 && total === 0 && !hasActiveTableFilters(filterState) ? (
        <EmptyState
          title="No binary artifacts"
          description="Runs that produce downloadable files will list their artifacts here."
        />
      ) : items.length === 0 && !hasActiveTableFilters(filterState) ? (
        <Card>
          <CardContent className="p-4 text-sm text-muted-foreground">
            No binary artifacts on this page.
          </CardContent>
        </Card>
      ) : (
        <Card>
          <CardContent className="pt-6">
            <BulkActionToolbar
              selectedCount={selectedIds.size}
              itemLabel="artifact"
              onClearSelection={() => setSelectedIds(new Set())}
              actions={[
                {
                  label: 'Download selected',
                  icon: <Download className="h-4 w-4" />,
                  variant: 'outline',
                  disabled: processing,
                  onClick: () => void handleBulkDownload(),
                },
                {
                  label: 'Delete selected',
                  icon: <Trash2 className="h-4 w-4" />,
                  variant: 'destructive',
                  disabled: processing,
                  onClick: () => setBulkDeleteOpen(true),
                },
              ]}
            />
            <DataTable
              columns={columns}
              data={items}
              keyAccessor="id"
              remoteOperations
              sortState={sortState}
              onSortStateChange={handleSortStateChange}
              filterState={filterState}
              onFilterStateChange={handleFilterStateChange}
              selectedRowIds={selectedIds}
              onSelectedRowIdsChange={setSelectedIds}
              isRowSelectable={(r) => !r.content_deleted}
              getSelectionLabel={(r) => r.name}
              pagination={{
                currentPage: page,
                pageSize: perPage,
                total,
                onPageChange: setPage,
                onPageSizeChange: (size) => {
                  setPerPage(size);
                  setPage(1);
                },
              }}
            />
          </CardContent>
        </Card>
      )}

      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => !open && setDeleteTarget(null)}
        title="Delete artifact content?"
        description={
          deleteTarget
            ? `Permanently delete the stored content of "${deleteTarget.name}"? The run detail will show it as deleted. This cannot be undone.`
            : ''
        }
        confirmLabel="Delete"
        variant="destructive"
        loading={processing}
        onConfirm={() => void confirmDelete()}
      />

      <ConfirmDialog
        open={bulkDeleteOpen}
        onOpenChange={(open) => !open && setBulkDeleteOpen(false)}
        title="Delete selected artifact content?"
        description={`Permanently delete the stored content of ${selectedIds.size} artifact${
          selectedIds.size === 1 ? '' : 's'
        }? The runs will show them as deleted. This cannot be undone.`}
        confirmLabel="Delete"
        variant="destructive"
        loading={processing}
        onConfirm={() => void confirmBulkDelete()}
      />
    </div>
  );
}
