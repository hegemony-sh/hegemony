// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Devices - the device inventory list, filterable by source.
 *
 * Devices from an inventory provider and devices created here appear in one
 * list and are distinguished by a source badge; provider-owned rows are
 * read-only and offer Duplicate instead of Edit, because their truth lives in
 * the provider.
 */

import { usePermissions } from '@/auth';
import { useState, useEffect, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  listDevices,
  deleteDevice,
  restoreDevice,
  permanentDeleteDevice,
  bulkDeleteDevices,
  bulkRestoreDevices,
  bulkPermanentDeleteDevices,
  listSites,
} from '../api/client';
import type { BulkResourceActionResponse, Device, Site } from '../api/contract';
import { RotateCcw, Trash2 } from 'lucide-react';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { BulkActionToolbar } from '../components/BulkActionToolbar';
import { DataTable, Column } from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { TagList } from '../components/TagBadge';
import { PageHeader } from '../layout/PageHeader';
import { NameCell, BadgeCell, MutedCell, CrudActions, SharedBadge } from '../lib/table-cells';
import { useSharedOrgSwitch } from '../lib/useSharedOrgSwitch';
import { formatDateWithOffset } from '../lib/formatters';
import { Button } from '@/components/ui/button';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent } from '@/components/ui/card';
import { TableTabs } from '../components/TableTabsContainer';
import { DeletedTabActions } from '../components/DeletedTabActions';
import { isExternalSource } from '../lib/inventory-source';
import { maintenanceStateLabel, maintenanceStateTitle } from '../lib/deviceLabels';
import { OVERLAY_TAG_TITLE, effectiveTags, overlayKeys } from '../lib/effective-tags';
import { useProviderNames } from '../lib/useProviderNames';

export default function Devices() {
  const { can: canRoute, isLoading: routesLoading } = usePermissions();
  const canEditDevice = !routesLoading && canRoute('PUT', '/devices/{device_id}');
  const canCreateDevice = !routesLoading && canRoute('POST', '/devices');
  const canDeleteDevice = !routesLoading && canRoute('DELETE', '/devices/{device_id}');
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();
  const [devices, setDevices] = useState<Device[]>([]);
  const [deletedDevices, setDeletedDevices] = useState<Device[]>([]);
  const [sites, setSites] = useState<Site[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);
  const [permanentDeleteConfirmId, setPermanentDeleteConfirmId] = useState<string | null>(null);
  const [restoring, setRestoring] = useState<string | null>(null);
  const [bulkAction, setBulkAction] = useState<'delete' | 'restore' | 'permanent' | null>(null);
  const [bulkProcessing, setBulkProcessing] = useState(false);
  const [selectedActiveDeviceIds, setSelectedActiveDeviceIds] = useState<Set<string>>(new Set());
  const [selectedDeletedDeviceIds, setSelectedDeletedDeviceIds] = useState<Set<string>>(new Set());
  const [activeTab, setActiveTab] = useState<'active' | 'deleted'>('active');
  const [sourceFilter, setSourceFilter] = useState<string>('all');
  const providerName = useProviderNames();

  const sourceOptions = Array.from(
    new Set(['local', ...devices.map((device) => device.provider_id || 'local')]),
  );

  const filteredDevices =
    sourceFilter === 'all'
      ? devices
      : devices.filter((device) => (device.provider_id || 'local') === sourceFilter);

  const loadData = useCallback(async () => {
    try {
      const [devicesData, deletedDevicesData, sitesData] = await Promise.all([
        listDevices(false),
        listDevices(true),
        listSites(undefined, true),
      ]);
      setDevices(devicesData);
      setDeletedDevices(deletedDevicesData.filter((device) => device.deleted_at !== null));
      setSites(sitesData);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load devices');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  useEffect(() => {
    const visibleSelectableIds = new Set(
      (sourceFilter === 'all'
        ? devices
        : devices.filter((device) => (device.provider_id || 'local') === sourceFilter)
      )
        .filter((device) => !isExternalSource(device) && !device.shared)
        .map((device) => device.id),
    );
    setSelectedActiveDeviceIds((previous) => {
      const next = new Set([...previous].filter((id) => visibleSelectableIds.has(id)));
      return next.size === previous.size ? previous : next;
    });
  }, [devices, sourceFilter]);

  useEffect(() => {
    const deletedIds = new Set(deletedDevices.map((device) => device.id));
    setSelectedDeletedDeviceIds((previous) => {
      const next = new Set([...previous].filter((id) => deletedIds.has(id)));
      return next.size === previous.size ? previous : next;
    });
  }, [deletedDevices]);

  const handleDeleteDevice = async (deviceId: string) => {
    setDeleting(deviceId);
    setError(null);

    try {
      await deleteDevice(deviceId);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete device');
    } finally {
      setDeleting(null);
      setDeleteConfirmId(null);
    }
  };

  const handleRestoreDevice = async (deviceId: string) => {
    setRestoring(deviceId);
    setError(null);
    try {
      await restoreDevice(deviceId);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to restore device');
    } finally {
      setRestoring(null);
    }
  };

  const handlePermanentDeleteDevice = async (deviceId: string) => {
    setDeleting(deviceId);
    setError(null);
    try {
      await permanentDeleteDevice(deviceId);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to permanently delete device');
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

  const handleBulkDeviceAction = async (action: 'delete' | 'restore' | 'permanent') => {
    const selectedIds =
      action === 'delete'
        ? Array.from(selectedActiveDeviceIds)
        : Array.from(selectedDeletedDeviceIds);
    if (selectedIds.length === 0) return;

    setBulkProcessing(true);
    setError(null);

    try {
      const response =
        action === 'delete'
          ? await bulkDeleteDevices(selectedIds)
          : action === 'restore'
            ? await bulkRestoreDevices(selectedIds)
            : await bulkPermanentDeleteDevices(selectedIds);
      const failedIds = new Set(
        response.results.filter((result) => result.status === 'error').map((result) => result.id),
      );

      await loadData();

      if (action === 'delete') {
        setSelectedActiveDeviceIds(new Set(selectedIds.filter((id) => failedIds.has(id))));
      } else {
        setSelectedDeletedDeviceIds(new Set(selectedIds.filter((id) => failedIds.has(id))));
      }

      const summary = formatBulkResultError(response, 'device');
      if (summary) setError(summary);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to process selected devices');
    } finally {
      setBulkProcessing(false);
      setBulkAction(null);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading devices...
      </div>
    );
  }

  const selectedActiveDevices = filteredDevices.filter((device) =>
    selectedActiveDeviceIds.has(device.id),
  );
  const selectedDeletedDevices = deletedDevices.filter((device) =>
    selectedDeletedDeviceIds.has(device.id),
  );
  const bulkSelectedDevices =
    bulkAction === 'delete' ? selectedActiveDevices : selectedDeletedDevices;
  const bulkDeviceSample = bulkSelectedDevices
    .slice(0, 3)
    .map((device) => `"${device.name}"`)
    .join(', ');
  const bulkDeviceRemainder =
    bulkSelectedDevices.length > 3 ? `, and ${bulkSelectedDevices.length - 3} more` : '';
  const bulkConfirmTitle =
    bulkAction === 'restore'
      ? 'Restore Selected Devices'
      : bulkAction === 'permanent'
        ? 'Permanently Delete Selected Devices'
        : 'Delete Selected Devices';
  const bulkConfirmDescription =
    bulkAction === 'restore'
      ? `Restore ${bulkSelectedDevices.length} selected device${bulkSelectedDevices.length === 1 ? '' : 's'}${bulkDeviceSample ? ` (${bulkDeviceSample}${bulkDeviceRemainder})` : ''}?`
      : bulkAction === 'permanent'
        ? `Permanently delete ${bulkSelectedDevices.length} selected device${bulkSelectedDevices.length === 1 ? '' : 's'}${bulkDeviceSample ? ` (${bulkDeviceSample}${bulkDeviceRemainder})` : ''}? This action cannot be undone.`
        : `Delete ${bulkSelectedDevices.length} selected device${bulkSelectedDevices.length === 1 ? '' : 's'}${bulkDeviceSample ? ` (${bulkDeviceSample}${bulkDeviceRemainder})` : ''}? They will be moved to the Deleted tab and can be restored later.`;
  const bulkConfirmLabel =
    bulkAction === 'restore'
      ? 'Restore Selected'
      : bulkAction === 'permanent'
        ? 'Permanently Delete Selected'
        : 'Delete Selected';

  // Define table columns using shared cell utilities
  const columns: Column<Device>[] = [
    {
      header: 'Name',
      accessor: (device) => (
        <div>
          <div className="flex items-center gap-2">
            <NameCell>{device.name}</NameCell>
            {device.shared && <SharedBadge onClick={switchToSharedOrg} />}
            {device.maintenance_state && device.maintenance_state !== 'active' && (
              <span title={maintenanceStateTitle(device)}>
                <BadgeCell uppercase={false} variant="warning">
                  {maintenanceStateLabel(device)}
                </BadgeCell>
              </span>
            )}
            {device.sync_status === 'stale' && (
              <span
                title={
                  device.last_seen_at
                    ? `Not seen since ${new Date(device.last_seen_at).toLocaleString()}`
                    : 'Not seen in last provider sync'
                }
              >
                <BadgeCell uppercase={false} variant="warning">
                  Stale
                </BadgeCell>
              </span>
            )}
          </div>
          {device.hostname && (
            <div className="text-xs text-muted-foreground">{device.hostname}</div>
          )}
        </div>
      ),
      sortValue: (device) => device.name,
      filterValue: (device) =>
        `${device.name} ${device.hostname || ''} ${device.sync_status || ''} ${
          device.maintenance_state || ''
        }`.trim(),
    },
    {
      header: 'Host',
      accessor: (device) => device.mgmt_host,
      sortValue: (device) => device.mgmt_host,
      filterValue: (device) => device.mgmt_host,
    },
    {
      id: 'source',
      header: 'Source',
      accessor: (device) => {
        const source = device.provider_id || 'local';
        return (
          <span title={source}>
            <BadgeCell uppercase={false}>{providerName(source)}</BadgeCell>
          </span>
        );
      },
      sortValue: (device) => device.provider_id || 'local',
      filterValue: (device) =>
        `${device.provider_id || 'local'} ${providerName(device.provider_id)} ${device.external_id || ''}`,
    },
    {
      header: 'Site',
      accessor: (device) => {
        const siteName = sites.find((s) => s.id === device.site_id)?.name;
        return siteName ? (
          <BadgeCell uppercase={false}>{siteName}</BadgeCell>
        ) : (
          <MutedCell italic>Unassigned</MutedCell>
        );
      },
      sortValue: (device) => sites.find((s) => s.id === device.site_id)?.name || '',
      filterValue: (device) => sites.find((s) => s.id === device.site_id)?.name || 'Unassigned',
      filterType: 'select',
    },
    {
      header: 'Platform',
      accessor: (device) => <BadgeCell>{device.platform}</BadgeCell>,
      sortValue: (device) => device.platform,
      filterValue: (device) => device.platform,
      filterType: 'select',
    },
    {
      header: 'Vendor/Model',
      accessor: (device) =>
        device.attributes?.vendor || device.attributes?.model
          ? `${device.attributes?.vendor || ''}${device.attributes?.vendor && device.attributes?.model ? ' / ' : ''}${device.attributes?.model || ''}`
          : '-',
      sortValue: (device) =>
        `${device.attributes?.vendor || ''} ${device.attributes?.model || ''}`.trim(),
      filterValue: (device) =>
        `${device.attributes?.vendor || ''} ${device.attributes?.model || ''}`.trim(),
    },
    {
      header: 'Tags',
      accessor: (device) => (
        <TagList
          tags={effectiveTags(device)}
          markedKeys={overlayKeys(device)}
          markTitle={OVERLAY_TAG_TITLE}
          maxVisible={2}
          emptyText="—"
        />
      ),
      className: 'max-w-[200px]',
      sortValue: (device) =>
        Object.entries(effectiveTags(device))
          .map(([k, v]) => `${k}=${v}`)
          .join(' '),
      filterValue: (device) =>
        Object.entries(effectiveTags(device))
          .map(([k, v]) => `${k}=${v}`)
          .join(' '),
    },
    {
      header: 'Actions',
      accessor: (device) => (
        <CrudActions
          onEdit={
            isExternalSource(device) || device.shared || !canEditDevice
              ? undefined
              : () => navigate(`/devices/${device.id}/edit`)
          }
          onDuplicate={
            canCreateDevice ? () => navigate(`/devices/${device.id}/duplicate`) : undefined
          }
          onDelete={
            isExternalSource(device) || device.shared || !canDeleteDevice
              ? undefined
              : () => setDeleteConfirmId(device.id)
          }
          deleting={deleting === device.id}
        />
      ),
      className: 'w-[50px]',
      sortable: false,
      filterable: false,
    },
  ];

  // Columns for deleted devices tab
  const deletedColumns: Column<Device>[] = [
    {
      header: 'Name',
      accessor: (device) => (
        <div className="flex items-center gap-2">
          <span className="font-medium text-muted-foreground line-through">{device.name}</span>
          <span className="text-xs px-1.5 py-0.5 bg-destructive/10 text-destructive rounded">
            Deleted
          </span>
        </div>
      ),
      sortValue: (device) => device.name,
      filterValue: (device) => device.name,
    },
    {
      header: 'Hostname',
      accessor: (device) =>
        device.hostname ? (
          <span className="text-muted-foreground">{device.hostname}</span>
        ) : (
          <MutedCell italic>—</MutedCell>
        ),
      sortValue: (device) => device.hostname || '',
      filterValue: (device) => device.hostname || '',
    },
    {
      header: 'Management',
      accessor: (device) => (
        <span className="text-muted-foreground">
          {device.mgmt_host}:{device.mgmt_port}
        </span>
      ),
      sortValue: (device) => `${device.mgmt_host}:${device.mgmt_port}`,
      filterValue: (device) => `${device.mgmt_host}:${device.mgmt_port}`,
    },
    {
      header: 'Deleted At',
      accessor: (device) =>
        device.deleted_at ? (
          <span className="text-muted-foreground">{formatDateWithOffset(device.deleted_at)}</span>
        ) : (
          <MutedCell italic>—</MutedCell>
        ),
      sortValue: (device) => device.deleted_at || '',
      filterValue: (device) => device.deleted_at || '',
    },
    {
      header: 'Actions',
      accessor: (device) => (
        <DeletedTabActions
          onRestore={() => handleRestoreDevice(device.id)}
          onDelete={() => setPermanentDeleteConfirmId(device.id)}
          isRestoring={restoring === device.id}
          isDeleting={deleting === device.id}
          restoreTooltip="Restore device"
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
      <PageHeader title="Devices">
        <div className="flex items-center gap-4">
          {(devices.length > 0 || deletedDevices.length > 0) && (
            <TableTabs
              tabs={[
                { label: 'Active', value: 'active', count: devices.length },
                { label: 'Deleted', value: 'deleted', count: deletedDevices.length },
              ]}
              activeTab={activeTab}
              onTabChange={(v) => setActiveTab(v as 'active' | 'deleted')}
            />
          )}
          <PermissionButton
            requires={{ method: 'POST', path: '/devices' }}
            onClick={() => navigate('/devices/new')}
          >
            + Add Device
          </PermissionButton>
        </div>
      </PageHeader>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      {devices.length === 0 && deletedDevices.length === 0 ? (
        <EmptyState
          title="No devices found"
          description="Click the 'Add Device' button above to get started."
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

                {filteredDevices.length === 0 ? (
                  <EmptyState
                    title="No devices for selected source"
                    description="Try another source filter or add devices from this source."
                  />
                ) : (
                  <>
                    <BulkActionToolbar
                      selectedCount={selectedActiveDeviceIds.size}
                      itemLabel="device"
                      onClearSelection={() => setSelectedActiveDeviceIds(new Set())}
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
                    <DataTable
                      columns={columns}
                      data={filteredDevices}
                      keyAccessor="id"
                      onRowClick={(device) => navigate(`/devices/${device.id}`)}
                      selectedRowIds={selectedActiveDeviceIds}
                      onSelectedRowIdsChange={setSelectedActiveDeviceIds}
                      isRowSelectable={(device) => !isExternalSource(device) && !device.shared}
                      getSelectionLabel={(device) => device.name}
                    />
                  </>
                )}
              </>
            )}

            {activeTab === 'deleted' && (
              <>
                {deletedDevices.length === 0 ? (
                  <EmptyState
                    title="No deleted devices"
                    description="Deleted devices will appear here."
                  />
                ) : (
                  <>
                    <BulkActionToolbar
                      selectedCount={selectedDeletedDeviceIds.size}
                      itemLabel="device"
                      onClearSelection={() => setSelectedDeletedDeviceIds(new Set())}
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
                      data={deletedDevices}
                      keyAccessor="id"
                      selectedRowIds={selectedDeletedDeviceIds}
                      onSelectedRowIdsChange={setSelectedDeletedDeviceIds}
                      getSelectionLabel={(device) => device.name}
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
        open={deleteConfirmId !== null}
        onOpenChange={(open) => !open && setDeleteConfirmId(null)}
        title="Delete Device"
        description="Are you sure you want to delete this device? It will be moved to the Deleted tab and can be restored later."
        confirmLabel="Delete"
        variant="destructive"
        loading={deleting !== null}
        onConfirm={() => {
          if (deleteConfirmId) handleDeleteDevice(deleteConfirmId);
        }}
      />

      {/* Permanent Delete Confirmation Dialog */}
      <ConfirmDialog
        open={permanentDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setPermanentDeleteConfirmId(null)}
        title="Permanently Delete Device"
        description="Are you sure you want to permanently delete this device? This action cannot be undone."
        confirmLabel="Permanently Delete"
        variant="destructive"
        loading={deleting !== null}
        onConfirm={() => {
          if (permanentDeleteConfirmId) handlePermanentDeleteDevice(permanentDeleteConfirmId);
        }}
      />

      {/* Bulk Action Confirmation Dialog */}
      <ConfirmDialog
        open={bulkAction !== null}
        onOpenChange={(open) => !open && setBulkAction(null)}
        title={bulkConfirmTitle}
        description={bulkConfirmDescription}
        confirmLabel={bulkConfirmLabel}
        variant="destructive"
        loading={bulkProcessing}
        onConfirm={() => {
          if (bulkAction) return handleBulkDeviceAction(bulkAction);
        }}
      />
    </div>
  );
}
