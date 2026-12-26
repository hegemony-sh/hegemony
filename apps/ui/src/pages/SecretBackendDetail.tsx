// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SecretBackendDetail Page - Shows detailed view of a secret backend
 */
import { useState } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { Folder, KeyRound, Pencil, PlugZap, Trash2, Clock, Info } from 'lucide-react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  apiErrorStatus,
  browseSecretBackend,
  deleteSecretBackend,
  getSecretBackend,
  testSecretBackend,
} from '../api/client';
import { usePermissions } from '@/auth';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { ConnectionHealthFacts } from '@/components/ConnectionHealth';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ResourceAuditHistory } from '@/components/audit/ResourceAuditHistory';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';

/** Browse one level of the backend's contents; folders drill down, leaves show the ref. */
function BackendItemsBrowser({ backendId, scheme }: { backendId: string; scheme: string }) {
  const [path, setPath] = useState('');

  const { data, isLoading, error } = useQuery({
    queryKey: ['secret-backend-items', backendId, path],
    queryFn: () => browseSecretBackend(backendId, path),
    retry: false,
  });

  if (apiErrorStatus(error) === 501) {
    return (
      <p className="text-sm text-muted-foreground">
        This backend type does not support browsing its contents.
      </p>
    );
  }

  const segments = path === '' ? [] : path.split('/');

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-1 text-sm">
        <button
          type="button"
          className="text-primary underline-offset-4 hover:underline"
          onClick={() => setPath('')}
        >
          root
        </button>
        {segments.map((segment, index) => (
          <span key={segments.slice(0, index + 1).join('/')} className="flex items-center gap-1">
            <span className="text-muted-foreground">/</span>
            <button
              type="button"
              className="text-primary underline-offset-4 hover:underline"
              onClick={() => setPath(segments.slice(0, index + 1).join('/'))}
            >
              {segment}
            </button>
          </span>
        ))}
      </div>

      {error ? (
        <p className="text-sm text-destructive">
          {error instanceof Error ? error.message : 'Failed to list backend contents'}
        </p>
      ) : isLoading ? (
        <p className="text-sm text-muted-foreground">Loading…</p>
      ) : (data?.entries.length ?? 0) === 0 ? (
        <p className="text-sm text-muted-foreground">Nothing found under this path.</p>
      ) : (
        <div className="divide-y divide-border rounded-md border border-border">
          {(data?.entries ?? []).map((entry) => {
            const isContainer = entry.endsWith('/');
            const childName = entry.replace(/\/$/, '');
            const childPath = path ? `${path}/${childName}` : childName;
            return isContainer ? (
              <button
                key={entry}
                type="button"
                className="flex w-full items-center gap-2 p-2 text-left text-sm transition-colors hover:bg-accent"
                onClick={() => setPath(childPath)}
              >
                <Folder className="h-4 w-4 text-muted-foreground" />
                {childName}
              </button>
            ) : (
              <div
                key={entry}
                className="flex flex-col gap-1 p-2 text-sm md:flex-row md:items-center md:justify-between"
              >
                <span className="flex items-center gap-2">
                  <KeyRound className="h-4 w-4 text-muted-foreground" />
                  {childName}
                </span>
                <code className="text-xs text-muted-foreground">
                  {`{{ secret('${scheme}://${childPath}/<key>') }}`}
                </code>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export default function SecretBackendDetail() {
  const { backendId } = useParams<{ backendId: string }>();
  const { can } = usePermissions();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const {
    data: backend,
    isLoading,
    error,
  } = useQuery({
    queryKey: ['secret-backend', backendId],
    queryFn: () => getSecretBackend(backendId!),
    enabled: !!backendId,
  });

  const deleteMutation = useMutation({
    mutationFn: deleteSecretBackend,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['secret-backends'] });
      navigate('/settings');
    },
  });

  // Connectivity self-test: the endpoint always answers 200 with success/message.
  // It also becomes the backend's health, which the page shows below.
  const testMutation = useMutation({
    mutationFn: testSecretBackend,
    onSettled: () => queryClient.invalidateQueries({ queryKey: ['secret-backend', backendId] }),
  });

  const handleDelete = async () => {
    if (!backendId) return;
    try {
      setActionError(null);
      await deleteMutation.mutateAsync(backendId);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to delete backend');
    }
  };

  const handleDeleteDialogChange = (open: boolean) => {
    setShowDeleteDialog(open);
    setActionError(null);
  };

  if (!can('GET', '/settings/secrets-backends/{backend_id}')) {
    return <PermissionDenied message="You do not have permission to view secret backends." />;
  }

  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading backend...
      </div>
    );
  }

  if (error || !backend) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {error instanceof Error ? error.message : 'Backend not found'}
      </div>
    );
  }

  const canDelete = backend.tag !== 'vault_internal';

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Secret Backend"
        itemName={backend.name}
        backTo={{ label: 'Secret Backends', to: '/settings/backends' }}
      >
        <div className="flex items-center gap-2">
          <PermissionButton
            requires={{ method: 'POST', path: '/settings/secrets-backends/{backend_id}/test' }}
            variant="outline"
            onClick={() => testMutation.mutate(backend.id)}
            disabled={testMutation.isPending || backend.enabled === false}
            className="gap-2"
            title={
              backend.enabled === false ? 'Enable the backend to test connectivity' : undefined
            }
          >
            <PlugZap className="h-4 w-4" />
            {testMutation.isPending ? 'Testing…' : 'Test Connection'}
          </PermissionButton>
          <PermissionButton
            requires={{ method: 'PATCH', path: '/settings/secrets-backends/{backend_id}' }}
            variant="outline"
            onClick={() => navigate(`/settings/backends/${backend.id}/edit`)}
            className="gap-2"
          >
            <Pencil className="h-4 w-4" />
            Edit
          </PermissionButton>
          {canDelete && (
            <PermissionButton
              requires={{ method: 'DELETE', path: '/settings/secrets-backends/{backend_id}' }}
              variant="outline"
              onClick={() => handleDeleteDialogChange(true)}
              className="gap-2 text-destructive hover:text-destructive"
            >
              <Trash2 className="h-4 w-4" />
              Delete
            </PermissionButton>
          )}
        </div>
      </PageHeader>

      {actionError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {actionError}
        </div>
      )}

      {testMutation.isError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {testMutation.error instanceof Error
            ? testMutation.error.message
            : 'Connectivity test failed'}
        </div>
      )}
      {testMutation.isSuccess &&
        (testMutation.data.success ? (
          <div className="rounded-md border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-400">
            Connection successful — the backend is reachable and authentication works.
          </div>
        ) : (
          <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
            {testMutation.data.message ?? 'Connectivity test failed'}
          </div>
        ))}

      <div className="grid gap-6 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <KeyRound className="h-5 w-5" />
              Backend Info
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <ConnectionHealthFacts test={backend} />
            <div>
              <p className="text-xs text-muted-foreground">Tag</p>
              <p className="font-mono text-sm">{backend.tag}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Reference Prefix</p>
              <p className="font-mono text-sm">{`{{ secret('${backend.scheme}://path/key') }}`}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Type</p>
              <p>{backend.type}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Schema Type</p>
              <p>{backend.schema_type || '—'}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Default</p>
              <p>{backend.is_default ? 'Yes' : 'No'}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Enabled</p>
              <p>{backend.enabled === false ? 'No — skipped for secret resolution' : 'Yes'}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Read-only</p>
              <p>{backend.read_only ? 'Yes — secret writes are rejected' : 'No'}</p>
            </div>
            {backend.description && (
              <div>
                <p className="text-xs text-muted-foreground">Description</p>
                <p>{backend.description}</p>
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
              <p className="font-medium">{formatDateWithOffset(backend.created_at)}</p>
            </div>
            {backend.created_by && (
              <div>
                <p className="text-xs text-muted-foreground">Created By</p>
                <p>{backend.created_by}</p>
              </div>
            )}
            {backend.updated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Last Updated</p>
                <p className="font-medium">{formatDateWithOffset(backend.updated_at)}</p>
              </div>
            )}
            {backend.updated_by && (
              <div>
                <p className="text-xs text-muted-foreground">Updated By</p>
                <p>{backend.updated_by}</p>
              </div>
            )}
          </CardContent>
        </Card>

        <ResourceAuditHistory
          resourceType="secret_backend"
          resourceId={backend.id}
          className="md:col-span-2"
        />
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Info className="h-5 w-5" />
            Configuration
          </CardTitle>
        </CardHeader>
        <CardContent>
          <pre className="overflow-x-auto rounded-md border bg-muted p-3 text-xs">
            {JSON.stringify(backend.config || {}, null, 2)}
          </pre>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Folder className="h-5 w-5" />
            Browse Items
          </CardTitle>
        </CardHeader>
        <CardContent>
          <p className="mb-3 text-sm text-muted-foreground">
            Names only — values are never read. Reference an item's field from any template with the
            shown expression.
          </p>
          <BackendItemsBrowser backendId={backend.id} scheme={backend.scheme} />
        </CardContent>
      </Card>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={handleDeleteDialogChange}
        title="Delete Secret Backend"
        description={`Are you sure you want to delete the backend "${backend.name}"? Devices with access_config refs and notifications using this backend will no longer be able to resolve their secrets.`}
        confirmLabel="Delete Backend"
        onConfirm={handleDelete}
        loading={deleteMutation.isPending}
        variant="destructive"
      />
    </div>
  );
}
