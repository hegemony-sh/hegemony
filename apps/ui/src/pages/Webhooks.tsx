// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Webhooks - the webhook endpoints list, with the deleted view.
 *
 * Endpoints are addressed by an unguessable path token rather than by name, so
 * the list shows what each endpoint triggers rather than its URL.
 */

import { useState, useEffect, useCallback } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { listWebhooks, deleteWebhook, restoreWebhook, permanentDeleteWebhook } from '../api/client';
import type { WebhookEndpointListItem } from '../api/contract';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { DataTable, Column } from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { PageHeader } from '../layout/PageHeader';
import { BadgeCell, CodeCell, CrudActions, MutedCell, SharedBadge } from '../lib/table-cells';
import { useSharedOrgSwitch } from '../lib/useSharedOrgSwitch';
import { TableTabs } from '../components/TableTabsContainer';
import { DeletedTabActions } from '../components/DeletedTabActions';
import { PermissionButton } from '@/components/PermissionButton';
import { usePermissions } from '@/auth';
import { Card, CardContent } from '@/components/ui/card';
import { formatDateWithOffset } from '@/lib/formatters';

export default function Webhooks({ embedded = false }: { embedded?: boolean }) {
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();
  // can() fails open while the capabilities load; keep the row actions out
  // until the real answer is in. Changing a webhook is flow building (editor).
  const { can, isLoading: permissionsLoading } = usePermissions();
  const allowed = (method: string, path: string) => !permissionsLoading && can(method, path);
  const canCreate = allowed('POST', '/webhooks');
  const canEdit = allowed('PATCH', '/webhooks/{webhook_id}');
  const canDelete = allowed('DELETE', '/webhooks/{webhook_id}');
  const [webhooks, setWebhooks] = useState<WebhookEndpointListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [restoring, setRestoring] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<'active' | 'deleted'>('active');
  const [softDeleteConfirmId, setSoftDeleteConfirmId] = useState<string | null>(null);
  const [permanentDeleteConfirmId, setPermanentDeleteConfirmId] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    try {
      const webhookData = await listWebhooks(true);
      setWebhooks(webhookData);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load webhooks');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const activeWebhooks = webhooks.filter((w) => !w.deleted_at);
  const deletedWebhooks = webhooks.filter((w) => !!w.deleted_at);

  const handleSoftDelete = async (id: string) => {
    setDeleting(id);
    setError(null);
    try {
      await deleteWebhook(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete webhook');
    } finally {
      setDeleting(null);
      setSoftDeleteConfirmId(null);
    }
  };

  const handleRestore = async (id: string) => {
    setRestoring(id);
    setError(null);
    try {
      await restoreWebhook(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to restore webhook');
    } finally {
      setRestoring(null);
    }
  };

  const handlePermanentDelete = async (id: string) => {
    setDeleting(id);
    setError(null);
    try {
      await permanentDeleteWebhook(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to permanently delete webhook');
    } finally {
      setDeleting(null);
      setPermanentDeleteConfirmId(null);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  const activeColumns: Column<WebhookEndpointListItem>[] = [
    {
      header: 'Name',
      accessor: (webhook) => (
        <span className="inline-flex items-center gap-2">
          <span className="font-medium text-foreground">{webhook.name}</span>
          {webhook.shared && <SharedBadge onClick={switchToSharedOrg} />}
        </span>
      ),
      sortValue: (webhook) => webhook.name,
      filterValue: (webhook) => webhook.name,
    },
    {
      header: 'Auth',
      accessor: (webhook) => <BadgeCell>{webhook.auth_mode}</BadgeCell>,
      sortValue: (webhook) => webhook.auth_mode,
      filterValue: (webhook) => webhook.auth_mode,
      filterType: 'select',
    },
    {
      header: 'Flow',
      accessor: (webhook) =>
        webhook.flow_id ? (
          <Link
            to={`/flows/${webhook.flow_id}`}
            className="text-primary hover:underline"
            onClick={(e) => e.stopPropagation()}
          >
            {webhook.flow_name ?? webhook.flow_id}
          </Link>
        ) : (
          <CodeCell>—</CodeCell>
        ),
      sortValue: (webhook) => webhook.flow_name ?? '',
      filterValue: (webhook) => webhook.flow_name ?? '',
    },
    {
      header: 'Status',
      accessor: (webhook) => (
        <BadgeCell variant={webhook.enabled ? 'success' : 'muted'}>
          {webhook.enabled ? 'Enabled' : 'Disabled'}
        </BadgeCell>
      ),
      sortValue: (webhook) => (webhook.enabled ? 'enabled' : 'disabled'),
      filterValue: (webhook) => (webhook.enabled ? 'Enabled' : 'Disabled'),
      filterType: 'select',
    },
    {
      header: 'Last Triggered',
      accessor: (webhook) => formatDateWithOffset(webhook.last_triggered_at),
      sortValue: (webhook) => webhook.last_triggered_at || '',
      filterValue: (webhook) => webhook.last_triggered_at || '',
    },
    {
      header: 'Created',
      accessor: (webhook) => formatDateWithOffset(webhook.created_at),
      sortValue: (webhook) => webhook.created_at,
      filterValue: (webhook) => webhook.created_at || '',
    },
    {
      header: 'Actions',
      accessor: (webhook) =>
        webhook.shared ? (
          // Shared-org endpoints are view-only here; duplicating forks the
          // configuration into this org (with its own path token/secret).
          <CrudActions
            onDuplicate={
              canCreate ? () => navigate(`/webhooks/${webhook.id}/duplicate`) : undefined
            }
          />
        ) : (
          <CrudActions
            onEdit={canEdit ? () => navigate(`/webhooks/${webhook.id}/edit`) : undefined}
            onDuplicate={
              canCreate ? () => navigate(`/webhooks/${webhook.id}/duplicate`) : undefined
            }
            onDelete={canDelete ? () => setSoftDeleteConfirmId(webhook.id) : undefined}
            deleting={deleting === webhook.id}
          />
        ),
      className: 'w-[50px]',
      sortable: false,
      filterable: false,
    },
  ];

  const deletedColumns: Column<WebhookEndpointListItem>[] = [
    {
      header: 'Name',
      accessor: (webhook) => (
        <div className="flex items-center gap-2">
          <span className="text-muted-foreground line-through">{webhook.name}</span>
          <span className="text-xs px-1.5 py-0.5 bg-destructive/10 text-destructive rounded">
            Deleted
          </span>
        </div>
      ),
      sortValue: (webhook) => webhook.name,
      filterValue: (webhook) => webhook.name,
    },
    {
      header: 'Auth',
      accessor: (webhook) => <MutedCell>{webhook.auth_mode}</MutedCell>,
      sortValue: (webhook) => webhook.auth_mode,
      filterValue: (webhook) => webhook.auth_mode,
      filterType: 'select',
    },
    {
      header: 'Flow',
      accessor: (webhook) => <MutedCell>{webhook.flow_name ?? '—'}</MutedCell>,
      sortValue: (webhook) => webhook.flow_name ?? '',
      filterValue: (webhook) => webhook.flow_name ?? '',
    },
    {
      header: 'Deleted At',
      accessor: (webhook) => formatDateWithOffset(webhook.deleted_at),
      sortValue: (webhook) => webhook.deleted_at || '',
      filterValue: (webhook) => webhook.deleted_at || '',
    },
    {
      header: 'Actions',
      accessor: (webhook) => (
        <DeletedTabActions
          onRestore={() => handleRestore(webhook.id)}
          onDelete={() => setPermanentDeleteConfirmId(webhook.id)}
          isRestoring={restoring === webhook.id}
          isDeleting={deleting === webhook.id}
          restoreTooltip="Restore webhook"
          deleteTooltip="Permanently delete"
        />
      ),
      className: 'w-[100px]',
      sortable: false,
      filterable: false,
    },
  ];

  const softDeleteTarget = softDeleteConfirmId
    ? (activeWebhooks.find((w) => w.id === softDeleteConfirmId) ?? null)
    : null;
  const permanentDeleteTarget = permanentDeleteConfirmId
    ? (deletedWebhooks.find((w) => w.id === permanentDeleteConfirmId) ?? null)
    : null;

  const headerControls = (
    <div className="flex items-center gap-4">
      <TableTabs
        tabs={[
          { label: 'Active', value: 'active', count: activeWebhooks.length },
          { label: 'Deleted', value: 'deleted', count: deletedWebhooks.length },
        ]}
        activeTab={activeTab}
        onTabChange={(v) => setActiveTab(v as 'active' | 'deleted')}
      />
      <PermissionButton
        requires={{ method: 'POST', path: '/webhooks' }}
        onClick={() => navigate('/webhooks/new')}
      >
        + Add Webhook
      </PermissionButton>
    </div>
  );

  return (
    // Embedded (the Triggers page's tab) drops PageHeader and its bottom
    // margin with it, so the container owns the spacing -- same as Schedules.
    <div className="space-y-6">
      {embedded ? (
        <div className="flex items-center justify-between gap-4">{headerControls}</div>
      ) : (
        <PageHeader title="Webhooks">{headerControls}</PageHeader>
      )}

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {activeTab === 'active' && (
            <>
              {activeWebhooks.length === 0 ? (
                <EmptyState
                  title="No webhook endpoints yet"
                  description="Add a webhook endpoint to trigger flows from external systems."
                />
              ) : (
                <DataTable
                  columns={activeColumns}
                  data={activeWebhooks}
                  keyAccessor="id"
                  onRowClick={(webhook) => navigate(`/webhooks/${webhook.id}`)}
                />
              )}
            </>
          )}

          {activeTab === 'deleted' && (
            <>
              {deletedWebhooks.length === 0 ? (
                <EmptyState
                  title="No deleted webhooks"
                  description="Deleted webhook endpoints will appear here."
                />
              ) : (
                <DataTable columns={deletedColumns} data={deletedWebhooks} keyAccessor="id" />
              )}
            </>
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={softDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setSoftDeleteConfirmId(null)}
        title="Delete Webhook"
        description={`Are you sure you want to delete "${softDeleteTarget?.name || 'this webhook'}"? It can be restored later.`}
        confirmLabel="Delete"
        onConfirm={() => handleSoftDelete(softDeleteConfirmId!)}
        loading={deleting === softDeleteConfirmId}
        variant="destructive"
      />

      <ConfirmDialog
        open={permanentDeleteConfirmId !== null}
        onOpenChange={(open) => !open && setPermanentDeleteConfirmId(null)}
        title="Permanently Delete Webhook"
        description={`Are you sure you want to permanently delete "${permanentDeleteTarget?.name || 'this webhook'}"? This action cannot be undone.`}
        confirmLabel="Permanently Delete"
        onConfirm={() => handlePermanentDelete(permanentDeleteConfirmId!)}
        loading={deleting === permanentDeleteConfirmId}
        variant="destructive"
      />
    </div>
  );
}
