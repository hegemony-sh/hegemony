// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * PlatformGitProfileDetailPage - one sync profile's configuration, export
 * action, and run history.
 *
 * A profile only exports the platform's configuration to Git; nothing here
 * reads Git back into the platform. Runs recorded as plan or apply come from
 * before that, and stay listed as the profile's history.
 */

import { useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { AlertTriangle, Copy, LoaderCircle, Pencil, RefreshCw, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import { useAuth } from '@/auth';
import type { PlatformSyncRunListItem, PlatformSyncRunStatus } from '@/api/contract';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { StatusBadge } from '@/components/StatusBadge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';
import {
  useDeletePlatformSyncProfile,
  usePlatformSyncExport,
  usePlatformSyncProfile,
  usePlatformSyncProfileRuns,
} from '@/lib/queries';

async function copyToClipboard(value: string, label: string) {
  try {
    await navigator.clipboard.writeText(value);
    toast.success(`${label} copied`);
  } catch {
    toast.error(`Failed to copy ${label.toLowerCase()}`);
  }
}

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

function runColumns(): Column<PlatformSyncRunListItem>[] {
  return [
    {
      id: 'operation',
      header: 'Operation',
      accessor: (run) => (
        <div>
          <div className="font-medium">{run.operation}</div>
          <div className="text-xs text-muted-foreground">{run.trigger_source}</div>
        </div>
      ),
      sortValue: (run) => run.operation,
      filterValue: (run) => `${run.operation} ${run.trigger_source}`,
    },
    {
      id: 'status',
      header: 'Status',
      accessor: (run) => runStatusBadge(run.status),
      sortValue: (run) => run.status,
      filterValue: (run) => run.status,
      filterType: 'select',
    },
    {
      id: 'started',
      header: 'Started',
      accessor: (run) => formatDateWithOffset(run.started_at),
      sortValue: (run) => run.started_at,
      filterValue: (run) => run.started_at,
    },
    {
      id: 'finished',
      header: 'Finished',
      accessor: (run) => formatDateWithOffset(run.finished_at),
      sortValue: (run) => run.finished_at ?? '',
      filterValue: (run) => run.finished_at ?? '',
    },
  ];
}

export default function PlatformGitProfileDetailPage() {
  const { profileId } = useParams<{ profileId: string }>();
  const { hasRole } = useAuth();
  const navigate = useNavigate();
  const backToPath = '/settings/configuration-exchange?tab=git-profiles';

  const profileQuery = usePlatformSyncProfile(profileId ?? null, hasRole('admin'));
  const runsQuery = usePlatformSyncProfileRuns(profileId ?? null, hasRole('admin'));

  const exportMutation = usePlatformSyncExport();
  const deleteProfileMutation = useDeletePlatformSyncProfile();

  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);

  const handleRefresh = async () => {
    await Promise.all([profileQuery.refetch(), runsQuery.refetch()]);
  };

  const triggerExport = async () => {
    if (!profileId) return;

    try {
      const response = await exportMutation.mutateAsync(profileId);
      toast.success(response.message || 'Export completed');
      await handleRefresh();
    } catch (exportError) {
      toast.error(exportError instanceof Error ? exportError.message : 'Failed to export');
    }
  };

  if (!hasRole('admin')) {
    return (
      <PermissionDenied message="You do not have permission to manage Platform Git profiles." />
    );
  }

  if (profileQuery.isLoading) {
    return (
      <div className="flex h-64 items-center justify-center">
        <LoaderCircle className="mr-2 h-4 w-4 animate-spin" />
        Loading platform sync profile…
      </div>
    );
  }

  if (profileQuery.error || !profileQuery.data) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {profileQuery.error instanceof Error ? profileQuery.error.message : 'Profile not found'}
      </div>
    );
  }

  const profile = profileQuery.data;

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Platform Git Profile"
        itemName={profile.name}
        backTo={{ label: 'Configuration Exchange', to: backToPath }}
      >
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            onClick={() =>
              navigate(`/settings/configuration-exchange/platform-git/${profile.id}/edit`)
            }
          >
            <Pencil className="mr-2 h-4 w-4" />
            Edit
          </Button>
          <Button
            variant="outline"
            className="text-destructive hover:text-destructive"
            onClick={() => setDeleteDialogOpen(true)}
          >
            <Trash2 className="mr-2 h-4 w-4" />
            Delete
          </Button>
        </div>
      </PageHeader>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-sm font-medium">Profile configuration</CardTitle>
          </CardHeader>
          <CardContent className="space-y-2 text-sm">
            <div className="flex items-center gap-2">
              <span className="text-base font-semibold">{profile.name}</span>
              {!profile.enabled ? <StatusBadge status="default">Disabled</StatusBadge> : null}
            </div>
            <div className="text-xs text-muted-foreground">
              {profile.branch}:{profile.base_path}
            </div>
            <div>{runStatusBadge(profile.last_run_status)}</div>
            <div className="text-xs text-muted-foreground">
              Schedule:{' '}
              {profile.schedule_enabled
                ? `${profile.schedule_interval_seconds ?? '—'}s`
                : 'disabled'}
            </div>
            {profile.last_export_sha ? (
              <div className="flex items-center gap-2 text-xs text-muted-foreground">
                <span>Last export commit:</span>
                <span className="font-mono">{profile.last_export_sha.slice(0, 12)}</span>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  className="h-6 px-2"
                  onClick={() => copyToClipboard(profile.last_export_sha!, 'Commit ID')}
                  aria-label="Copy last export commit ID"
                >
                  <Copy className="h-3 w-3" />
                </Button>
              </div>
            ) : null}
            {profile.last_error ? (
              <p className="text-xs text-destructive">{profile.last_error}</p>
            ) : null}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-sm font-medium">Operations</CardTitle>
            <CardDescription>
              Export writes the platform&apos;s configuration to the branch and path above. Git
              never changes the platform.
            </CardDescription>
          </CardHeader>
          <CardContent className="flex flex-wrap gap-2">
            {!profile.enabled ? (
              <p className="w-full text-xs text-muted-foreground">
                This profile is disabled, so nothing exports. Turn it on under Edit.
              </p>
            ) : null}
            <Button
              onClick={triggerExport}
              disabled={exportMutation.isPending || !profile.enabled}
              title={profile.enabled ? undefined : 'Enable the profile to export'}
            >
              {exportMutation.isPending ? 'Exporting…' : 'Export'}
            </Button>
            <Button variant="outline" onClick={handleRefresh}>
              <RefreshCw className="mr-2 h-4 w-4" />
              Refresh
            </Button>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Run history</CardTitle>
        </CardHeader>
        <CardContent>
          {runsQuery.isLoading ? (
            <div className="flex items-center text-muted-foreground">
              <LoaderCircle className="mr-2 h-4 w-4 animate-spin" />
              Loading run history…
            </div>
          ) : (
            <DataTable
              columns={runColumns()}
              data={runsQuery.data ?? []}
              keyAccessor="id"
              emptyMessage="No sync runs for this profile yet."
            />
          )}
        </CardContent>
      </Card>

      {runsQuery.isError && (
        <Card className="border-destructive/30">
          <CardContent className="py-4 text-sm text-destructive">
            <div className="flex items-start gap-2">
              <AlertTriangle className="mt-0.5 h-4 w-4" />
              <div>
                Failed to load the run history.
                <Button
                  variant="link"
                  className="h-auto p-0 pl-1 text-destructive"
                  onClick={handleRefresh}
                >
                  Retry
                </Button>
              </div>
            </div>
          </CardContent>
        </Card>
      )}

      <ConfirmDialog
        open={deleteDialogOpen}
        onOpenChange={setDeleteDialogOpen}
        title="Delete Platform Git Profile"
        description="This removes the profile configuration. Historical runs remain for audit, but scheduled and manual exports stop."
        confirmLabel="Delete"
        variant="destructive"
        loading={deleteProfileMutation.isPending}
        onConfirm={async () => {
          if (!profileId) return;
          try {
            await deleteProfileMutation.mutateAsync(profileId);
            toast.success('Platform sync profile deleted');
            navigate(backToPath);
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
