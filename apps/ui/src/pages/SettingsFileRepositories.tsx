// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsFileRepositories - configure the file repositories flows read from.
 *
 * One repository is the default and is what the Repository browser opens; the
 * rest are addressed explicitly.
 */

import { useCallback, useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { HardDrive, LoaderCircle, Pencil, Plus, Star, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import { usePermissions } from '@/auth';
import {
  deleteFileRepository,
  ensureDefaultFileRepository,
  listFileRepositories,
  setDefaultFileRepository,
} from '@/api/client';
import type { FileRepository } from '@/api/contract';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { ConnectionHealthSummary, connectionHealthColumn } from '@/components/ConnectionHealth';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { PermissionButton } from '@/components/PermissionButton';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { PageHeader } from '@/layout/PageHeader';
import { SharedBadge } from '@/lib/table-cells';
import { useSharedOrgSwitch } from '@/lib/useSharedOrgSwitch';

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

export default function SettingsFileRepositories() {
  const { can } = usePermissions();
  const navigate = useNavigate();
  const switchToSharedOrg = useSharedOrgSwitch();
  const [repositories, setRepositories] = useState<FileRepository[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [creatingDefault, setCreatingDefault] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<FileRepository | null>(null);
  const [settingDefaultId, setSettingDefaultId] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const data = await listFileRepositories();
      setRepositories(data);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load file repositories');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const handleCreateDefaultRepository = async () => {
    setCreatingDefault(true);
    try {
      await ensureDefaultFileRepository();
      await loadData();
      toast.success('Default file repository ensured');
    } catch (err) {
      const message =
        err instanceof Error ? err.message : 'Failed to ensure the default file repository';
      setError(message);
      toast.error(message);
    } finally {
      setCreatingDefault(false);
    }
  };

  const handleSetDefault = async (repo: FileRepository) => {
    if (settingDefaultId !== null) return;
    setSettingDefaultId(repo.id);
    try {
      await setDefaultFileRepository(repo.id);
      toast.success(`"${repo.name}" is now the default repository`);
      await loadData();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to set the default repository');
      // A concurrent request may have won the race (409); show current state.
      await loadData();
    } finally {
      setSettingDefaultId(null);
    }
  };

  const handleDelete = async () => {
    if (!deleteTarget) return;
    try {
      await deleteFileRepository(deleteTarget.id);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete the file repository');
      // Re-throw so ConfirmDialog keeps the dialog open on failure.
      throw err;
    }
    toast.success(`Deleted "${deleteTarget.name}"`);
    setDeleteTarget(null);
    await loadData();
  };

  // Capability-gated like the Settings hub that links here: the list route is
  // open to viewers; every mutation below carries its own PermissionButton.
  if (!can('GET', '/file-repositories')) {
    return <PermissionDenied message="You do not have permission to view file repositories." />;
  }

  const columns: Column<FileRepository>[] = [
    {
      header: 'Name',
      accessor: (repo) => (
        <span className="inline-flex items-center gap-2">
          <Link
            to={`/settings/file-repositories/${repo.id}`}
            className="font-medium text-foreground hover:underline"
          >
            {repo.name}
          </Link>
          {repo.shared && <SharedBadge onClick={switchToSharedOrg} />}
          {repo.managed && <ManagedBadge />}
        </span>
      ),
      sortValue: (repo) => repo.name,
      filterValue: (repo) => repo.name,
    },
    connectionHealthColumn<FileRepository>(),
    {
      header: 'Kind',
      accessor: (repo) => <span className="text-muted-foreground uppercase">{repo.kind}</span>,
      sortValue: (repo) => repo.kind,
      filterValue: (repo) => repo.kind,
      filterType: 'select',
    },
    {
      header: 'Endpoint',
      accessor: (repo) => <span className="text-muted-foreground">{repo.endpoint_url}</span>,
      sortValue: (repo) => repo.endpoint_url,
      filterValue: (repo) => repo.endpoint_url,
    },
    {
      header: 'Bucket',
      accessor: (repo) => <span className="text-muted-foreground">{repo.bucket}</span>,
      sortValue: (repo) => repo.bucket,
      filterValue: (repo) => repo.bucket,
    },
    {
      header: 'Prefix',
      accessor: (repo) => <code className="text-xs font-mono text-foreground">{repo.prefix}</code>,
      sortValue: (repo) => repo.prefix,
      filterValue: (repo) => repo.prefix,
    },
    {
      header: 'Credentials',
      accessor: (repo) =>
        repo.access_key_id_ref_set || repo.secret_access_key_ref_set ? (
          <span className="text-muted-foreground">Custom</span>
        ) : (
          <span className="text-muted-foreground">Platform</span>
        ),
      sortValue: (repo) =>
        repo.access_key_id_ref_set || repo.secret_access_key_ref_set ? 'custom' : 'platform',
      filterValue: (repo) =>
        repo.access_key_id_ref_set || repo.secret_access_key_ref_set ? 'custom' : 'platform',
    },
    {
      header: 'Default',
      accessor: (repo) =>
        repo.is_default && !repo.shared ? (
          <span className="inline-flex items-center rounded-md bg-primary/10 px-2 py-1 text-xs font-medium text-primary">
            Default
          </span>
        ) : (
          <span className="text-muted-foreground">—</span>
        ),
      sortValue: (repo) => (repo.is_default && !repo.shared ? 'default' : ''),
      filterValue: (repo) => (repo.is_default && !repo.shared ? 'default' : ''),
    },
    {
      header: 'Actions',
      accessor: (repo) => {
        if (repo.shared) {
          return <span className="text-xs text-muted-foreground">Read-only</span>;
        }
        return (
          <div className="flex items-center gap-1">
            {!repo.managed && (
              <PermissionButton
                variant="ghost"
                size="sm"
                title="Edit repository"
                aria-label={`Edit repository ${repo.name}`}
                requires={{ method: 'PATCH', path: '/file-repositories/{file_repository_id}' }}
                onClick={() => navigate(`/settings/file-repositories/${repo.id}/edit`)}
              >
                <Pencil className="h-4 w-4" />
              </PermissionButton>
            )}
            {!repo.is_default && (
              <PermissionButton
                variant="ghost"
                size="sm"
                title="Make this the organization's default repository"
                aria-label={`Make ${repo.name} the default repository`}
                disabled={settingDefaultId !== null}
                requires={{
                  method: 'POST',
                  path: '/file-repositories/{file_repository_id}/set-default',
                }}
                onClick={() => void handleSetDefault(repo)}
              >
                <Star className="h-4 w-4" />
              </PermissionButton>
            )}
            {!repo.managed && (
              <PermissionButton
                variant="ghost"
                size="sm"
                title={
                  repo.is_default
                    ? 'The default repository cannot be deleted — set another default first'
                    : 'Delete repository'
                }
                aria-label={`Delete repository ${repo.name}`}
                disabled={repo.is_default}
                requires={{ method: 'DELETE', path: '/file-repositories/{file_repository_id}' }}
                onClick={() => setDeleteTarget(repo)}
              >
                <Trash2 className="h-4 w-4 text-destructive" />
              </PermissionButton>
            )}
          </div>
        );
      },
    },
  ];

  return (
    <div>
      <PageHeader title="File Repositories" backTo={{ label: 'Settings', to: '/settings' }}>
        <Button variant="outline" size="sm" onClick={() => navigate('/file-repositories')}>
          Open Files
        </Button>
        <PermissionButton
          size="sm"
          requires={{ method: 'POST', path: '/file-repositories' }}
          onClick={() => navigate('/settings/file-repositories/new')}
        >
          <Plus className="mr-1 h-4 w-4" />
          Add Repository
        </PermissionButton>
      </PageHeader>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <div className="mb-4 rounded-lg border border-border bg-muted/30 p-4">
        <p className="text-sm text-muted-foreground">
          <strong>Scope:</strong> Repository configuration lives in Settings, while file browsing,
          uploads, imports, and file selection stay on the main <strong>File Repositories</strong>{' '}
          page.
        </p>
      </div>

      <div className="mb-6 rounded-lg border border-border bg-muted/30 p-4">
        <p className="text-sm text-muted-foreground">
          Each organization has its own repositories and its own default; the platform-provisioned{' '}
          <strong>Internal object storage</strong> repository is managed via environment variables
          (HEGEMONY_S3_*) and cannot be edited here. Repositories published by the shared
          organization appear with a <strong>Shared</strong> badge and are read-only. Repositories
          use the platform S3 credentials by default; configure per-repository secret refs to reach
          another S3-compatible endpoint.
        </p>
      </div>

      {repositories.length > 0 && (
        <ConnectionHealthSummary label="Repositories" tests={repositories} />
      )}

      <Card>
        <CardContent className="pt-6">
          {loading ? (
            <div className="flex items-center justify-center py-8 text-muted-foreground">
              <LoaderCircle className="mr-2 h-5 w-5 animate-spin" />
              Loading file repositories...
            </div>
          ) : repositories.length === 0 ? (
            <EmptyState
              title="No file repository configured"
              description={
                'Create the default file repository before users can browse, upload, and select files.'
              }
              icon={<HardDrive className="h-12 w-12" />}
              action={
                <PermissionButton
                  requires={{ method: 'POST', path: '/file-repositories/ensure-default' }}
                  onClick={handleCreateDefaultRepository}
                  disabled={creatingDefault}
                >
                  {creatingDefault ? 'Creating…' : 'Create Default File Repository'}
                </PermissionButton>
              }
            />
          ) : (
            <DataTable columns={columns} data={repositories} keyAccessor="id" />
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={!!deleteTarget}
        onOpenChange={(next) => {
          if (!next) setDeleteTarget(null);
        }}
        title="Delete File Repository"
        description={
          deleteTarget
            ? `Delete "${deleteTarget.name}"? Folder metadata is removed; objects already in the bucket are not touched. Repositories still holding files cannot be deleted.`
            : ''
        }
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleDelete}
      />
    </div>
  );
}
