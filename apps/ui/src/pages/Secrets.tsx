// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Secrets List Page - Shows all backend-stored secrets
 */
import { useState, useEffect, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import { LoaderCircle } from 'lucide-react';
import { listSecrets, deleteSecret, listDiscoveredSecrets, apiErrorStatus } from '../api/client';
import type { DiscoveredSecretItem, SecretRead } from '../api/contract';
import { ConfirmDialog, DataTable, Column, EmptyState } from '../components';
import { PermissionButton } from '../components/PermissionButton';
import { StepSecretWritesCard } from '../components/StepSecretWritesCard';
import { PageHeader } from '../layout/PageHeader';
import {
  NameCell,
  BadgeCell,
  CodeCell,
  CrudActions,
  MutedCell,
  SharedBadge,
} from '../lib/table-cells';
import { useSharedOrgSwitch } from '../lib/useSharedOrgSwitch';
import { usePermissions } from '@/auth';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent } from '@/components/ui/card';
import { formatDateWithOffset } from '@/lib/formatters';

export default function Secrets() {
  const { can: canRoute, isLoading: routesLoading } = usePermissions();
  const canEditSecret = !routesLoading && canRoute('PATCH', '/secrets/{secret_id}');
  const canDeleteSecret = !routesLoading && canRoute('DELETE', '/secrets/{secret_id}');
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();
  const { can } = usePermissions();
  // Whether the caller may browse backends for unmanaged secrets — derived from
  // the real RBAC policy, not a hardcoded role.
  const canBrowseBackends = can('GET', '/secrets/discovered');
  const [secrets, setSecrets] = useState<SecretRead[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [discovered, setDiscovered] = useState<DiscoveredSecretItem[]>([]);
  const [discoveredLoading, setDiscoveredLoading] = useState(true);
  const [discoveredError, setDiscoveredError] = useState<string | null>(null);
  const [discoveredForbidden, setDiscoveredForbidden] = useState(false);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    try {
      const data = await listSecrets();
      setSecrets(data);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load secrets');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  // Discovery walks the backends server-side, so it loads independently of the
  // (fast, DB-only) managed list and never blocks it. Skip it when the caller
  // can't browse backends, and hide the section entirely if the call still
  // comes back 403 (permission changed) — never surface a bare error banner.
  useEffect(() => {
    if (!canBrowseBackends) {
      setDiscoveredForbidden(true);
      setDiscoveredLoading(false);
      return;
    }
    let cancelled = false;
    listDiscoveredSecrets()
      .then((items) => {
        if (!cancelled) {
          setDiscovered(items);
          setDiscoveredError(null);
          setDiscoveredForbidden(false);
        }
      })
      .catch((err) => {
        if (cancelled) return;
        if (apiErrorStatus(err) === 403) {
          setDiscoveredForbidden(true);
          setDiscoveredError(null);
        } else {
          setDiscoveredError(err instanceof Error ? err.message : 'Failed to browse backends');
        }
      })
      .finally(() => {
        if (!cancelled) setDiscoveredLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [canBrowseBackends]);

  const handleDelete = async (id: string) => {
    setDeleting(id);
    try {
      await deleteSecret(id);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete secret');
    } finally {
      setDeleting(null);
      setDeleteConfirmId(null);
    }
  };

  // Find the secret being deleted for the dialog message
  const secretToDelete = deleteConfirmId ? secrets.find((s) => s.id === deleteConfirmId) : null;

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        <LoaderCircle className="mr-2 h-5 w-5 animate-spin" />
        Loading secrets...
      </div>
    );
  }

  // Define table columns using shared cell utilities
  const columns: Column<SecretRead>[] = [
    {
      header: 'Name',
      accessor: (secret) => (
        <span className="inline-flex items-center gap-2">
          <NameCell>{secret.name}</NameCell>
          {secret.shared && <SharedBadge onClick={switchToSharedOrg} />}
          {secret.claimed && (
            <Badge
              variant="outline"
              title="Claimed from pre-existing backend data — deleting removes only Hegemony's registration, never the backend data"
            >
              claimed
            </Badge>
          )}
        </span>
      ),
      sortValue: (secret) => secret.name,
      filterValue: (secret) => secret.name,
    },
    {
      header: 'Backend',
      accessor: (secret) => <BadgeCell>{secret.backend_scheme || '—'}</BadgeCell>,
      sortValue: (secret) => secret.backend_scheme || '',
      filterValue: (secret) => secret.backend_scheme || '—',
      filterType: 'select',
    },
    {
      header: 'Folder',
      accessor: (secret) => <CodeCell>{secret.folder}</CodeCell>,
      sortValue: (secret) => secret.folder,
      filterValue: (secret) => secret.folder,
    },
    {
      header: 'Last Rotated',
      accessor: (secret) =>
        secret.last_rotated_at ? formatDateWithOffset(secret.last_rotated_at) : '—',
      sortValue: (secret) => secret.last_rotated_at || '',
      filterValue: (secret) => secret.last_rotated_at || '',
    },
    {
      header: 'Created',
      accessor: (secret) => formatDateWithOffset(secret.created_at),
      sortValue: (secret) => secret.created_at,
      filterValue: (secret) => secret.created_at,
    },
    {
      header: 'Actions',
      accessor: (secret) =>
        secret.shared ? (
          // Shared-org secrets are read-only here (usable from templates).
          <MutedCell italic>—</MutedCell>
        ) : (
          <CrudActions
            onEdit={canEditSecret ? () => navigate(`/secrets/${secret.id}/edit`) : undefined}
            onDelete={canDeleteSecret ? () => setDeleteConfirmId(secret.id) : undefined}
            deleting={deleting === secret.id}
          />
        ),
      className: 'w-[50px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div>
      <PageHeader title="Secrets">
        <PermissionButton
          requires={{ method: 'POST', path: '/secrets' }}
          onClick={() => navigate('/secrets/new')}
        >
          + Add Secret
        </PermissionButton>
      </PageHeader>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      {secrets.length === 0 ? (
        <EmptyState
          title="No secrets yet"
          description="Click the 'Add Secret' button above to create your first secret."
        />
      ) : (
        <Card>
          <CardContent className="pt-6">
            <DataTable
              columns={columns}
              data={secrets}
              keyAccessor="id"
              onRowClick={(secret) => navigate(`/secrets/${secret.id}`)}
            />
          </CardContent>
        </Card>
      )}

      {!discoveredForbidden && (
        <Card className="mt-6">
          <CardContent className="pt-6 space-y-3">
            <div>
              <h2 className="text-sm font-medium">In backends, not managed by Hegemony</h2>
              <p className="text-xs text-muted-foreground">
                Found by browsing the configured backends (names only — values are never read).
                These can be referenced from templates but have no Hegemony metadata. Claiming one
                registers it as a managed secret without touching its values.
              </p>
            </div>
            {discoveredLoading ? (
              <p className="text-sm text-muted-foreground">Browsing backends…</p>
            ) : discoveredError ? (
              <p className="text-sm text-destructive">{discoveredError}</p>
            ) : discovered.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                Nothing found beyond the secrets managed above.
              </p>
            ) : (
              <div className="divide-y divide-border rounded-md border border-border">
                {discovered.map((item) => (
                  <div
                    key={`${item.backend_id}:${item.folder}`}
                    className="flex flex-col gap-1 p-3 text-sm md:flex-row md:items-center md:justify-between"
                  >
                    <span className="font-mono">{item.folder}</span>
                    <span className="flex flex-wrap items-center gap-2">
                      <Badge variant="outline">{item.backend_tag}</Badge>
                      <code className="text-xs text-muted-foreground">
                        {`{{ secret('${item.backend_scheme}://${item.folder}/<key>') }}`}
                      </code>
                      <PermissionButton
                        requires={{ method: 'POST', path: '/secrets' }}
                        variant="outline"
                        size="sm"
                        onClick={() =>
                          navigate('/secrets/new', {
                            state: { claim: { backendId: item.backend_id, folder: item.folder } },
                          })
                        }
                      >
                        Claim
                      </PermissionButton>
                    </span>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      )}

      <StepSecretWritesCard />

      {/* Delete Confirmation Dialog - claimed secrets are only unregistered, the
          backend data Hegemony did not create stays untouched */}
      <ConfirmDialog
        open={deleteConfirmId !== null}
        onOpenChange={(open) => !open && setDeleteConfirmId(null)}
        title={secretToDelete?.claimed ? 'Remove Claimed Secret' : 'Permanently Delete Secret'}
        description={
          secretToDelete?.claimed
            ? `Remove "${secretToDelete?.name || 'this secret'}" from Hegemony? The data in the backend stays untouched and reappears under discovered secrets; only Hegemony's registration is removed.`
            : `Are you sure you want to delete "${secretToDelete?.name || 'this secret'}"? This will permanently delete the secret data from its backend and cannot be undone. Flows referencing this secret will fail until a replacement is created.`
        }
        confirmLabel={secretToDelete?.claimed ? 'Remove' : 'Delete Permanently'}
        onConfirm={() => {
          if (deleteConfirmId) handleDelete(deleteConfirmId);
        }}
        loading={deleting !== null}
        variant="destructive"
      />
    </div>
  );
}
