// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GitProfilesPanel - the platform sync profiles list inside Configuration
 * Exchange.
 *
 * A profile binds a Git repository, a branch and path, and a resource scope,
 * and exports the platform's configuration there. Deleting one is confirmed
 * explicitly because a profile is what keeps an environment's configuration
 * backed up in Git.
 */

import { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { AlertTriangle, GitBranch, LoaderCircle, Pencil, Plus, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import { useAuth } from '@/auth';
import type { PlatformSyncProfileListItem, PlatformSyncRunStatus } from '@/api/contract';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { StatusBadge } from '@/components/StatusBadge';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { useDeletePlatformSyncProfile, usePlatformSyncProfiles } from '@/lib/queries';
import { formatDateWithOffset } from '@/lib/formatters';

function runStatusBadge(status: PlatformSyncRunStatus | null) {
  if (!status) {
    return <StatusBadge status="default">Never run</StatusBadge>;
  }

  const mapped: Record<PlatformSyncRunStatus, 'running' | 'success' | 'failed' | 'paused'> = {
    running: 'running',
    success: 'success',
    noop: 'success',
    failed: 'failed',
    conflict: 'paused',
    blocked: 'paused',
  };
  return <StatusBadge status={mapped[status]}>{status}</StatusBadge>;
}

function profileColumns(
  onEdit: (profileId: string) => void,
  onDelete: (profileId: string) => void,
): Column<PlatformSyncProfileListItem>[] {
  return [
    {
      id: 'name',
      header: 'Name',
      accessor: (profile) => (
        <div className={profile.enabled ? undefined : 'opacity-60'}>
          <div className="flex items-center gap-2">
            <span className="font-medium text-foreground">{profile.name}</span>
            {!profile.enabled ? <StatusBadge status="default">Disabled</StatusBadge> : null}
          </div>
          <div className="text-xs text-muted-foreground">
            {profile.branch}:{profile.base_path}
          </div>
        </div>
      ),
      sortValue: (profile) => profile.name,
      filterValue: (profile) => `${profile.name} ${profile.branch} ${profile.base_path}`,
    },
    {
      id: 'schedule',
      header: 'Schedule',
      accessor: (profile) =>
        profile.schedule_enabled ? `${profile.schedule_interval_seconds ?? '—'}s` : 'Disabled',
      sortValue: (profile) => (profile.schedule_enabled ? 1 : 0),
      filterValue: (profile) =>
        profile.schedule_enabled ? `${profile.schedule_interval_seconds ?? ''}` : 'disabled',
    },
    {
      id: 'last-run',
      header: 'Last run',
      accessor: (profile) => (
        <div className="space-y-1">
          <div className="text-xs text-muted-foreground">
            {formatDateWithOffset(profile.last_run_at)}
          </div>
          {runStatusBadge(profile.last_run_status)}
        </div>
      ),
      sortable: false,
      filterable: false,
    },
    {
      id: 'actions',
      header: 'Actions',
      accessor: (profile) => (
        <div className="flex items-center gap-2">
          <Button
            size="sm"
            variant="ghost"
            onClick={(event) => {
              event.stopPropagation();
              onEdit(profile.id);
            }}
          >
            <Pencil className="mr-2 h-4 w-4" />
            Edit
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="text-destructive hover:text-destructive"
            onClick={(event) => {
              event.stopPropagation();
              onDelete(profile.id);
            }}
          >
            <Trash2 className="mr-2 h-4 w-4" />
            Delete
          </Button>
        </div>
      ),
      sortable: false,
      filterable: false,
      className: 'w-[220px]',
    },
  ];
}

export function GitProfilesPanel() {
  const { hasRole } = useAuth();
  const navigate = useNavigate();
  const isAdmin = hasRole('admin');
  const profilesQuery = usePlatformSyncProfiles(isAdmin);
  const deleteProfileMutation = useDeletePlatformSyncProfile();
  const [deleteProfileId, setDeleteProfileId] = useState<string | null>(null);

  const profiles = useMemo(() => profilesQuery.data ?? [], [profilesQuery.data]);
  const profilePendingDelete = profiles.find((profile) => profile.id === deleteProfileId) ?? null;

  if (!isAdmin) {
    return (
      <PermissionDenied message="You do not have permission to manage Platform Git profiles." />
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h2 className="text-base font-semibold">Platform Git profiles</h2>
        <div className="flex items-center gap-2">
          <Button type="button" variant="outline" onClick={() => profilesQuery.refetch()}>
            Refresh
          </Button>
          <Button
            type="button"
            onClick={() => navigate('/settings/configuration-exchange/platform-git/new')}
          >
            <Plus className="mr-2 h-4 w-4" />
            New Profile
          </Button>
        </div>
      </div>

      <p className="text-sm text-muted-foreground">
        Each profile exports the platform&apos;s configuration to a Git repository, on demand or on
        a schedule. Git never changes the platform: to load configuration, use the
        Platform&lt;&gt;YAML tab. Select a profile row to export it and see its run history.
      </p>

      {profilesQuery.isLoading ? (
        <div className="flex items-center justify-center py-16 text-muted-foreground">
          <LoaderCircle className="mr-2 h-4 w-4 animate-spin" />
          Loading platform sync profiles…
        </div>
      ) : profilesQuery.isError ? (
        <Card>
          <CardContent className="py-8 text-center">
            <AlertTriangle className="mx-auto mb-3 h-8 w-8 text-destructive" />
            <p className="text-sm text-destructive">
              {profilesQuery.error instanceof Error
                ? profilesQuery.error.message
                : 'Failed to load platform sync profiles'}
            </p>
            <Button className="mt-3" variant="outline" onClick={() => profilesQuery.refetch()}>
              Retry
            </Button>
          </CardContent>
        </Card>
      ) : profiles.length === 0 ? (
        <Card>
          <CardContent>
            <EmptyState
              icon={<GitBranch className="h-12 w-12" />}
              title="No platform sync profiles"
              description="Create your first profile to export the platform's configuration to Git."
              action={
                <Button
                  onClick={() => navigate('/settings/configuration-exchange/platform-git/new')}
                >
                  Create Profile
                </Button>
              }
            />
          </CardContent>
        </Card>
      ) : (
        <Card>
          <CardContent className="pt-6">
            <DataTable
              columns={profileColumns(
                (profileId) =>
                  navigate(`/settings/configuration-exchange/platform-git/${profileId}/edit`),
                (profileId) => setDeleteProfileId(profileId),
              )}
              data={profiles}
              keyAccessor="id"
              onRowClick={(profile) =>
                navigate(`/settings/configuration-exchange/platform-git/${profile.id}`)
              }
            />
          </CardContent>
        </Card>
      )}

      <ConfirmDialog
        open={Boolean(deleteProfileId)}
        onOpenChange={(open) => {
          if (!open) setDeleteProfileId(null);
        }}
        title="Delete Platform Git Profile"
        description={`Delete profile "${profilePendingDelete?.name ?? 'this profile'}"? Historical runs remain for audit, but scheduled/manual operations stop.`}
        confirmLabel="Delete"
        variant="destructive"
        loading={deleteProfileMutation.isPending}
        onConfirm={async () => {
          if (!deleteProfileId) return;
          try {
            await deleteProfileMutation.mutateAsync(deleteProfileId);
            toast.success('Platform sync profile deleted');
            setDeleteProfileId(null);
          } catch (deleteError) {
            toast.error(
              deleteError instanceof Error
                ? deleteError.message
                : 'Failed to delete platform sync profile',
            );
          }
        }}
      />
    </div>
  );
}
