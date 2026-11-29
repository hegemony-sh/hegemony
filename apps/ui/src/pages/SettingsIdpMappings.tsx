// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * IdP Mappings page — map identity-provider group claims to org roles.
 *
 * Each mapping says "a token whose <claim> contains <value> grants <role> in
 * this organization". On login, memberships are reconciled from the user's
 * claims (JIT provisioning), so any brokered IdP (Azure AD, Okta, Keycloak
 * local groups, …) drives org membership without manual invites.
 */
import { useState, useEffect, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import { LoaderCircle, Pencil, Trash2 } from 'lucide-react';
import {
  getOrganization,
  listOrgIdpMappings,
  createOrgIdpMapping,
  updateOrgIdpMapping,
  deleteOrgIdpMapping,
  apiErrorStatus,
} from '../api/client';
import type {
  OrganizationItem,
  OrgIdpMappingItem,
  OrgIdpMappingCreateRequest,
} from '../api/contract';
import { ConfirmDialog, DataTable, Column, EmptyState } from '../components';
import { RowActions, type RowAction } from '../components/RowActions';
import { StatusBadge } from '../components/StatusBadge';
import { PageHeader } from '../layout/PageHeader';
import { CodeCell } from '../lib/table-cells';
import { formatDateTime } from '../lib/formatters';
import { ORG_ROLES, type OrgRole, RoleBadge } from '../lib/org-roles';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
  DialogDescription,
} from '@/components/ui/dialog';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { toast } from 'sonner';

interface MappingFormDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSaved: () => void;
  orgRef: string;
  existing?: OrgIdpMappingItem | null;
}

function MappingFormDialog({
  open,
  onOpenChange,
  onSaved,
  orgRef,
  existing,
}: MappingFormDialogProps) {
  const isEdit = !!existing;
  const [claim, setClaim] = useState('groups');
  const [value, setValue] = useState('');
  const [role, setRole] = useState<OrgRole>('viewer');
  const [isActive, setIsActive] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setError(null);
    setClaim(existing?.claim ?? 'groups');
    setValue(existing?.value ?? '');
    setRole((existing?.role as OrgRole) ?? 'viewer');
    setIsActive(existing?.is_active ?? true);
  }, [open, existing]);

  const handleSubmit = async (e?: React.FormEvent) => {
    e?.preventDefault();
    const trimmedValue = value.trim();
    const trimmedClaim = claim.trim() || 'groups';
    if (!trimmedValue) {
      setError('A claim value is required');
      return;
    }
    setSaving(true);
    setError(null);
    try {
      if (isEdit && existing) {
        await updateOrgIdpMapping(orgRef, existing.id, { role, is_active: isActive });
        toast.success('Mapping updated');
      } else {
        const payload: OrgIdpMappingCreateRequest = {
          claim: trimmedClaim,
          value: trimmedValue,
          role,
          is_active: isActive,
        };
        await createOrgIdpMapping(orgRef, payload);
        toast.success('Mapping created');
      }
      onSaved();
      onOpenChange(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save mapping');
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !saving && onOpenChange(next)}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{isEdit ? 'Edit IdP Mapping' : 'Add IdP Mapping'}</DialogTitle>
          <DialogDescription>
            Users whose <span className="font-mono">{claim || 'groups'}</span> claim contains the
            value below are granted the selected role in this organization on login.
          </DialogDescription>
        </DialogHeader>

        {error && (
          <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive">
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4 mt-2">
          <div>
            <Label htmlFor="mapping-claim">Token claim</Label>
            <Input
              id="mapping-claim"
              value={claim}
              onChange={(e) => setClaim(e.target.value)}
              placeholder="groups"
              disabled={isEdit}
            />
            <p className="mt-1 text-xs text-muted-foreground">
              The JWT claim to key off. Must match the server&apos;s configured group claim
              (HEGEMONY_ORG_IDP_GROUP_CLAIM, usually <span className="font-mono">groups</span>) —
              mappings on other claims are rejected. Immutable after creation.
            </p>
          </div>

          <div>
            <Label htmlFor="mapping-value">
              Claim value <span className="text-destructive">*</span>
            </Label>
            <Input
              id="mapping-value"
              value={value}
              onChange={(e) => setValue(e.target.value)}
              placeholder="/NetOps"
              disabled={isEdit}
              required={!isEdit}
            />
            <p className="mt-1 text-xs text-muted-foreground">
              The exact group value emitted by your IdP (e.g.{' '}
              <span className="font-mono">/NetOps</span> or an Azure AD group object id). Immutable
              after creation.
            </p>
          </div>

          <div>
            <Label htmlFor="mapping-role">Role</Label>
            <Select value={role} onValueChange={(v) => setRole(v as OrgRole)}>
              <SelectTrigger id="mapping-role" className="capitalize">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {ORG_ROLES.map((r) => (
                  <SelectItem key={r} value={r} className="capitalize">
                    {r}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <div className="space-y-2">
            <Label id="mapping-active-label">Active</Label>
            <BooleanSegmentedControl
              value={isActive}
              onValueChange={setIsActive}
              trueLabel="Active"
              falseLabel="Disabled"
              ariaLabelledBy="mapping-active-label"
            />
            <p className="text-xs text-muted-foreground">
              Disabled mappings are ignored during login reconciliation.
            </p>
          </div>

          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={saving || (!isEdit && !value.trim())}>
              {saving ? 'Saving...' : isEdit ? 'Save' : 'Create'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export default function SettingsIdpMappings() {
  const { orgRef = '' } = useParams();
  const [org, setOrg] = useState<OrganizationItem | null>(null);
  const [mappings, setMappings] = useState<OrgIdpMappingItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [denied, setDenied] = useState(false);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<OrgIdpMappingItem | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<OrgIdpMappingItem | null>(null);
  const [deleting, setDeleting] = useState(false);

  const loadData = useCallback(async () => {
    try {
      const [orgData, mappingData] = await Promise.all([
        getOrganization(orgRef),
        listOrgIdpMappings(orgRef),
      ]);
      setOrg(orgData);
      setMappings(mappingData);
      setError(null);
      setDenied(false);
    } catch (err) {
      // Authorization is per TARGET org, decided server-side: a 403 means
      // the caller does not administer this particular org.
      setDenied(apiErrorStatus(err) === 403);
      setError(err instanceof Error ? err.message : 'Failed to load mappings');
    } finally {
      setLoading(false);
    }
  }, [orgRef]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await deleteOrgIdpMapping(orgRef, deleteTarget.id);
      toast.success('Mapping deleted');
      setDeleteTarget(null);
      await loadData();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete mapping');
    } finally {
      setDeleting(false);
    }
  };

  if (denied) {
    return (
      <PermissionDenied message="You do not have permission to administer this organization." />
    );
  }

  const columns: Column<OrgIdpMappingItem>[] = [
    {
      header: 'Claim',
      accessor: (m) => <CodeCell>{m.claim}</CodeCell>,
      sortValue: (m) => m.claim,
      filterValue: (m) => m.claim,
      className: 'w-[140px]',
    },
    {
      header: 'Value',
      accessor: (m) => <CodeCell>{m.value}</CodeCell>,
      sortValue: (m) => m.value,
      filterValue: (m) => m.value,
    },
    {
      header: 'Role',
      accessor: (m) => <RoleBadge role={m.role} />,
      sortValue: (m) => m.role,
      filterValue: (m) => m.role,
      className: 'w-[120px]',
    },
    {
      header: 'Status',
      accessor: (m) => (
        <StatusBadge status={m.is_active ? 'active' : 'inactive'}>
          {m.is_active ? 'Active' : 'Disabled'}
        </StatusBadge>
      ),
      sortValue: (m) => (m.is_active ? 'active' : 'inactive'),
      filterValue: (m) => (m.is_active ? 'Active' : 'Disabled'),
      filterType: 'select',
      className: 'w-[110px]',
    },
    {
      header: 'Created',
      accessor: (m) => formatDateTime(m.created_at),
      sortValue: (m) => m.created_at,
      className: 'w-[180px]',
    },
    {
      header: 'Actions',
      accessor: (m) => {
        const actions: RowAction[] = [
          {
            label: 'Edit',
            icon: <Pencil className="h-4 w-4" />,
            onClick: () => {
              setEditing(m);
              setDialogOpen(true);
            },
          },
          {
            label: 'Delete',
            icon: <Trash2 className="h-4 w-4" />,
            onClick: () => setDeleteTarget(m),
            variant: 'destructive',
          },
        ];
        return <RowActions actions={actions} />;
      },
      className: 'w-[80px]',
      sortable: false,
      filterable: false,
    },
  ];

  const title = org ? `${org.name} — IdP Mappings` : 'IdP Mappings';

  return (
    <div>
      <PageHeader
        title={title}
        backTo={{
          label: org?.name ?? 'Organization',
          to: `/settings/organizations/${orgRef}`,
        }}
      >
        <Button
          size="sm"
          onClick={() => {
            setEditing(null);
            setDialogOpen(true);
          }}
        >
          + Add Mapping
        </Button>
      </PageHeader>

      <p className="mb-4 text-sm text-muted-foreground">
        Map identity-provider group claims to roles in this organization. On each login, a user's
        memberships are reconciled from their token claims, so brokered IdPs (Azure AD, Okta,
        Keycloak local groups) grant access automatically — no manual invite needed.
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
              Loading mappings...
            </div>
          ) : mappings.length === 0 ? (
            <EmptyState
              title="No IdP mappings"
              description="Add a mapping to grant org membership from an identity-provider group claim."
            />
          ) : (
            <DataTable columns={columns} data={mappings} keyAccessor="id" />
          )}
        </CardContent>
      </Card>

      <MappingFormDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        onSaved={loadData}
        orgRef={orgRef}
        existing={editing}
      />

      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => !open && setDeleteTarget(null)}
        title="Delete IdP Mapping"
        description={`Delete the mapping ${deleteTarget?.claim ?? ''}="${deleteTarget?.value ?? ''}" → ${deleteTarget?.role ?? ''}? This stops future grants. Existing IdP-derived memberships are removed on next login only when authoritative synchronization is enabled.`}
        confirmLabel="Delete Mapping"
        variant="destructive"
        loading={deleting}
        onConfirm={handleDelete}
      />
    </div>
  );
}
