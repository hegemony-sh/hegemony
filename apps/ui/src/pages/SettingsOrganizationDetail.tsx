// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Organization detail page — overview of one org with quick links into member
 * and IdP-mapping management. Mirrors the resource detail pattern
 * (e.g. SecretBackendDetail): info cards plus header actions.
 */
import { useState, useEffect, useCallback } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { Building2, Clock, Users, Network, Pencil, Trash2 } from 'lucide-react';
import { getOrganization, deleteOrganization, apiErrorStatus } from '../api/client';
import type { OrganizationItem } from '../api/contract';
import { ConfirmDialog } from '../components';
import { StatusBadge } from '../components/StatusBadge';
import { PageHeader } from '../layout/PageHeader';
import { formatDateWithOffset } from '../lib/formatters';
import { useAuth } from '@/auth';
import { PermissionButton } from '@/components/PermissionButton';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ResourceAuditHistory } from '@/components/audit/ResourceAuditHistory';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { toast } from 'sonner';

export default function SettingsOrganizationDetail() {
  const { orgRef = '' } = useParams();
  const { isPlatformAdmin, refreshUser } = useAuth();
  const navigate = useNavigate();
  const [org, setOrg] = useState<OrganizationItem | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [denied, setDenied] = useState(false);
  const [showDelete, setShowDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const loadOrg = useCallback(async () => {
    try {
      setOrg(await getOrganization(orgRef));
      setError(null);
      setDenied(false);
    } catch (err) {
      // Authorization is per TARGET org, decided server-side: a 403 means the
      // caller does not administer (or belong to) this particular org.
      setDenied(apiErrorStatus(err) === 403);
      setError(err instanceof Error ? err.message : 'Failed to load organization');
    } finally {
      setLoading(false);
    }
  }, [orgRef]);

  useEffect(() => {
    loadOrg();
  }, [loadOrg]);

  const handleDelete = async () => {
    setDeleting(true);
    try {
      await deleteOrganization(orgRef);
      toast.success('Organization deleted');
      // Keep the app-shell org switcher in sync without a manual reload.
      void refreshUser();
      navigate('/settings/organizations');
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete organization');
      setDeleting(false);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading organization...
      </div>
    );
  }

  if (denied) {
    return <PermissionDenied message="You do not have permission to view this organization." />;
  }

  if (error || !org) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {error ?? 'Organization not found'}
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Organization"
        itemName={org.name}
        backTo={{ label: 'Organizations', to: '/settings/organizations' }}
      >
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            onClick={() => navigate(`/settings/organizations/${org.id}/members`)}
            className="gap-2"
          >
            <Users className="h-4 w-4" />
            Members
          </Button>
          <Button
            variant="outline"
            onClick={() => navigate(`/settings/organizations/${org.id}/idp-mappings`)}
            className="gap-2"
          >
            <Network className="h-4 w-4" />
            IdP Mappings
          </Button>
          {isPlatformAdmin && (
            <PermissionButton
              requires={{ method: 'PATCH', path: '/orgs/{org_ref}' }}
              variant="outline"
              onClick={() => navigate(`/settings/organizations/${org.id}/edit`)}
              className="gap-2"
            >
              <Pencil className="h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          {isPlatformAdmin && (
            <PermissionButton
              requires={{ method: 'DELETE', path: '/orgs/{org_ref}' }}
              variant="outline"
              onClick={() => setShowDelete(true)}
              disabled={org.is_active}
              title={org.is_active ? 'Deactivate the organization before deleting' : undefined}
              className="gap-2 text-destructive hover:text-destructive"
            >
              <Trash2 className="h-4 w-4" />
              Delete
            </PermissionButton>
          )}
        </div>
      </PageHeader>

      <div className="grid gap-6 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Building2 className="h-5 w-5" />
              Organization Info
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Name</p>
              <p className="font-medium">{org.name}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Slug</p>
              <p className="font-mono text-sm">{org.slug}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Status</p>
              <StatusBadge status={org.is_active ? 'active' : 'inactive'}>
                {org.is_active ? 'Active' : 'Inactive'}
              </StatusBadge>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Members</p>
              <p>{org.member_count ?? '—'}</p>
            </div>
            {org.description && (
              <div>
                <p className="text-xs text-muted-foreground">Description</p>
                <p>{org.description}</p>
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Clock className="h-5 w-5" />
              Audit Information
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p className="font-medium">{formatDateWithOffset(org.created_at)}</p>
            </div>
            {org.updated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Last Updated</p>
                <p className="font-medium">{formatDateWithOffset(org.updated_at)}</p>
              </div>
            )}
          </CardContent>
        </Card>

        <ResourceAuditHistory
          resourceType="organization"
          resourceId={org.id}
          className="md:col-span-2"
        />
      </div>

      <ConfirmDialog
        open={showDelete}
        onOpenChange={(open) => !open && setShowDelete(false)}
        title="Delete Organization"
        description={`Permanently delete "${org.name}"? Only deactivated, resource-free organizations can be deleted. This cannot be undone.`}
        confirmLabel="Delete Organization"
        variant="destructive"
        loading={deleting}
        onConfirm={handleDelete}
      />
    </div>
  );
}
