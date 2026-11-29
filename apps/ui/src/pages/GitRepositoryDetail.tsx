// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GitRepositoryDetail - one repository's configuration, connection test, and
 * delete.
 *
 * The connection test is a mutation rather than a query: it reaches out to the
 * remote, so it runs when asked and its result is reported, never refetched in
 * the background.
 */

import { useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowRightLeft, FolderOpen, Pencil, PlugZap, RefreshCw, Trash2 } from 'lucide-react';

import {
  deleteGitRepository,
  getGitRepository,
  syncGitRepository,
  testGitRepositoryConnection,
} from '@/api/client';
import type { GitRepositorySyncResponse } from '@/api/contract';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { GitSyncHistory } from '@/components/git/GitSyncHistory';
import { PermissionButton } from '@/components/PermissionButton';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ResourceAuditHistory } from '@/components/audit/ResourceAuditHistory';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';

type ActionMessage = {
  tone: 'success' | 'warning' | 'error';
  text: string;
};

function syncSummaryMessage(result: GitRepositorySyncResponse): ActionMessage {
  const summary = result.summary;
  // Sync pulls linked flow definitions only; with none to pull it reads
  // nothing, which a bare "Synced 0 flow(s)" does not make clear.
  if (summary.total === 0) {
    return {
      tone: 'success',
      text: 'No linked flows to pull from this repository (detached flows are skipped). Sync only updates linked flow definitions; to see the latest files, use Browse and click Refresh.',
    };
  }
  if (result.ok) {
    return {
      tone: 'success',
      text: `Synced ${summary.succeeded} flow(s)${summary.skipped ? `, ${summary.skipped} skipped` : ''}${summary.failed ? `, ${summary.failed} failed` : ''}.`,
    };
  }

  return {
    tone: 'warning',
    text: `Sync finished with issues: ${summary.failed} failed, ${summary.conflicts} conflicts. Review the sync history for details.`,
  };
}

export default function GitRepositoryDetail() {
  const { repoId } = useParams<{ repoId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionMessage, setActionMessage] = useState<ActionMessage | null>(null);

  const {
    data: repo,
    isLoading,
    error,
    refetch,
  } = useQuery({
    queryKey: ['git-repository', repoId],
    queryFn: () => getGitRepository(repoId!),
    enabled: !!repoId,
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteGitRepository(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['git-repositories'] });
      navigate('/git-repositories');
    },
  });

  const authMode = useMemo(() => {
    if (!repo) {
      return '—';
    }
    if (repo.ssh_key_secret_ref_set) {
      return 'SSH key';
    }
    if (repo.auth_secret_ref_set) {
      return 'HTTPS token';
    }
    return 'None';
  }, [repo]);

  const handleDelete = async () => {
    if (!repoId) return;

    try {
      setActionError(null);
      await deleteMutation.mutateAsync(repoId);
    } catch (deleteError) {
      const message =
        deleteError instanceof Error ? deleteError.message : 'Failed to delete repository';
      setActionError(message);
      throw deleteError instanceof Error ? deleteError : new Error(message);
    }
  };

  const handleTest = async () => {
    if (!repoId) return;

    try {
      setActionError(null);
      const result = await testGitRepositoryConnection(repoId);
      setActionMessage({
        tone: result.ok ? 'success' : 'error',
        text: result.ok
          ? result.message || result.head_sha || result.checked_branch || 'Connection successful.'
          : result.message || 'Connection test failed.',
      });
      await refetch();
    } catch (testError) {
      setActionMessage(null);
      setActionError(testError instanceof Error ? testError.message : 'Failed to test repository');
    }
  };

  const handleSync = async () => {
    if (!repoId) return;

    try {
      setActionError(null);
      const result = await syncGitRepository(repoId);
      setActionMessage(syncSummaryMessage(result));
      await refetch();
    } catch (syncError) {
      setActionMessage(null);
      setActionError(syncError instanceof Error ? syncError.message : 'Failed to sync repository');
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

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Git Repository"
        itemName={repo.name}
        backTo={{ label: 'Git Repositories', to: '/git-repositories' }}
      >
        <div className="flex items-center gap-2">
          {!repo.shared && (
            <PermissionButton
              requires={{ method: 'PATCH', path: '/git-repositories/{repo_id}' }}
              variant="outline"
              onClick={() => navigate(`/git-repositories/${repo.id}/edit`)}
            >
              <Pencil className="mr-2 h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          <Button variant="outline" onClick={() => navigate(`/git-repositories/${repo.id}/browse`)}>
            <FolderOpen className="mr-2 h-4 w-4" />
            Browse
          </Button>
          {!repo.shared && (
            <PermissionButton
              requires={{ method: 'POST', path: '/git-repositories/{repo_id}/test-connection' }}
              variant="outline"
              onClick={handleTest}
            >
              <PlugZap className="mr-2 h-4 w-4" />
              Test
            </PermissionButton>
          )}
          {!repo.shared && (
            <PermissionButton
              requires={{ method: 'POST', path: '/git-repositories/{repo_id}/sync' }}
              variant="outline"
              onClick={handleSync}
            >
              <RefreshCw className="mr-2 h-4 w-4" />
              Sync
            </PermissionButton>
          )}
          {!repo.shared && (
            <PermissionButton
              requires={{ method: 'DELETE', path: '/git-repositories/{repo_id}' }}
              variant="outline"
              className="text-destructive hover:text-destructive"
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
              : actionMessage.tone === 'warning'
                ? 'rounded-md border border-yellow-500/30 bg-yellow-500/10 px-4 py-3 text-sm text-yellow-700 dark:text-yellow-300'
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
            <div>
              <p className="text-xs text-muted-foreground">URL</p>
              <p className="break-all font-mono text-sm">{repo.url}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Branch</p>
              <p className="font-medium">{repo.branch}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Authentication</p>
              <p className="font-medium">{authMode}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Sync stale seconds</p>
              <p className="font-medium">{repo.sync_stale_seconds ?? 300}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Insecure remotes</p>
              {repo.allow_insecure_url ? (
                <p className="font-medium text-destructive">
                  Allowed — SSRF protection disabled for this repository
                </p>
              ) : (
                <p className="font-medium">Blocked (https:// or git@ on public addresses only)</p>
              )}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Last connected</p>
              <p className="font-medium">{formatDateWithOffset(repo.last_connected_at)}</p>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Audit Information</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p className="font-medium">{formatDateWithOffset(repo.created_at)}</p>
            </div>
            {repo.created_by && (
              <div>
                <p className="text-xs text-muted-foreground">Created by</p>
                <p>{repo.created_by}</p>
              </div>
            )}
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
                  onClick={() => navigate(`/git-repositories/${repo.id}/browse`)}
                >
                  <FolderOpen className="mr-2 h-4 w-4" />
                  Open browse view
                </Button>
                {!repo.shared && (
                  <PermissionButton
                    requires={{ method: 'PATCH', path: '/git-repositories/{repo_id}' }}
                    variant="secondary"
                    size="sm"
                    onClick={() => navigate(`/git-repositories/${repo.id}/edit`)}
                  >
                    <ArrowRightLeft className="mr-2 h-4 w-4" />
                    Update configuration
                  </PermissionButton>
                )}
              </div>
            </div>
          </CardContent>
        </Card>

        <ResourceAuditHistory
          resourceType="git_repository"
          resourceId={repo.id}
          className="md:col-span-2"
        />
      </div>

      <GitSyncHistory repoId={repo.id} />

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={setShowDeleteDialog}
        title="Delete Git Repository"
        description={`Are you sure you want to delete "${repo.name}"? Existing linked features will lose access to this repository.`}
        confirmLabel="Delete"
        variant="destructive"
        loading={deleteMutation.isPending}
        onConfirm={handleDelete}
      />
    </div>
  );
}
