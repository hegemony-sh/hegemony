// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsBackends Page - Manage secret backends configuration
 */
import { useState, useEffect, useCallback } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { LoaderCircle } from 'lucide-react';
import { listSecretBackends, deleteSecretBackend } from '../api/client';
import type { SecretBackendInfo } from '../api/contract';
import { ConfirmDialog, DataTable, Column, EmptyState } from '../components';
import { PageHeader } from '../layout/PageHeader';
import { NameCell, BadgeCell, CodeCell, CrudActions } from '../lib/table-cells';
import { usePermissions } from '@/auth';
import { ConnectionHealthSummary, connectionHealthColumn } from '@/components/ConnectionHealth';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';

export default function SettingsBackends() {
  const { can, isLoading: permissionsLoading, isError: permissionsFailed } = usePermissions();
  const navigate = useNavigate();
  const [backends, setBackends] = useState<SecretBackendInfo[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    try {
      const data = await listSecretBackends();
      setBackends(data);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load backends');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleDelete = async (id: string) => {
    setDeleting(id);
    try {
      await deleteSecretBackend(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete backend');
    } finally {
      setDeleting(null);
      setDeleteConfirmId(null);
    }
  };

  // Find the backend being deleted for the dialog message
  const backendToDelete = deleteConfirmId ? backends.find((b) => b.id === deleteConfirmId) : null;

  // Capability-gated like the Settings hub that links here: the list route is
  // open to viewers, the mutations below to admins.
  if (!can('GET', '/settings/secrets-backends')) {
    return <PermissionDenied message="You do not have permission to view secret backends." />;
  }
  // can() fails open without data, so the row actions wait for a real answer
  // and stay hidden when none comes; the detail page's own buttons remain.
  const canManage =
    !permissionsLoading &&
    !permissionsFailed &&
    can('PATCH', '/settings/secrets-backends/{backend_id}') &&
    can('DELETE', '/settings/secrets-backends/{backend_id}');

  // Define table columns using shared cell utilities
  const columns: Column<SecretBackendInfo>[] = [
    {
      header: 'Tag',
      accessor: (backend) => (
        <div className="flex items-center gap-2">
          <NameCell>{backend.tag}</NameCell>
          {backend.is_default && (
            <span className="rounded bg-primary/10 px-1.5 py-0.5 text-xs font-medium text-primary">
              Default
            </span>
          )}
        </div>
      ),
      sortValue: (backend) => backend.tag,
      filterValue: (backend) => backend.tag,
    },
    connectionHealthColumn<SecretBackendInfo>(),
    {
      header: 'Name',
      accessor: (backend) => backend.name,
      sortValue: (backend) => backend.name,
      filterValue: (backend) => backend.name,
    },
    {
      header: 'Reference Prefix',
      accessor: (backend) => <CodeCell>{backend.scheme}</CodeCell>,
      sortValue: (backend) => backend.scheme,
      filterValue: (backend) => backend.scheme,
    },
    {
      header: 'Type',
      accessor: (backend) => <BadgeCell>{backend.type}</BadgeCell>,
      sortValue: (backend) => backend.type,
      filterValue: (backend) => backend.type,
      filterType: 'select',
    },
    {
      header: 'Schema',
      accessor: (backend) =>
        backend.schema_type ? <CodeCell>{backend.schema_type}</CodeCell> : '—',
      sortValue: (backend) => backend.schema_type || '',
      filterValue: (backend) => backend.schema_type || '',
    },
    {
      header: 'Actions',
      accessor: (backend) => (
        <CrudActions
          onEdit={canManage ? () => navigate(`/settings/backends/${backend.id}/edit`) : undefined}
          onDelete={
            !canManage || backend.tag === 'vault_internal'
              ? undefined
              : () => setDeleteConfirmId(backend.id)
          }
          deleting={deleting === backend.id}
        />
      ),
      className: 'w-[50px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div>
      <PageHeader title="Secret Backends" backTo={{ label: 'Settings', to: '/settings' }}>
        <PermissionButton
          requires={{ method: 'POST', path: '/settings/secrets-backends' }}
          size="sm"
          onClick={() => navigate('/settings/backends/new')}
        >
          + Add Backend
        </PermissionButton>
      </PageHeader>

      <p className="mb-4 text-sm text-muted-foreground">
        Backend types come from installed plugins — see{' '}
        <Link to="/settings/plugins" className="text-primary underline-offset-4 hover:underline">
          Installed Plugins
        </Link>
        .
      </p>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      {backends.length > 0 && <ConnectionHealthSummary label="Backends" tests={backends} />}

      <Card>
        <CardContent className="pt-6">
          {loading ? (
            <div className="flex items-center justify-center py-8 text-muted-foreground">
              <LoaderCircle className="mr-2 h-5 w-5 animate-spin" />
              Loading backends...
            </div>
          ) : backends.length === 0 ? (
            <EmptyState
              title="No backends configured"
              description="Click the 'Add Backend' button to configure your first secrets backend."
            />
          ) : (
            <DataTable
              columns={columns}
              data={backends}
              keyAccessor="id"
              onRowClick={(backend) => navigate(`/settings/backends/${backend.id}`)}
            />
          )}
        </CardContent>
      </Card>

      {/* Delete Confirmation Dialog */}
      <ConfirmDialog
        open={deleteConfirmId !== null}
        onOpenChange={(open) => !open && setDeleteConfirmId(null)}
        title="Delete Secret Backend"
        description={`Are you sure you want to delete the backend "${backendToDelete?.name || 'this backend'}"? Devices with access_config refs and notifications using this backend will no longer be able to resolve their secrets.`}
        confirmLabel="Delete Backend"
        onConfirm={() => {
          if (deleteConfirmId) handleDelete(deleteConfirmId);
        }}
        loading={deleting !== null}
        variant="destructive"
      />
    </div>
  );
}
