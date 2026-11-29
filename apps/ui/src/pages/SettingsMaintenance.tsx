// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsMaintenance — read-only admin health page for internal maintenance jobs.
 */
import { Activity, AlertTriangle, LoaderCircle, RefreshCw } from 'lucide-react';

import type { MaintenanceJobHealth, MaintenanceJobRead } from '@/api/contract';
import { DataTable, type Column } from '@/components/DataTable';
import { StatusBadge } from '@/components/StatusBadge';
import { EmptyState } from '@/components/EmptyState';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { useAuth } from '@/auth';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset, formatDuration } from '@/lib/formatters';
import { useMaintenanceJobs } from '@/lib/queries';

const healthLabels: Record<MaintenanceJobHealth, string> = {
  healthy: 'Healthy',
  failed: 'Failed',
  overdue: 'Overdue',
  running: 'Running',
  stale_running: 'Stale running',
  disabled: 'Disabled',
  never_run: 'Never run',
};

const healthBadgeStatus: Record<
  MaintenanceJobHealth,
  'success' | 'failed' | 'paused' | 'running' | 'maintenance' | 'default'
> = {
  healthy: 'success',
  failed: 'failed',
  overdue: 'paused',
  running: 'running',
  stale_running: 'failed',
  disabled: 'default',
  never_run: 'maintenance',
};

function HealthBadge({ health }: { health: MaintenanceJobHealth }) {
  return (
    <StatusBadge status={healthBadgeStatus[health]} showDot>
      {healthLabels[health]}
    </StatusBadge>
  );
}

function formatName(name: string): string {
  return name
    .split('_')
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}

function formatJsonValue(value: unknown): string {
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (value === null) return 'null';
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function formatNotes(notes: MaintenanceJobRead['notes']): string {
  if (!notes || typeof notes !== 'object') return '—';
  const entries = Object.entries(notes);
  if (entries.length === 0) return '—';
  return entries.map(([key, value]) => `${key}: ${formatJsonValue(value)}`).join(', ');
}

function formatNextRun(job: MaintenanceJobRead): string {
  if (!job.enabled) return 'Disabled';
  if (job.health === 'running') return 'Running now';
  if (!job.next_run_at) return 'Not scheduled yet';
  return formatDateWithOffset(job.next_run_at);
}

function formatNullableNumber(value: number | null | undefined): string {
  return value == null ? '—' : String(value);
}

function formatNullableDurationMs(value: number | null | undefined): string {
  return value == null ? '—' : formatDuration(value / 1000);
}

function SummaryCard({
  title,
  value,
  description,
}: {
  title: string;
  value: number;
  description: string;
}) {
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-sm font-medium text-muted-foreground">{title}</CardTitle>
      </CardHeader>
      <CardContent>
        <div className="text-2xl font-semibold text-foreground">{value}</div>
        <p className="mt-1 text-xs text-muted-foreground">{description}</p>
      </CardContent>
    </Card>
  );
}

const maintenanceJobColumns: Column<MaintenanceJobRead>[] = [
  {
    id: 'job',
    header: 'Job',
    accessor: (job) => (
      <div className="min-w-56">
        <div className="font-medium text-foreground">{formatName(job.name)}</div>
        <div className="font-mono text-xs text-muted-foreground">{job.name}</div>
        <p className="mt-1 max-w-80 text-xs text-muted-foreground">{job.description}</p>
      </div>
    ),
    sortable: false,
    filterable: false,
  },
  {
    id: 'health',
    header: 'Health',
    accessor: (job) => (
      <div className="space-y-1">
        <HealthBadge health={job.health} />
        <div className="text-xs text-muted-foreground">
          {job.enabled ? `${job.interval_seconds}s interval` : 'Disabled'}
        </div>
      </div>
    ),
    sortable: false,
    filterable: false,
  },
  {
    id: 'last-run',
    header: 'Last run',
    accessor: (job) => (
      <div className="min-w-48 text-sm">
        <div>{formatDateWithOffset(job.last_finished_at)}</div>
        <div className="text-xs text-muted-foreground">{job.last_status ?? 'No completed run'}</div>
      </div>
    ),
    sortable: false,
    filterable: false,
  },
  {
    id: 'next-run',
    header: 'Next run',
    accessor: (job) => <span className="min-w-48 text-sm">{formatNextRun(job)}</span>,
    sortable: false,
    filterable: false,
  },
  {
    id: 'work',
    header: 'Work',
    accessor: (job) => (
      <div className="text-sm">
        <div>Scanned: {formatNullableNumber(job.last_scanned)}</div>
        <div className="text-muted-foreground">
          Affected: {formatNullableNumber(job.last_affected)}
        </div>
      </div>
    ),
    sortable: false,
    filterable: false,
  },
  {
    id: 'duration',
    header: 'Duration',
    accessor: (job) => (
      <span className="font-mono text-xs">{formatNullableDurationMs(job.last_duration_ms)}</span>
    ),
    sortable: false,
    filterable: false,
  },
  {
    id: 'diagnostics',
    header: 'Diagnostics',
    accessor: (job) => (
      <div className="max-w-80 text-sm">
        {job.last_error ? (
          <span className="text-destructive">{job.last_error}</span>
        ) : (
          <span className="text-muted-foreground">{formatNotes(job.notes)}</span>
        )}
      </div>
    ),
    sortable: false,
    filterable: false,
  },
];

export default function SettingsMaintenance() {
  const { hasRole } = useAuth();
  const { data, isLoading, isError, error, refetch, isFetching } = useMaintenanceJobs(
    hasRole('admin'),
  );

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Maintenance Jobs." />;
  }

  const jobs = data?.jobs ?? [];
  const attentionCount = jobs.filter((job) =>
    ['failed', 'overdue', 'stale_running'].includes(job.health),
  ).length;
  const runningCount = jobs.filter((job) => job.health === 'running').length;
  const disabledCount = jobs.filter((job) => !job.enabled).length;

  return (
    <div>
      <PageHeader title="Maintenance Jobs" backTo={{ label: 'Settings', to: '/settings' }}>
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => refetch()}
          disabled={isFetching}
        >
          <RefreshCw className={isFetching ? 'animate-spin' : ''} />
          Refresh
        </Button>
      </PageHeader>

      <p className="mb-4 text-sm text-muted-foreground">
        Read-only operational view of scheduler-driven maintenance jobs. This page never triggers
        jobs directly; the scheduler continues to call the internal tick endpoint.
      </p>

      {isLoading ? (
        <div className="flex items-center justify-center py-12 text-muted-foreground">
          <LoaderCircle className="mr-2 h-4 w-4 animate-spin" />
          Loading maintenance jobs…
        </div>
      ) : isError ? (
        <Card>
          <CardContent className="py-8 text-center">
            <AlertTriangle className="mx-auto mb-3 h-8 w-8 text-destructive" />
            <p className="text-sm text-destructive">
              {error instanceof Error ? error.message : 'Failed to load maintenance jobs'}
            </p>
            <Button
              type="button"
              variant="link"
              size="sm"
              onClick={() => refetch()}
              className="mt-3 h-auto p-0 text-sm"
            >
              Retry
            </Button>
          </CardContent>
        </Card>
      ) : jobs.length === 0 ? (
        <Card>
          <CardContent>
            <EmptyState
              icon={<Activity className="h-12 w-12" />}
              title="No maintenance jobs registered"
              description="The API did not report any registered maintenance jobs. Check the API configuration if this looks unexpected."
            />
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-6">
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <SummaryCard
              title="Registered"
              value={jobs.length}
              description={`${jobs.length - disabledCount} enabled`}
            />
            <SummaryCard
              title="Needs attention"
              value={attentionCount}
              description="Failed, overdue, or stale-running jobs"
            />
            <SummaryCard
              title="Running"
              value={runningCount}
              description="Currently leased by an API worker"
            />
            <SummaryCard
              title="Disabled"
              value={disabledCount}
              description="Configured with maintenance disabled or interval 0"
            />
          </div>

          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-base">
                <Activity className="h-4 w-4 text-muted-foreground" />
                Job health
                {isFetching && (
                  <LoaderCircle className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
                )}
              </CardTitle>
            </CardHeader>
            <CardContent>
              <DataTable
                columns={maintenanceJobColumns}
                data={jobs}
                keyAccessor="name"
                emptyMessage="No maintenance jobs registered."
              />
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  );
}
