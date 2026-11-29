// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RegistryCredentials - the organization's logins for external container
 * registries.
 *
 * One row per registry host. Container steps use the row whose host matches
 * their image automatically; the password is a secret reference, never a
 * value, so this list never shows one.
 */

import { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Pencil, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent } from '@/components/ui/card';
import { deleteRegistryCredential, listRegistryCredentials } from '@/api/client';
import type { RegistryCredential } from '@/api/contract';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';
import { SharedBadge } from '@/lib/table-cells';
import { useSharedOrgSwitch } from '@/lib/useSharedOrgSwitch';

export default function RegistryCredentials() {
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();
  const [credentials, setCredentials] = useState<RegistryCredential[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const data = await listRegistryCredentials();
      setCredentials(data);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load registry credentials');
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
      await deleteRegistryCredential(id);
      await loadData();
      toast.success('Registry credential deleted');
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete');
    } finally {
      setDeleting(null);
      setDeleteConfirmId(null);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  const columns: Column<RegistryCredential>[] = [
    {
      header: 'Registry host',
      accessor: (c) => (
        <span className="inline-flex items-center gap-2">
          <span className="font-mono font-medium text-foreground">{c.host}</span>
          {c.shared && <SharedBadge onClick={switchToSharedOrg} />}
        </span>
      ),
      sortValue: (c) => c.host,
      filterValue: (c) => c.host,
    },
    {
      header: 'Username',
      accessor: (c) => <span className="text-sm">{c.username}</span>,
      sortValue: (c) => c.username,
      filterValue: (c) => c.username,
    },
    {
      header: 'Description',
      accessor: (c) => (
        <span className="text-sm text-muted-foreground">{c.description || '—'}</span>
      ),
      sortValue: (c) => c.description || '',
      filterValue: (c) => c.description || '',
    },
    {
      header: 'Last tested OK',
      accessor: (c) => formatDateWithOffset(c.last_connected_at),
      sortValue: (c) => c.last_connected_at || '',
      filterValue: (c) => c.last_connected_at || '',
    },
    {
      header: 'Actions',
      accessor: (c) => (
        <div className="flex items-center gap-2">
          {!c.shared && (
            <PermissionButton
              requires={{ method: 'PATCH', path: '/registry-credentials/{credential_id}' }}
              size="sm"
              variant="ghost"
              onClick={(e) => {
                e.stopPropagation();
                navigate(`/settings/registry-credentials/${c.id}/edit`);
              }}
            >
              <Pencil className="mr-2 h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          {!c.shared && (
            <PermissionButton
              requires={{ method: 'DELETE', path: '/registry-credentials/{credential_id}' }}
              size="sm"
              variant="ghost"
              className="text-destructive hover:text-destructive"
              onClick={(e) => {
                e.stopPropagation();
                setDeleteConfirmId(c.id);
              }}
              disabled={deleting === c.id}
            >
              <Trash2 className="mr-2 h-4 w-4" />
              Delete
            </PermissionButton>
          )}
        </div>
      ),
      className: 'w-[200px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div>
      <PageHeader title="Registry Credentials" backTo={{ label: 'Settings', to: '/settings' }}>
        <div className="flex items-center gap-4">
          <PermissionButton
            requires={{ method: 'POST', path: '/registry-credentials' }}
            onClick={() => navigate('/settings/registry-credentials/new')}
          >
            + Add Credential
          </PermissionButton>
        </div>
      </PageHeader>

      <p className="mb-4 text-sm text-muted-foreground">
        Logins for external container registries. A container step in this organization whose image
        lives on one of these hosts pulls with the matching login automatically; nothing changes in
        the flow. Rows marked shared belong to the shared organization and are shown read-only;
        steps here do not use them.
      </p>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {credentials.length === 0 && !error ? (
            <EmptyState
              title="No registry credentials"
              description="Add a login for a registry such as ghcr.io or Docker Hub so container steps can pull private images."
            />
          ) : credentials.length > 0 ? (
            <DataTable
              columns={columns}
              data={credentials}
              keyAccessor="id"
              onRowClick={(c) => navigate(`/settings/registry-credentials/${c.id}`)}
            />
          ) : null}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={deleteConfirmId !== null}
        onOpenChange={(open) => !open && setDeleteConfirmId(null)}
        title="Delete Registry Credential"
        description="Steps pulling from this registry host will run without a login once the credential is gone."
        confirmLabel="Delete"
        onConfirm={() => handleDelete(deleteConfirmId!)}
        loading={deleting === deleteConfirmId}
        variant="destructive"
      />
    </div>
  );
}
