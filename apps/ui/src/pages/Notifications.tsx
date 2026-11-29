// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Notifications - the notification destinations list, with deleted ones kept.
 *
 * Destination types come from the notification registry, so plugin-supplied
 * transports appear here without a UI change. Deleting is soft: a destination
 * moves to the deleted view, because flows may still reference it.
 */

import { usePermissions } from '@/auth';
import { useState, useEffect, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  listNotificationDestinations,
  deleteNotificationDestination,
  testNotificationDestination,
  restoreNotificationDestination,
  permanentDeleteNotificationDestination,
} from '../api/client';
import type { NotificationDestinationListItem } from '../api/contract';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { DataTable, Column } from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { PageHeader } from '../layout/PageHeader';
import { BadgeCell, CrudActions, SharedBadge } from '../lib/table-cells';
import { useSharedOrgSwitch } from '../lib/useSharedOrgSwitch';
import { TableTabs } from '../components/TableTabsContainer';
import { DeletedTabActions } from '../components/DeletedTabActions';
import { Button } from '@/components/ui/button';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent } from '@/components/ui/card';
import { Send, CheckCircle, XCircle, Loader2 } from 'lucide-react';

/** Map destination type to badge label and variant for consistent rendering. */
function getDestinationBadgeProps(destType: string): {
  label: string;
  variant: 'accent' | 'muted';
} {
  switch (destType) {
    case 'email':
      return { label: 'email', variant: 'accent' };
    case 'outgoing_webhook':
      return { label: 'webhook', variant: 'accent' };
    default:
      return { label: destType, variant: 'muted' };
  }
}

function formatDate(dateStr: string): string {
  return new Date(dateStr).toLocaleString();
}

export default function Notifications() {
  const { can: canRoute, isLoading: routesLoading } = usePermissions();
  const canEditDest =
    !routesLoading && canRoute('PATCH', '/notifications/destinations/{destination_id}');
  const canCreateDest = !routesLoading && canRoute('POST', '/notifications/destinations');
  const canDeleteDest =
    !routesLoading && canRoute('DELETE', '/notifications/destinations/{destination_id}');
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();
  const [destinations, setDestinations] = useState<NotificationDestinationListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [testing, setTesting] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<{ id: string; ok: boolean; error?: string } | null>(
    null,
  );
  const [softDeleteConfirmId, setSoftDeleteConfirmId] = useState<string | null>(null);
  const [permanentDeleteConfirmId, setPermanentDeleteConfirmId] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<'active' | 'deleted'>('active');
  const [restoring, setRestoring] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    try {
      const data = await listNotificationDestinations(true);
      setDestinations(data);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load destinations');
    } finally {
      setLoading(false);
    }
  }, []);

  const activeDestinations = destinations.filter((d) => !d.deleted_at);
  const deletedDestinations = destinations.filter((d) => d.deleted_at != null);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleSoftDelete = async (id: string) => {
    setDeleting(id);
    setError(null);

    try {
      await deleteNotificationDestination(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete destination');
    } finally {
      setDeleting(null);
      setSoftDeleteConfirmId(null);
    }
  };

  const handlePermanentDelete = async (id: string) => {
    setDeleting(id);
    setError(null);

    try {
      await permanentDeleteNotificationDestination(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete destination');
    } finally {
      setDeleting(null);
      setPermanentDeleteConfirmId(null);
    }
  };

  const handleRestore = async (id: string) => {
    setRestoring(id);
    setError(null);

    try {
      await restoreNotificationDestination(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to restore destination');
    } finally {
      setRestoring(null);
    }
  };

  const handleTest = async (id: string) => {
    setTesting(id);
    setTestResult(null);
    try {
      const result = await testNotificationDestination(id);
      setTestResult({ id, ok: result.ok, error: result.error ?? undefined });
    } catch (err) {
      setTestResult({ id, ok: false, error: err instanceof Error ? err.message : 'Test failed' });
    } finally {
      setTesting(null);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading destinations...
      </div>
    );
  }

  // Define table columns for active destinations
  const columns: Column<NotificationDestinationListItem>[] = [
    {
      header: 'Name',
      accessor: (dest) => (
        <span className="inline-flex items-center gap-2">
          <span className="font-medium text-foreground">{dest.name}</span>
          {dest.shared && <SharedBadge onClick={switchToSharedOrg} />}
        </span>
      ),
      sortValue: (dest) => dest.name,
      filterValue: (dest) => dest.name,
    },
    {
      header: 'Type',
      accessor: (dest) => {
        const { label, variant } = getDestinationBadgeProps(dest.type);
        return <BadgeCell variant={variant}>{label}</BadgeCell>;
      },
      sortValue: (dest) => dest.type,
      filterValue: (dest) => getDestinationBadgeProps(dest.type).label,
      filterType: 'select',
    },
    {
      header: 'Status',
      accessor: (dest) => (
        <BadgeCell variant={dest.enabled ? 'success' : 'muted'}>
          {dest.enabled ? 'Enabled' : 'Disabled'}
        </BadgeCell>
      ),
      sortValue: (dest) => (dest.enabled ? 'enabled' : 'disabled'),
      filterValue: (dest) => (dest.enabled ? 'Enabled' : 'Disabled'),
      filterType: 'select',
    },
    {
      header: 'Created',
      accessor: (dest) => formatDate(dest.created_at),
      sortValue: (dest) => dest.created_at,
      filterValue: (dest) => formatDate(dest.created_at),
    },
    {
      header: 'Test',
      accessor: (dest) => (
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={(e) => {
              e.stopPropagation();
              handleTest(dest.id);
            }}
            disabled={testing === dest.id || !dest.enabled || dest.shared}
            aria-label={testing === dest.id ? 'Sending test...' : 'Send test notification'}
          >
            {testing === dest.id ? (
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : (
              <Send className="h-4 w-4" />
            )}
          </Button>
          {testResult?.id === dest.id &&
            (testResult.ok ? (
              <CheckCircle className="h-4 w-4 text-green-500" />
            ) : (
              <span className="flex items-center gap-1 text-destructive text-xs">
                <XCircle className="h-4 w-4" />
                {testResult.error}
              </span>
            ))}
        </div>
      ),
      sortable: false,
      filterable: false,
    },
    {
      header: 'Actions',
      accessor: (dest) =>
        dest.shared ? (
          // Shared-org destinations are read-only here; duplicating forks
          // the configuration into this org.
          <CrudActions
            onDuplicate={
              canCreateDest ? () => navigate(`/notifications/${dest.id}/duplicate`) : undefined
            }
          />
        ) : (
          <CrudActions
            onEdit={canEditDest ? () => navigate(`/notifications/${dest.id}/edit`) : undefined}
            onDuplicate={
              canCreateDest ? () => navigate(`/notifications/${dest.id}/duplicate`) : undefined
            }
            onDelete={canDeleteDest ? () => setSoftDeleteConfirmId(dest.id) : undefined}
            deleting={deleting === dest.id}
          />
        ),
      className: 'w-[50px]',
      sortable: false,
      filterable: false,
    },
  ];

  // Define table columns for deleted destinations
  const deletedColumns: Column<NotificationDestinationListItem>[] = [
    {
      header: 'Name',
      accessor: (dest) => (
        <div className="flex items-center gap-2">
          <span className="text-muted-foreground line-through">{dest.name}</span>
          <span className="text-xs px-1.5 py-0.5 bg-destructive/10 text-destructive rounded">
            Deleted
          </span>
        </div>
      ),
      sortValue: (dest) => dest.name,
      filterValue: (dest) => dest.name,
    },
    {
      header: 'Type',
      accessor: (dest) => {
        const { label } = getDestinationBadgeProps(dest.type);
        return <span className="text-muted-foreground">{label}</span>;
      },
      sortValue: (dest) => dest.type,
      filterValue: (dest) => getDestinationBadgeProps(dest.type).label,
      filterType: 'select',
    },
    {
      header: 'Created',
      accessor: (dest) => (
        <span className="text-muted-foreground">{formatDate(dest.created_at)}</span>
      ),
      sortValue: (dest) => dest.created_at,
      filterValue: (dest) => formatDate(dest.created_at),
    },
    {
      header: 'Actions',
      accessor: (dest) => (
        <DeletedTabActions
          onRestore={() => handleRestore(dest.id)}
          onDelete={() => setPermanentDeleteConfirmId(dest.id)}
          isRestoring={restoring === dest.id}
          isDeleting={deleting === dest.id}
          restoreTooltip="Restore destination"
          deleteTooltip="Permanently delete"
        />
      ),
      className: 'w-[100px]',
      sortable: false,
      filterable: false,
    },
  ];

  const softDeleteTarget = softDeleteConfirmId
    ? (activeDestinations.find((d) => d.id === softDeleteConfirmId) ?? null)
    : null;
  const permanentDeleteTarget = permanentDeleteConfirmId
    ? (deletedDestinations.find((d) => d.id === permanentDeleteConfirmId) ?? null)
    : null;

  return (
    <div>
      <PageHeader title="Notification Destinations">
        <div className="flex items-center gap-4">
          <TableTabs
            tabs={[
              { label: 'Active', value: 'active', count: activeDestinations.length },
              { label: 'Deleted', value: 'deleted', count: deletedDestinations.length },
            ]}
            activeTab={activeTab}
            onTabChange={(v) => setActiveTab(v as 'active' | 'deleted')}
          />
          <PermissionButton
            requires={{ method: 'POST', path: '/notifications/destinations' }}
            onClick={() => navigate('/notifications/new')}
          >
            + Add Destination
          </PermissionButton>
        </div>
      </PageHeader>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      {/* Destinations Table */}
      <Card>
        <CardContent className="pt-6">
          {activeTab === 'active' && (
            <>
              {activeDestinations.length === 0 ? (
                <EmptyState
                  title="No notification destinations yet"
                  description="Click the 'Add Destination' button above to configure where notifications are sent."
                />
              ) : (
                <DataTable
                  columns={columns}
                  data={activeDestinations}
                  keyAccessor="id"
                  onRowClick={(dest) => navigate(`/notifications/${dest.id}`)}
                />
              )}
            </>
          )}
          {activeTab === 'deleted' && (
            <>
              {deletedDestinations.length === 0 ? (
                <EmptyState
                  title="No deleted destinations"
                  description="Deleted destinations will appear here."
                />
              ) : (
                <DataTable columns={deletedColumns} data={deletedDestinations} keyAccessor="id" />
              )}
            </>
          )}
        </CardContent>
      </Card>

      {/* Delete Confirmation Dialog */}
      <ConfirmDialog
        open={softDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setSoftDeleteConfirmId(null)}
        title="Delete Destination"
        description={`Are you sure you want to delete "${softDeleteTarget?.name || 'this destination'}"? It will be soft-deleted and can be restored later.`}
        confirmLabel="Delete"
        onConfirm={() => handleSoftDelete(softDeleteConfirmId!)}
        loading={deleting === softDeleteConfirmId}
        variant="destructive"
      />

      <ConfirmDialog
        open={permanentDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setPermanentDeleteConfirmId(null)}
        title="Permanently Delete Destination"
        description={`Are you sure you want to permanently delete "${permanentDeleteTarget?.name || 'this destination'}"? This action cannot be undone.`}
        confirmLabel="Permanently Delete"
        onConfirm={() => handlePermanentDelete(permanentDeleteConfirmId!)}
        loading={deleting === permanentDeleteConfirmId}
        variant="destructive"
      />
    </div>
  );
}
