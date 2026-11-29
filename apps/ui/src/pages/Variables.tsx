// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Variables - the global variables list, with the deleted view.
 *
 * Values are visible here; this screen is for configuration that flows read by
 * name, not for anything that needs to stay unreadable.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { LoaderCircle } from 'lucide-react';

import {
  deleteVariable,
  listVariables,
  permanentDeleteVariable,
  restoreVariable,
} from '@/api/client';
import type { Variable } from '@/api/contract';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { DeletedTabActions } from '@/components/DeletedTabActions';
import { EmptyState } from '@/components/EmptyState';
import { TableTabs } from '@/components/TableTabsContainer';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent } from '@/components/ui/card';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';
import { CrudActions, MutedCell, NameCell, SharedBadge } from '@/lib/table-cells';
import { useSharedOrgSwitch } from '@/lib/useSharedOrgSwitch';
import { usePermissions } from '@/auth/usePermissions';

function formatValueForCell(value: unknown): string {
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

export default function Variables() {
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();

  const [variables, setVariables] = useState<Variable[]>([]);
  const [deletedVariables, setDeletedVariables] = useState<Variable[]>([]);
  const [activeTab, setActiveTab] = useState<'active' | 'deleted'>('active');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [restoreInProgress, setRestoreInProgress] = useState<string | null>(null);
  const [softDeleteConfirmId, setSoftDeleteConfirmId] = useState<string | null>(null);
  const [permanentDeleteConfirmId, setPermanentDeleteConfirmId] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    try {
      const [active, deleted] = await Promise.all([listVariables(false), listVariables(true)]);
      setVariables(active);
      setDeletedVariables(deleted);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load variables');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleSoftDelete = async (id: string) => {
    setDeleting(id);
    try {
      await deleteVariable(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete variable');
    } finally {
      setDeleting(null);
      setSoftDeleteConfirmId(null);
    }
  };

  const handleRestore = useCallback(
    async (id: string) => {
      setRestoreInProgress(id);
      try {
        await restoreVariable(id);
        await loadData();
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to restore variable');
      } finally {
        setRestoreInProgress(null);
      }
    },
    [loadData],
  );

  const handlePermanentDelete = async (id: string) => {
    setDeleting(id);
    try {
      await permanentDeleteVariable(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to permanently delete variable');
    } finally {
      setDeleting(null);
      setPermanentDeleteConfirmId(null);
    }
  };

  const softDeleteTarget = softDeleteConfirmId
    ? (variables.find((v) => v.id === softDeleteConfirmId) ?? null)
    : null;
  const permanentDeleteTarget = permanentDeleteConfirmId
    ? (deletedVariables.find((v) => v.id === permanentDeleteConfirmId) ?? null)
    : null;

  const { can, isLoading: permissionsLoading } = usePermissions();
  const canEdit = !permissionsLoading && can('PATCH', '/variables/{variable_id}');
  const canCreate = !permissionsLoading && can('POST', '/variables');
  const canDelete = !permissionsLoading && can('DELETE', '/variables/{variable_id}');

  const activeColumns = useMemo<Column<Variable>[]>(
    () => [
      {
        header: 'Name',
        accessor: (item) => (
          <span className="inline-flex items-center gap-2">
            <NameCell>{item.name}</NameCell>
            {item.shared && <SharedBadge onClick={switchToSharedOrg} />}
          </span>
        ),
        sortValue: (item) => item.name,
        filterValue: (item) => item.name,
      },
      {
        header: 'Value',
        accessor: (item) => (
          <span className="font-mono text-sm text-muted-foreground">
            {formatValueForCell(item.value)}
          </span>
        ),
        sortValue: (item) => formatValueForCell(item.value),
        filterValue: (item) => formatValueForCell(item.value),
      },
      {
        header: 'Description',
        accessor: (item) => item.description || <MutedCell italic>—</MutedCell>,
        sortValue: (item) => item.description || '',
        filterValue: (item) => item.description || '',
      },
      {
        header: 'Created',
        accessor: (item) => formatDateWithOffset(item.created_at),
        sortValue: (item) => item.created_at,
        filterValue: (item) => item.created_at,
      },
      {
        header: 'Actions',
        accessor: (item) => (
          // Shared-org variables are read-only here; duplicating forks the
          // value into this org (which then wins on name collisions). Each
          // action shows only when the caller's role allows it.
          <CrudActions
            onEdit={
              !item.shared && canEdit ? () => navigate(`/variables/${item.id}/edit`) : undefined
            }
            onDuplicate={canCreate ? () => navigate(`/variables/${item.id}/duplicate`) : undefined}
            onDelete={!item.shared && canDelete ? () => setSoftDeleteConfirmId(item.id) : undefined}
            deleting={deleting === item.id}
          />
        ),
        className: 'w-[50px]',
        sortable: false,
        filterable: false,
      },
    ],
    [canCreate, canDelete, canEdit, deleting, navigate],
  );

  const deletedColumns = useMemo<Column<Variable>[]>(
    () => [
      {
        header: 'Name',
        accessor: (item) => (
          <div className="flex items-center gap-2">
            <span className="font-medium text-muted-foreground line-through">{item.name}</span>
            <span className="rounded bg-destructive/10 px-1.5 py-0.5 text-xs text-destructive">
              Deleted
            </span>
          </div>
        ),
        sortValue: (item) => item.name,
        filterValue: (item) => item.name,
      },
      {
        header: 'Value',
        accessor: (item) => (
          <span className="font-mono text-sm text-muted-foreground">
            {formatValueForCell(item.value)}
          </span>
        ),
        sortValue: (item) => formatValueForCell(item.value),
        filterValue: (item) => formatValueForCell(item.value),
      },
      {
        header: 'Actions',
        accessor: (item) => (
          <DeletedTabActions
            onRestore={(e) => {
              e.stopPropagation();
              void handleRestore(item.id);
            }}
            onDelete={(e) => {
              e.stopPropagation();
              setPermanentDeleteConfirmId(item.id);
            }}
            isRestoring={restoreInProgress === item.id}
            isDeleting={deleting === item.id}
            restoreTooltip="Restore variable"
            deleteTooltip="Permanently delete variable"
          />
        ),
        sortable: false,
        filterable: false,
        className: 'w-[120px]',
      },
    ],
    [deleting, handleRestore, restoreInProgress],
  );

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        <LoaderCircle className="mr-2 h-5 w-5 animate-spin" />
        Loading variables...
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader title="Variables">
        <div className="flex items-center gap-4">
          <TableTabs
            tabs={[
              { label: 'Active', value: 'active', count: variables.length },
              { label: 'Deleted', value: 'deleted', count: deletedVariables.length },
            ]}
            activeTab={activeTab}
            onTabChange={(v) => setActiveTab(v as 'active' | 'deleted')}
          />
          <PermissionButton
            requires={{ method: 'POST', path: '/variables' }}
            onClick={() => navigate('/variables/new')}
          >
            + Add Variable
          </PermissionButton>
        </div>
      </PageHeader>

      <div className="rounded-md border border-border bg-muted px-4 py-3 text-sm text-muted-foreground">
        Variables are stored in DB in cleartext by design. Do not store sensitive secrets here.
      </div>

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      {variables.length === 0 && deletedVariables.length === 0 ? (
        <EmptyState
          title="No variables yet"
          description="Create your first variable and reference it from supported fields via {{ vars.NAME }}."
        />
      ) : (
        <Card>
          <CardContent className="pt-6">
            {activeTab === 'active' ? (
              variables.length === 0 ? (
                <EmptyState
                  title="No active variables"
                  description="All variables are currently deleted. Restore one from the Deleted tab."
                />
              ) : (
                <DataTable
                  columns={activeColumns}
                  data={variables}
                  keyAccessor="id"
                  onRowClick={(item) => navigate(`/variables/${item.id}`)}
                />
              )
            ) : deletedVariables.length === 0 ? (
              <EmptyState
                title="No deleted variables"
                description="Deleted variables will appear here."
              />
            ) : (
              <DataTable columns={deletedColumns} data={deletedVariables} keyAccessor="id" />
            )}
          </CardContent>
        </Card>
      )}

      <ConfirmDialog
        open={softDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setSoftDeleteConfirmId(null)}
        title="Delete Variable"
        description={`Are you sure you want to delete "${softDeleteTarget?.name || 'this variable'}"? It will be moved to Deleted and can be restored later.`}
        confirmLabel="Delete"
        onConfirm={() => handleSoftDelete(softDeleteConfirmId!)}
        loading={deleting === softDeleteConfirmId}
        variant="destructive"
      />

      <ConfirmDialog
        open={permanentDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setPermanentDeleteConfirmId(null)}
        title="Permanently Delete Variable"
        description={`Are you sure you want to permanently delete "${permanentDeleteTarget?.name || 'this variable'}"? This action cannot be undone.`}
        confirmLabel="Delete Permanently"
        onConfirm={() => handlePermanentDelete(permanentDeleteConfirmId!)}
        loading={deleting === permanentDeleteConfirmId}
        variant="destructive"
      />
    </div>
  );
}
