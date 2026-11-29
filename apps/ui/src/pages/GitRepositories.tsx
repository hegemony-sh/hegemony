// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GitRepositories - the configured Git repositories list.
 *
 * A repository holds a URL and credential references; what syncs *through* it
 * is configured elsewhere (per flow, or on a platform sync profile). Deleting
 * one is therefore blocked while anything still references it.
 */

import { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Pencil, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { Button } from '@/components/ui/button';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent } from '@/components/ui/card';
import { deleteGitRepository, listGitRepositories } from '@/api/client';
import type { GitRepositoryRead } from '@/api/contract';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';
import { SharedBadge } from '@/lib/table-cells';
import { useSharedOrgSwitch } from '@/lib/useSharedOrgSwitch';

export default function GitRepositories() {
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();
  const [repos, setRepos] = useState<GitRepositoryRead[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const data = await listGitRepositories();
      setRepos(data);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load repositories');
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
      await deleteGitRepository(id);
      await loadData();
      toast.success('Repository deleted');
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

  const columns: Column<GitRepositoryRead>[] = [
    {
      header: 'Name',
      accessor: (r) => (
        <span className="inline-flex items-center gap-2">
          <span className="font-medium text-foreground">{r.name}</span>
          {r.shared && <SharedBadge onClick={switchToSharedOrg} />}
        </span>
      ),
      sortValue: (r) => r.name,
      filterValue: (r) => r.name,
    },
    {
      header: 'URL',
      accessor: (r) => <span className="text-sm text-muted-foreground">{r.url}</span>,
      sortValue: (r) => r.url,
      filterValue: (r) => r.url,
    },
    {
      header: 'Branch',
      accessor: (r) => r.branch,
      sortValue: (r) => r.branch,
      filterValue: (r) => r.branch,
    },
    {
      header: 'Last Connected',
      accessor: (r) => formatDateWithOffset(r.last_connected_at),
      sortValue: (r) => r.last_connected_at || '',
      filterValue: (r) => r.last_connected_at || '',
    },
    {
      header: 'Actions',
      accessor: (r) => (
        <div className="flex items-center gap-2">
          {!r.shared && (
            <Button
              size="sm"
              variant="ghost"
              onClick={(e) => {
                e.stopPropagation();
                navigate(`/git-repositories/${r.id}/edit`);
              }}
            >
              <Pencil className="mr-2 h-4 w-4" />
              Edit
            </Button>
          )}
          <Button
            size="sm"
            variant="ghost"
            onClick={(e) => {
              e.stopPropagation();
              navigate(`/git-repositories/${r.id}/browse`);
            }}
          >
            Browse
          </Button>
          {!r.shared && (
            <Button
              size="sm"
              variant="ghost"
              className="text-destructive hover:text-destructive"
              onClick={(e) => {
                e.stopPropagation();
                setDeleteConfirmId(r.id);
              }}
              disabled={deleting === r.id}
            >
              <Trash2 className="mr-2 h-4 w-4" />
              Delete
            </Button>
          )}
        </div>
      ),
      className: 'w-[280px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div>
      <PageHeader title="Git Repositories">
        <div className="flex items-center gap-4">
          <PermissionButton
            requires={{ method: 'POST', path: '/git-repositories' }}
            onClick={() => navigate('/git-repositories/new')}
          >
            + Add Repository
          </PermissionButton>
        </div>
      </PageHeader>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {repos.length === 0 && !error ? (
            <EmptyState
              title="No Git repositories"
              description="Add a repository to browse files and use flows from Git."
            />
          ) : repos.length > 0 ? (
            <DataTable
              columns={columns}
              data={repos}
              keyAccessor="id"
              onRowClick={(r) => navigate(`/git-repositories/${r.id}`)}
            />
          ) : null}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={deleteConfirmId !== null}
        onOpenChange={(open) => !open && setDeleteConfirmId(null)}
        title="Delete Repository"
        description={`Are you sure you want to delete this repository?`}
        confirmLabel="Delete"
        onConfirm={() => handleDelete(deleteConfirmId!)}
        loading={deleting === deleteConfirmId}
        variant="destructive"
      />
    </div>
  );
}
