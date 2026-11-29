// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Organizations settings page — platform-level tenant management.
 *
 * Lists organizations; a row opens the org detail page. Platform admins can
 * create, edit, deactivate, and delete; org admins see only the orgs they
 * administer and can manage members / IdP mappings from the detail page.
 */
import { useState, useEffect, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import { LoaderCircle, Users, Network, Pencil, Trash2 } from 'lucide-react';
import { listOrganizations, deleteOrganization } from '../api/client';
import type { OrganizationItem } from '../api/contract';
import { ConfirmDialog, DataTable, Column, EmptyState } from '../components';
import { RowActions, type RowAction } from '../components/RowActions';
import { StatusBadge } from '../components/StatusBadge';
import { PageHeader } from '../layout/PageHeader';
import { NameCell, CodeCell } from '../lib/table-cells';
import { formatDateTime } from '../lib/formatters';
import { useAuth } from '@/auth';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { toast } from 'sonner';

export default function SettingsOrganizations() {
  const { isPlatformAdmin, refreshUser } = useAuth();
  const navigate = useNavigate();
  const [orgs, setOrgs] = useState<OrganizationItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<OrganizationItem | null>(null);
  const [deleting, setDeleting] = useState(false);

  const loadData = useCallback(async () => {
    try {
      // Include deactivated orgs so they stay visible for deletion (a org must
      // be deactivated before it can be deleted).
      const data = await listOrganizations(true);
      setOrgs(data);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load organizations');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await deleteOrganization(deleteTarget.id);
      toast.success('Organization deleted');
      setDeleteTarget(null);
      // Keep the app-shell org switcher in sync without a manual reload.
      void refreshUser();
      await loadData();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete organization');
    } finally {
      setDeleting(false);
    }
  };

  // The list is authorized server-side per target org: platform admins see
  // every org, org admins see the orgs they administer, everyone else gets an
  // empty list. Gating on the ACTIVE org's role here would wrongly lock out
  // an admin of org B while org A is active.
  if (!loading && !isPlatformAdmin && orgs.length === 0 && !error) {
    return (
      <PermissionDenied message="You do not administer any organization. Organization management is available to organization admins and platform admins." />
    );
  }

  const columns: Column<OrganizationItem>[] = [
    {
      header: 'Name',
      accessor: (org) => (
        <div className="flex items-center gap-2">
          <NameCell>{org.name}</NameCell>
          {org.is_shared && (
            <span
              title={
                org.is_active
                  ? 'Shared organization: its resources are readable (read-only) from every other organization'
                  : 'Designated shared organization — activate it to enable cross-org sharing'
              }
              className="rounded bg-accent/20 px-1.5 py-0.5 text-xs font-medium text-accent-foreground"
            >
              Shared
            </span>
          )}
          {!org.is_active && (
            <span className="rounded bg-muted px-1.5 py-0.5 text-xs font-medium text-muted-foreground">
              Inactive
            </span>
          )}
        </div>
      ),
      sortValue: (org) => org.name,
      filterValue: (org) => `${org.name} ${org.slug}`,
    },
    {
      header: 'Slug',
      accessor: (org) => <CodeCell>{org.slug}</CodeCell>,
      sortValue: (org) => org.slug,
      filterValue: (org) => org.slug,
    },
    {
      header: 'Members',
      accessor: (org) => org.member_count ?? '—',
      sortValue: (org) => org.member_count ?? 0,
      className: 'w-[100px]',
    },
    {
      header: 'Status',
      accessor: (org) => (
        <StatusBadge status={org.is_active ? 'active' : 'inactive'}>
          {org.is_active ? 'Active' : 'Inactive'}
        </StatusBadge>
      ),
      sortValue: (org) => (org.is_active ? 'active' : 'inactive'),
      filterValue: (org) => (org.is_active ? 'Active' : 'Inactive'),
      filterType: 'select',
      className: 'w-[120px]',
    },
    {
      header: 'Created',
      accessor: (org) => formatDateTime(org.created_at),
      sortValue: (org) => org.created_at,
      className: 'w-[180px]',
    },
    {
      header: 'Actions',
      accessor: (org) => {
        const actions: RowAction[] = [
          {
            label: 'Members',
            icon: <Users className="h-4 w-4" />,
            onClick: () => navigate(`/settings/organizations/${org.id}/members`),
          },
          {
            label: 'IdP Mappings',
            icon: <Network className="h-4 w-4" />,
            onClick: () => navigate(`/settings/organizations/${org.id}/idp-mappings`),
          },
        ];
        if (isPlatformAdmin) {
          actions.push({
            label: 'Edit',
            icon: <Pencil className="h-4 w-4" />,
            onClick: () => navigate(`/settings/organizations/${org.id}/edit`),
          });
          actions.push({
            label: 'Delete',
            icon: <Trash2 className="h-4 w-4" />,
            onClick: () => setDeleteTarget(org),
            variant: 'destructive',
            disabled: org.is_active,
          });
        }
        return <RowActions actions={actions} />;
      },
      className: 'w-[80px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div>
      <PageHeader title="Organizations" backTo={{ label: 'Settings', to: '/settings' }}>
        {isPlatformAdmin && (
          <PermissionButton
            requires={{ method: 'POST', path: '/orgs' }}
            size="sm"
            onClick={() => navigate('/settings/organizations/new')}
          >
            + Add Organization
          </PermissionButton>
        )}
      </PageHeader>

      <p className="mb-4 text-sm text-muted-foreground">
        Organizations are the top-level tenant boundary. Each user's membership grants a per-org
        role; members can be added manually or derived from IdP group claims (see IdP Mappings).
      </p>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {loading ? (
            <div className="flex items-center justify-center py-8 text-muted-foreground">
              <LoaderCircle className="mr-2 h-5 w-5 animate-spin" />
              Loading organizations...
            </div>
          ) : orgs.length === 0 ? (
            <EmptyState
              title="No organizations"
              description={
                isPlatformAdmin
                  ? "Click 'Add Organization' to create your first tenant."
                  : 'You do not administer any organization.'
              }
            />
          ) : (
            <DataTable
              columns={columns}
              data={orgs}
              keyAccessor="id"
              onRowClick={(org) => navigate(`/settings/organizations/${org.id}`)}
            />
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => !open && setDeleteTarget(null)}
        title="Delete Organization"
        description={`Permanently delete "${deleteTarget?.name ?? 'this organization'}"? Only deactivated, resource-free organizations can be deleted. This cannot be undone.`}
        confirmLabel="Delete Organization"
        variant="destructive"
        loading={deleting}
        onConfirm={handleDelete}
      />
    </div>
  );
}
