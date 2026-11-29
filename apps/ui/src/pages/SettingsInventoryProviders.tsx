// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsInventoryProviders - configured inventory providers and registered
 * object types.
 *
 * Two things on one screen deliberately: the providers an operator has set up,
 * and the object types the installed provider plugins can sync. The second
 * explains what the first is capable of.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { Database, Pencil, RotateCcw, Trash2 } from 'lucide-react';

import {
  deleteInventoryProvider,
  listInventoryProviderInventorySummaries,
  listInventoryObjectTypes,
  listInventoryProviderTypes,
  listInventoryProviders,
  permanentDeleteInventoryProvider,
  purgeInventoryProviderInventory,
  restoreInventoryProvider,
} from '@/api/client';
import type {
  InventoryObjectTypeManifest,
  InventoryProviderConfigRead,
  InventoryProviderInventorySummary,
  InventoryProviderTypeInfo,
} from '@/api/contract';
import { useAuth } from '@/auth';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { RowActions } from '@/components/RowActions';
import { StatusBadge } from '@/components/StatusBadge';
import { TableTabs } from '@/components/TableTabsContainer';
import { Badge } from '@/components/ui/badge';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';
import { describeNextSync, describeSyncStatus } from '@/lib/inventorySync';

type ProviderRow = InventoryProviderConfigRead & {
  providerDisplayName: string;
  inventorySummary?: InventoryProviderInventorySummary;
  importedInventoryCount: number;
};

function formatInventoryCounts(summary?: InventoryProviderInventorySummary): string {
  if (!summary || summary.total_count === 0) {
    return '0 imported rows';
  }

  const parts = [
    summary.device_count > 0 ? `${summary.device_count} devices` : null,
    summary.site_count > 0 ? `${summary.site_count} sites` : null,
    summary.object_count > 0 ? `${summary.object_count} objects` : null,
  ].filter((part): part is string => Boolean(part));

  return `${summary.total_count} imported rows${parts.length ? ` (${parts.join(', ')})` : ''}`;
}

export default function SettingsInventoryProviders() {
  const { hasRole } = useAuth();
  const navigate = useNavigate();

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [types, setTypes] = useState<InventoryProviderTypeInfo[]>([]);
  const [providers, setProviders] = useState<InventoryProviderConfigRead[]>([]);
  const [objectTypes, setObjectTypes] = useState<InventoryObjectTypeManifest[]>([]);
  const [inventorySummaries, setInventorySummaries] = useState<InventoryProviderInventorySummary[]>(
    [],
  );
  const [activeTab, setActiveTab] = useState<'active' | 'deleted'>('active');
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);
  const [permanentDeleteConfirmId, setPermanentDeleteConfirmId] = useState<string | null>(null);
  const [purgeConfirmId, setPurgeConfirmId] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [purging, setPurging] = useState<string | null>(null);
  const [restoreInProgress, setRestoreInProgress] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const [providerTypes, providerConfigs, objectTypeManifests, providerInventorySummaries] =
        await Promise.all([
          listInventoryProviderTypes(),
          listInventoryProviders(true),
          listInventoryObjectTypes(),
          listInventoryProviderInventorySummaries(),
        ]);
      setTypes(providerTypes);
      setProviders(providerConfigs);
      setObjectTypes(Array.isArray(objectTypeManifests) ? objectTypeManifests : []);
      setInventorySummaries(
        Array.isArray(providerInventorySummaries) ? providerInventorySummaries : [],
      );
      setError(null);
    } catch (loadError) {
      setError(
        loadError instanceof Error ? loadError.message : 'Failed to load inventory providers',
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const providerTypeMap = useMemo(
    () => new Map(types.map((type) => [type.provider_type, type.display_name])),
    [types],
  );
  const inventorySummaryByProviderId = useMemo(
    () => new Map(inventorySummaries.map((summary) => [summary.provider_id, summary])),
    [inventorySummaries],
  );

  const activeProviders = useMemo(
    () => providers.filter((provider) => !provider.deleted_at),
    [providers],
  );
  const deletedProviders = useMemo(
    () => providers.filter((provider) => provider.deleted_at),
    [providers],
  );

  const providerRows = useMemo<ProviderRow[]>(
    () =>
      activeProviders.map((provider) => ({
        ...provider,
        providerDisplayName: providerTypeMap.get(provider.provider_type) ?? provider.provider_type,
        inventorySummary: inventorySummaryByProviderId.get(provider.id),
        importedInventoryCount: inventorySummaryByProviderId.get(provider.id)?.total_count ?? 0,
      })),
    [activeProviders, inventorySummaryByProviderId, providerTypeMap],
  );
  const deletedProviderRows = useMemo<ProviderRow[]>(
    () =>
      deletedProviders.map((provider) => ({
        ...provider,
        providerDisplayName: providerTypeMap.get(provider.provider_type) ?? provider.provider_type,
        inventorySummary: inventorySummaryByProviderId.get(provider.id),
        importedInventoryCount: inventorySummaryByProviderId.get(provider.id)?.total_count ?? 0,
      })),
    [deletedProviders, inventorySummaryByProviderId, providerTypeMap],
  );
  const orphanedInventoryRows = useMemo(
    () =>
      inventorySummaries.filter((summary) => !summary.provider_exists && summary.total_count > 0),
    [inventorySummaries],
  );

  const handleRestore = useCallback(
    async (providerId: string) => {
      setRestoreInProgress(providerId);
      try {
        await restoreInventoryProvider(providerId);
        await loadData();
      } catch (restoreError) {
        setError(
          restoreError instanceof Error ? restoreError.message : 'Failed to restore provider',
        );
        // Restore runs directly from row actions, so keep failures contained here.
      } finally {
        setRestoreInProgress(null);
      }
    },
    [loadData],
  );

  const handlePurgeInventory = useCallback(async () => {
    if (!purgeConfirmId) return;
    setPurging(purgeConfirmId);
    try {
      await purgeInventoryProviderInventory(purgeConfirmId);
      setPurgeConfirmId(null);
      await loadData();
    } catch (purgeError) {
      const message =
        purgeError instanceof Error ? purgeError.message : 'Failed to purge imported inventory';
      setError(message);
      throw purgeError instanceof Error ? purgeError : new Error(message);
    } finally {
      setPurging(null);
    }
  }, [loadData, purgeConfirmId]);

  const activeColumns = useMemo<Column<ProviderRow>[]>(
    () => [
      {
        id: 'name',
        header: 'Name',
        accessor: (provider) => (
          <div>
            <div className="font-medium">{provider.name}</div>
            <div className="text-xs text-muted-foreground">{provider.id}</div>
          </div>
        ),
        sortValue: (provider) => provider.name,
        filterValue: (provider) => `${provider.name} ${provider.id}`,
      },
      {
        id: 'type',
        header: 'Provider Type',
        accessor: (provider) => provider.providerDisplayName,
        sortValue: (provider) => provider.providerDisplayName,
        filterValue: (provider) => `${provider.provider_type} ${provider.providerDisplayName}`,
      },
      {
        id: 'status',
        header: 'Status',
        accessor: (provider) => (
          <StatusBadge status={provider.enabled ? 'active' : 'inactive'} showDot>
            {provider.enabled ? 'Enabled' : 'Disabled'}
          </StatusBadge>
        ),
        sortValue: (provider) => (provider.enabled ? 'enabled' : 'disabled'),
        filterValue: (provider) => (provider.enabled ? 'Enabled' : 'Disabled'),
        filterType: 'select',
      },
      {
        id: 'schedule',
        header: 'Auto Sync',
        accessor: (provider) =>
          (provider.sync_interval_seconds ?? 0) > 0
            ? `${Math.round((provider.sync_interval_seconds ?? 0) / 60)} min`
            : 'Disabled',
        sortValue: (provider) => provider.sync_interval_seconds ?? 0,
        filterValue: (provider) => String(provider.sync_interval_seconds ?? 0),
      },
      {
        id: 'last_sync',
        header: 'Last Sync',
        accessor: (provider) => formatDateWithOffset(provider.last_sync_at),
        sortValue: (provider) => provider.last_sync_at ?? '',
        filterValue: (provider) => provider.last_sync_at ?? '',
      },
      {
        id: 'last_status',
        header: 'Last Status',
        accessor: (provider) => {
          const status = describeSyncStatus(provider.last_sync_status);
          return (
            <span title={provider.last_sync_error ?? undefined}>
              <StatusBadge status={status.badge} showDot>
                {status.label}
              </StatusBadge>
            </span>
          );
        },
        sortValue: (provider) => provider.last_sync_status ?? '',
        filterValue: (provider) => describeSyncStatus(provider.last_sync_status).label,
        filterType: 'select',
      },
      {
        id: 'next_sync',
        header: 'Next Sync',
        accessor: (provider) => {
          const next = describeNextSync(provider);
          return <span title={next.title}>{next.text}</span>;
        },
        sortValue: (provider) => provider.next_sync_at ?? '',
        filterable: false,
      },
      {
        id: 'actions',
        header: 'Actions',
        accessor: (provider) => (
          <RowActions
            actions={[
              {
                label: 'Edit',
                icon: <Pencil className="h-4 w-4" />,
                onClick: () => navigate(`/settings/inventory-providers/${provider.id}/edit`),
              },
              {
                label: 'Delete',
                icon: <Trash2 className="h-4 w-4" />,
                variant: 'destructive',
                disabled: deleting === provider.id,
                onClick: () => setDeleteConfirmId(provider.id),
              },
            ]}
          />
        ),
        sortable: false,
        filterable: false,
        className: 'w-[80px]',
      },
    ],
    [deleting, navigate],
  );

  const deletedColumns = useMemo<Column<ProviderRow>[]>(
    () => [
      {
        id: 'name',
        header: 'Name',
        accessor: (provider) => (
          <div>
            <div className="flex items-center gap-2">
              <span className="font-medium text-muted-foreground line-through">
                {provider.name}
              </span>
              <Badge variant="destructive">Deleted</Badge>
            </div>
            <div className="text-xs text-muted-foreground">{provider.id}</div>
          </div>
        ),
        sortValue: (provider) => provider.name,
        filterValue: (provider) => `${provider.name} ${provider.id}`,
      },
      {
        id: 'type',
        header: 'Provider Type',
        accessor: (provider) => provider.providerDisplayName,
        sortValue: (provider) => provider.providerDisplayName,
        filterValue: (provider) => `${provider.provider_type} ${provider.providerDisplayName}`,
      },
      {
        id: 'deleted_at',
        header: 'Deleted',
        accessor: (provider) => formatDateWithOffset(provider.deleted_at),
        sortValue: (provider) => provider.deleted_at ?? '',
        filterValue: (provider) => provider.deleted_at ?? '',
      },
      {
        id: 'imported_inventory',
        header: 'Imported Inventory',
        accessor: (provider) => (
          <div>
            <div className="font-medium">{provider.importedInventoryCount}</div>
            <div className="text-xs text-muted-foreground">
              {formatInventoryCounts(provider.inventorySummary)}
            </div>
          </div>
        ),
        sortValue: (provider) => provider.importedInventoryCount,
        filterValue: (provider) => formatInventoryCounts(provider.inventorySummary),
      },
      {
        id: 'actions',
        header: 'Actions',
        accessor: (provider) => (
          <RowActions
            actions={[
              {
                label: 'Restore',
                icon: <RotateCcw className="h-4 w-4" />,
                disabled:
                  restoreInProgress === provider.id ||
                  deleting === provider.id ||
                  purging === provider.id,
                onClick: () => void handleRestore(provider.id),
              },
              {
                label: 'Purge Imported Inventory',
                icon: <Database className="h-4 w-4" />,
                variant: 'destructive',
                disabled: provider.importedInventoryCount === 0 || purging === provider.id,
                onClick: () => setPurgeConfirmId(provider.id),
              },
              {
                label: 'Delete Permanently',
                icon: <Trash2 className="h-4 w-4" />,
                variant: 'destructive',
                disabled: deleting === provider.id,
                onClick: () => setPermanentDeleteConfirmId(provider.id),
              },
            ]}
          />
        ),
        sortable: false,
        filterable: false,
        className: 'w-[120px]',
      },
    ],
    [deleting, handleRestore, purging, restoreInProgress],
  );

  const orphanedColumns = useMemo<Column<InventoryProviderInventorySummary>[]>(
    () => [
      {
        id: 'provider_id',
        header: 'Provider ID',
        accessor: (summary) => (
          <div>
            <div className="font-medium">{summary.provider_id}</div>
            <div className="text-xs text-muted-foreground">No provider config</div>
          </div>
        ),
        sortValue: (summary) => summary.provider_id,
        filterValue: (summary) => summary.provider_id,
      },
      {
        id: 'inventory',
        header: 'Imported Inventory',
        accessor: (summary) => (
          <div>
            <div className="font-medium">{summary.total_count}</div>
            <div className="text-xs text-muted-foreground">{formatInventoryCounts(summary)}</div>
          </div>
        ),
        sortValue: (summary) => summary.total_count,
        filterValue: (summary) => formatInventoryCounts(summary),
      },
      {
        id: 'actions',
        header: 'Actions',
        accessor: (summary) => (
          <RowActions
            actions={[
              {
                label: 'Purge Imported Inventory',
                icon: <Database className="h-4 w-4" />,
                variant: 'destructive',
                disabled: purging === summary.provider_id,
                onClick: () => setPurgeConfirmId(summary.provider_id),
              },
            ]}
          />
        ),
        sortable: false,
        filterable: false,
        className: 'w-[80px]',
      },
    ],
    [purging],
  );

  const handleDelete = async () => {
    if (!deleteConfirmId) return;
    setDeleting(deleteConfirmId);
    try {
      await deleteInventoryProvider(deleteConfirmId);
      setDeleteConfirmId(null);
      await loadData();
    } catch (deleteError) {
      const message =
        deleteError instanceof Error ? deleteError.message : 'Failed to delete provider';
      setError(message);
      throw deleteError instanceof Error ? deleteError : new Error(message);
    } finally {
      setDeleting(null);
    }
  };

  const handlePermanentDelete = async () => {
    if (!permanentDeleteConfirmId) return;
    setDeleting(permanentDeleteConfirmId);
    try {
      await permanentDeleteInventoryProvider(permanentDeleteConfirmId);
      setPermanentDeleteConfirmId(null);
      await loadData();
    } catch (deleteError) {
      const message =
        deleteError instanceof Error
          ? deleteError.message
          : 'Failed to permanently delete provider';
      setError(message);
      throw deleteError instanceof Error ? deleteError : new Error(message);
    } finally {
      setDeleting(null);
    }
  };

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Settings." />;
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading inventory providers...
      </div>
    );
  }

  const providerPendingDelete = activeProviders.find((provider) => provider.id === deleteConfirmId);
  const providerPendingPermanentDelete = deletedProviders.find(
    (provider) => provider.id === permanentDeleteConfirmId,
  );
  const providerPendingPurge = purgeConfirmId
    ? inventorySummaryByProviderId.get(purgeConfirmId)
    : undefined;

  return (
    <div className="space-y-6">
      <PageHeader title="Inventory Providers" backTo={{ label: 'Settings', to: '/settings' }}>
        <PermissionButton
          requires={{ method: 'POST', path: '/inventory/providers' }}
          onClick={() => navigate('/settings/inventory-providers/new')}
        >
          + New Provider
        </PermissionButton>
      </PageHeader>

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Object Types</CardTitle>
          <CardDescription>
            Inventory object types registered in the running process. Plugin packages and full
            provider-type metadata live on the{' '}
            <Link
              to="/settings/plugins"
              className="text-primary underline-offset-4 hover:underline"
            >
              Installed Plugins
            </Link>{' '}
            page.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {objectTypes.length > 0 ? (
            <div className="flex flex-wrap gap-2">
              {objectTypes.map((objectType) => (
                <Link
                  key={objectType.id}
                  to={`/inventory/${objectType.id}`}
                  className="rounded-md border border-border px-3 py-2 text-sm transition-colors hover:border-primary/50 hover:bg-accent"
                >
                  <span className="font-medium">{objectType.display_name}</span>
                  <span className="ml-2 text-xs text-muted-foreground">{objectType.id}</span>
                </Link>
              ))}
            </div>
          ) : (
            <EmptyState
              title="No object types registered"
              description="Install inventory plugin wheels to add provider and object types."
            />
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="flex flex-col gap-3 md:flex-row md:items-start md:justify-between">
          <div>
            <CardTitle>Configured Providers</CardTitle>
            <CardDescription>
              Select a provider to review sync history, connection status, and redacted
              configuration.
            </CardDescription>
          </div>
          <TableTabs
            tabs={[
              { label: 'Active', value: 'active', count: activeProviders.length },
              { label: 'Deleted', value: 'deleted', count: deletedProviders.length },
            ]}
            activeTab={activeTab}
            onTabChange={(value) => setActiveTab(value as 'active' | 'deleted')}
          />
        </CardHeader>
        <CardContent>
          {activeTab === 'active' && providerRows.length === 0 ? (
            <EmptyState
              title="No configured providers"
              description="Create your first provider configuration to connect external inventory."
              action={
                <PermissionButton
                  requires={{ method: 'POST', path: '/inventory/providers' }}
                  onClick={() => navigate('/settings/inventory-providers/new')}
                >
                  Create Provider
                </PermissionButton>
              }
            />
          ) : activeTab === 'active' ? (
            <DataTable
              columns={activeColumns}
              data={providerRows}
              keyAccessor="id"
              onRowClick={(provider) => navigate(`/settings/inventory-providers/${provider.id}`)}
            />
          ) : deletedProviderRows.length === 0 ? (
            <EmptyState
              title="No deleted providers"
              description="Deleted provider configurations will appear here."
            />
          ) : (
            <DataTable columns={deletedColumns} data={deletedProviderRows} keyAccessor="id" />
          )}
        </CardContent>
      </Card>

      {orphanedInventoryRows.length > 0 ? (
        <Card>
          <CardHeader>
            <CardTitle>Orphaned Imported Inventory</CardTitle>
            <CardDescription>
              Imported rows whose provider configuration has already been permanently deleted.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <DataTable
              columns={orphanedColumns}
              data={orphanedInventoryRows}
              keyAccessor="provider_id"
            />
          </CardContent>
        </Card>
      ) : null}

      <ConfirmDialog
        open={deleteConfirmId !== null}
        onOpenChange={(open) => !open && setDeleteConfirmId(null)}
        title="Delete Inventory Provider"
        description={`Delete provider "${providerPendingDelete?.name ?? 'this provider'}"? It will be moved to the Deleted tab and can be restored later.`}
        confirmLabel="Delete"
        variant="destructive"
        loading={deleting === deleteConfirmId}
        onConfirm={handleDelete}
      />

      <ConfirmDialog
        open={permanentDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setPermanentDeleteConfirmId(null)}
        title="Permanently Delete Inventory Provider"
        description={`Permanently delete provider "${providerPendingPermanentDelete?.name ?? 'this provider'}"? This removes the provider configuration and sync history. Imported devices, sites, and objects are not purged; use Purge Imported Inventory first to remove them too.`}
        confirmLabel="Delete Permanently"
        variant="destructive"
        loading={deleting === permanentDeleteConfirmId}
        onConfirm={handlePermanentDelete}
      />

      <ConfirmDialog
        open={purgeConfirmId !== null}
        onOpenChange={(open) => !open && setPurgeConfirmId(null)}
        title="Purge Imported Inventory"
        description={`Permanently delete ${formatInventoryCounts(providerPendingPurge)} for "${purgeConfirmId ?? 'this provider'}"? This cannot be undone.`}
        confirmLabel="Purge Inventory"
        variant="destructive"
        loading={purging === purgeConfirmId}
        onConfirm={handlePurgeInventory}
      />
    </div>
  );
}
