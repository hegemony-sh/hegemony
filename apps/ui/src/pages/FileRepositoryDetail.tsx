// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FileRepositoryDetail - one repository's connection facts and admin actions.
 *
 * Which actions appear depends on where the row came from: managed rows are
 * provisioned from the deployment environment and cannot be edited, and rows
 * belonging to the shared organization are read-only from here, so both hide
 * the affordances the API would refuse anyway. Test Connection reports the
 * failure kind (credentials, network, missing bucket) rather than a bare
 * error, and stamps the last-connected time on success.
 */

import { useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { FolderOpen, Pencil, PlugZap, Star, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import {
  deleteFileRepository,
  getFileRepository,
  listFileRepositoryFolders,
  listFiles,
  setDefaultFileRepository,
  testFileRepositoryConnection,
} from '@/api/client';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { ConnectionHealthFacts } from '@/components/ConnectionHealth';
import { Button } from '@/components/ui/button';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ResourceAuditHistory } from '@/components/audit/ResourceAuditHistory';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';
import { SharedBadge } from '@/lib/table-cells';
import { useSharedOrgSwitch } from '@/lib/useSharedOrgSwitch';

type ActionMessage = {
  tone: 'success' | 'error';
  text: string;
};

function ManagedBadge() {
  return (
    <span
      title="Provisioned from deployment environment settings (HEGEMONY_S3_*); connection settings cannot be edited here"
      className="inline-flex items-center rounded px-2 py-0.5 text-xs font-medium bg-muted text-muted-foreground"
    >
      Managed
    </span>
  );
}

function DefaultBadge() {
  return (
    <span className="inline-flex items-center rounded-md bg-primary/10 px-2 py-1 text-xs font-medium text-primary">
      Default
    </span>
  );
}

export default function FileRepositoryDetail() {
  const { repoId } = useParams<{ repoId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const switchToSharedOrg = useSharedOrgSwitch();
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionMessage, setActionMessage] = useState<ActionMessage | null>(null);
  const [testing, setTesting] = useState(false);

  const {
    data: repo,
    isLoading,
    error,
    refetch,
  } = useQuery({
    queryKey: ['file-repository', repoId],
    queryFn: () => getFileRepository(repoId!),
    enabled: !!repoId,
  });

  const { data: folders } = useQuery({
    queryKey: ['file-repository-folders', repoId],
    queryFn: () => listFileRepositoryFolders(repoId!),
    enabled: !!repoId,
  });

  const { data: files } = useQuery({
    queryKey: ['file-repository-files', repoId],
    queryFn: () => listFiles(undefined, repoId!),
    enabled: !!repoId,
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteFileRepository(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['file-repositories'] });
      navigate('/settings/file-repositories');
    },
  });

  const handleDelete = async () => {
    if (!repoId) return;

    try {
      setActionError(null);
      await deleteMutation.mutateAsync(repoId);
    } catch (deleteError) {
      const message =
        deleteError instanceof Error ? deleteError.message : 'Failed to delete repository';
      setActionError(message);
      // The confirm dialog stays open on failure and covers the page-level
      // error banner, so surface the failure where it is visible too.
      toast.error(message);
      throw deleteError instanceof Error ? deleteError : new Error(message);
    }
  };

  const handleTest = async () => {
    if (!repoId) return;

    setTesting(true);
    try {
      setActionError(null);
      const result = await testFileRepositoryConnection(repoId);
      setActionMessage({
        tone: result.ok ? 'success' : 'error',
        text: result.ok
          ? result.message || `Bucket '${result.bucket}' is reachable.`
          : `${result.message || 'Connection test failed.'}${result.error_kind ? ` (${result.error_kind})` : ''}`,
      });
      await refetch();
    } catch (testError) {
      setActionMessage(null);
      setActionError(testError instanceof Error ? testError.message : 'Failed to test repository');
    } finally {
      setTesting(false);
    }
  };

  const handleSetDefault = async () => {
    if (!repoId) return;

    try {
      setActionError(null);
      const updated = await setDefaultFileRepository(repoId);
      toast.success(`"${updated.name}" is now the default repository`);
      queryClient.invalidateQueries({ queryKey: ['file-repositories'] });
      await refetch();
    } catch (setDefaultError) {
      setActionError(
        setDefaultError instanceof Error
          ? setDefaultError.message
          : 'Failed to set the default repository',
      );
      await refetch();
    }
  };

  if (isLoading) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !repo) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {error instanceof Error ? error.message : 'Repository not found'}
      </div>
    );
  }

  const config = (repo.config ?? {}) as Record<string, unknown>;
  const usesCustomCredentials = repo.access_key_id_ref_set || repo.secret_access_key_ref_set;
  const canEdit = !repo.managed && !repo.shared;

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="File Repository"
        itemName={repo.name}
        backTo={{ label: 'File Repositories', to: '/settings/file-repositories' }}
      >
        <div className="flex items-center gap-2">
          {canEdit && (
            <PermissionButton
              requires={{ method: 'PATCH', path: '/file-repositories/{file_repository_id}' }}
              variant="outline"
              onClick={() => navigate(`/settings/file-repositories/${repo.id}/edit`)}
            >
              <Pencil className="mr-2 h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          <Button variant="outline" onClick={() => navigate(`/file-repositories?repo=${repo.id}`)}>
            <FolderOpen className="mr-2 h-4 w-4" />
            Open in Files
          </Button>
          {!repo.shared && (
            <PermissionButton
              requires={{
                method: 'POST',
                path: '/file-repositories/{file_repository_id}/test-connection',
              }}
              variant="outline"
              onClick={handleTest}
              disabled={testing}
            >
              <PlugZap className="mr-2 h-4 w-4" />
              {testing ? 'Testing…' : 'Test Connection'}
            </PermissionButton>
          )}
          {!repo.shared && !repo.is_default && (
            <PermissionButton
              requires={{
                method: 'POST',
                path: '/file-repositories/{file_repository_id}/set-default',
              }}
              variant="outline"
              onClick={handleSetDefault}
            >
              <Star className="mr-2 h-4 w-4" />
              Set Default
            </PermissionButton>
          )}
          {canEdit && (
            <PermissionButton
              requires={{ method: 'DELETE', path: '/file-repositories/{file_repository_id}' }}
              variant="outline"
              className="text-destructive hover:text-destructive"
              title={
                repo.is_default
                  ? 'The default repository cannot be deleted — set another default first'
                  : undefined
              }
              disabled={repo.is_default}
              onClick={() => setShowDeleteDialog(true)}
            >
              <Trash2 className="mr-2 h-4 w-4" />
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

      {actionMessage && (
        <div
          className={
            actionMessage.tone === 'success'
              ? 'rounded-md border border-primary/20 bg-primary/10 px-4 py-3 text-sm text-foreground'
              : 'rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive'
          }
        >
          {actionMessage.text}
        </div>
      )}

      <div className="grid gap-6 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Repository Details</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="flex flex-wrap gap-2">
              {repo.is_default && !repo.shared && <DefaultBadge />}
              {repo.managed && <ManagedBadge />}
              {repo.shared && <SharedBadge onClick={switchToSharedOrg} />}
            </div>
            <ConnectionHealthFacts test={repo} />
            <div>
              <p className="text-xs text-muted-foreground">Kind</p>
              <p className="font-medium uppercase">{repo.kind}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Endpoint</p>
              <p className="break-all font-mono text-sm">{repo.endpoint_url}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Bucket</p>
              <p className="font-medium">{repo.bucket}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Prefix</p>
              <p className="font-mono text-sm">{repo.prefix || '—'}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Credentials</p>
              <p className="font-medium">
                {usesCustomCredentials
                  ? 'Custom credentials (secret refs)'
                  : 'Platform credentials (HEGEMONY_S3_*)'}
              </p>
            </div>
            {typeof config.region === 'string' && config.region && (
              <div>
                <p className="text-xs text-muted-foreground">Region</p>
                <p className="font-medium">{config.region}</p>
              </div>
            )}
            {typeof config.external_url === 'string' && config.external_url && (
              <div>
                <p className="text-xs text-muted-foreground">External URL</p>
                <p className="break-all font-mono text-sm">{config.external_url}</p>
              </div>
            )}
            {typeof config.direct_download_url === 'string' && config.direct_download_url && (
              <div>
                <p className="text-xs text-muted-foreground">Direct download URL</p>
                <p className="break-all font-mono text-sm">{config.direct_download_url}</p>
                <p className="text-xs text-destructive">
                  Download steps send targets here; files are fetched without a login.
                </p>
              </div>
            )}
            {config.allow_insecure_url === true && (
              <div>
                <p className="text-xs text-muted-foreground">Insecure endpoints</p>
                <p className="font-medium text-destructive">
                  Allowed — SSRF protection disabled for this repository
                </p>
              </div>
            )}
            <div>
              <p className="text-xs text-muted-foreground">Last connected</p>
              <p className="font-medium">{formatDateWithOffset(repo.last_connected_at)}</p>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Contents &amp; Audit</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Files</p>
              <p className="font-medium">{files ? files.length : '—'}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Folders</p>
              <p className="font-medium">{folders ? folders.length : '—'}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p className="font-medium">{formatDateWithOffset(repo.created_at)}</p>
            </div>
            {repo.updated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Updated</p>
                <p className="font-medium">{formatDateWithOffset(repo.updated_at)}</p>
              </div>
            )}
            <div>
              <p className="text-xs text-muted-foreground">Repository actions</p>
              <div className="mt-2 flex flex-wrap gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => navigate(`/file-repositories?repo=${repo.id}`)}
                >
                  <FolderOpen className="mr-2 h-4 w-4" />
                  Browse files
                </Button>
                {canEdit && (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => navigate(`/settings/file-repositories/${repo.id}/edit`)}
                  >
                    <Pencil className="mr-2 h-4 w-4" />
                    Update configuration
                  </Button>
                )}
              </div>
            </div>
          </CardContent>
        </Card>

        <ResourceAuditHistory
          resourceType="file_repository"
          resourceId={repo.id}
          className="md:col-span-2"
        />
      </div>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={setShowDeleteDialog}
        title="Delete File Repository"
        description={`Delete "${repo.name}"? Folder metadata is removed; objects already in the bucket are not touched. Repositories still holding files cannot be deleted.`}
        confirmLabel="Delete"
        variant="destructive"
        loading={deleteMutation.isPending}
        onConfirm={handleDelete}
      />
    </div>
  );
}
