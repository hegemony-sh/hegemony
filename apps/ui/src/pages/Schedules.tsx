// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Schedules - the schedule list, with upcoming runs and the deleted view.
 *
 * A schedule's next fire time is shown alongside its definition, because a
 * cron expression alone does not tell an operator whether they got it right.
 */

import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  AlertTriangle,
  CalendarClock,
  Copy,
  PauseCircle,
  Pencil,
  PlayCircle,
  Plus,
  Trash2,
} from 'lucide-react';

import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { RowActions, type RowAction } from '@/components/RowActions';
import { usePermissions } from '@/auth';
import { Badge } from '@/components/ui/badge';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent } from '@/components/ui/card';
import { PageHeader } from '@/layout/PageHeader';
import { TableTabs } from '@/components/TableTabsContainer';
import { DeletedTabActions } from '@/components/DeletedTabActions';
import { SharedBadge } from '@/lib/table-cells';
import { useSharedOrgSwitch } from '@/lib/useSharedOrgSwitch';
import { formatDateWithOffset, formatRelativeTime } from '@/lib/formatters';
import {
  useDeleteSchedule,
  useDeletedSchedules,
  useSchedules,
  useTriggerSchedule,
  useUpdateSchedule,
  useInvalidateQueries,
} from '@/lib/queries';
import { restoreSchedule, permanentDeleteSchedule } from '@/api/client';
import type { ScheduleListItem } from '@/api/contract';

const scheduleStatusVariant = (status: string) => {
  if (status === 'active') return 'default';
  if (status === 'completed') return 'secondary';
  return 'outline';
};

export default function Schedules({ embedded = false }: { embedded?: boolean }) {
  const switchToSharedOrg = useSharedOrgSwitch();
  const navigate = useNavigate();
  // can() fails open while the capabilities load; keep the row actions out
  // until the real answer is in. Changing a schedule is flow building
  // (editor); running one now is using it (operator).
  const { can, isLoading: permissionsLoading } = usePermissions();
  const allowed = (method: string, path: string) => !permissionsLoading && can(method, path);
  const canCreate = allowed('POST', '/schedules');
  const canEdit = allowed('PATCH', '/schedules/{schedule_id}');
  const canDelete = allowed('DELETE', '/schedules/{schedule_id}');
  const canRunNow = allowed('POST', '/schedules/{schedule_id}/run');
  const { data: schedules = [], isLoading, error } = useSchedules();
  const { data: deletedSchedules = [] } = useDeletedSchedules();
  const { invalidateSchedules } = useInvalidateQueries();

  const updateSchedule = useUpdateSchedule();
  const triggerSchedule = useTriggerSchedule({
    onSuccess: (runId) => navigate(`/runs/${runId}`),
  });
  const deleteSchedule = useDeleteSchedule();

  const [activeTab, setActiveTab] = useState<'upcoming' | 'all' | 'deleted'>('upcoming');
  const [runNowSchedule, setRunNowSchedule] = useState<ScheduleListItem | null>(null);
  const [softDeleteConfirmId, setSoftDeleteConfirmId] = useState<string | null>(null);
  const [permanentDeleteConfirmId, setPermanentDeleteConfirmId] = useState<string | null>(null);
  const [restoring, setRestoring] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const handleRestore = async (schedule: ScheduleListItem) => {
    setRestoring(schedule.id);
    setActionError(null);
    try {
      await restoreSchedule(schedule.id);
      invalidateSchedules();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to restore schedule');
    } finally {
      setRestoring(null);
    }
  };

  const handlePermanentDelete = async (schedule: ScheduleListItem) => {
    setDeleting(schedule.id);
    setActionError(null);
    try {
      await permanentDeleteSchedule(schedule.id);
      invalidateSchedules();
      setPermanentDeleteConfirmId(null);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to permanently delete schedule');
    } finally {
      setDeleting(null);
    }
  };

  const handleSoftDelete = async (scheduleId: string) => {
    setDeleting(scheduleId);
    setActionError(null);
    try {
      await deleteSchedule.mutateAsync(scheduleId);
      setSoftDeleteConfirmId(null);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to delete schedule');
    } finally {
      setDeleting(null);
    }
  };

  const upcomingSchedules = schedules.filter((schedule) => schedule.status === 'active');

  const scheduleRowActions = (row: ScheduleListItem): RowAction[] => {
    const duplicate: RowAction = {
      label: 'Duplicate',
      icon: <Copy className="h-4 w-4" />,
      onClick: () => navigate(`/schedules/${row.id}/duplicate`),
    };
    // Shared-org schedules are view-only here; duplicating forks the cadence
    // into this org (runs execute as it).
    if (row.shared) return canCreate ? [duplicate] : [];
    const actions: RowAction[] = [];
    if (canEdit) {
      actions.push({
        label: 'Edit',
        icon: <Pencil className="h-4 w-4" />,
        onClick: () => navigate(`/schedules/${row.id}/edit`),
      });
    }
    if (canCreate) actions.push(duplicate);
    if (canRunNow) {
      actions.push({
        label: 'Run now',
        icon: <PlayCircle className="h-4 w-4" />,
        onClick: () => setRunNowSchedule(row),
        disabled: row.status !== 'active' || triggerSchedule.isPending,
      });
    }
    if (canEdit) {
      actions.push({
        label: row.status === 'active' ? 'Pause' : 'Resume',
        icon:
          row.status === 'active' ? (
            <PauseCircle className="h-4 w-4" />
          ) : (
            <PlayCircle className="h-4 w-4" />
          ),
        onClick: () =>
          updateSchedule.mutate({
            id: row.id,
            payload: { enabled: row.status !== 'active' },
          }),
        disabled: updateSchedule.isPending || row.status === 'completed',
      });
    }
    if (canDelete) {
      actions.push({
        label: 'Delete',
        icon: <Trash2 className="h-4 w-4" />,
        onClick: () => setSoftDeleteConfirmId(row.id),
        variant: 'destructive',
        disabled: deleteSchedule.isPending,
      });
    }
    return actions;
  };

  const columns: Column<ScheduleListItem>[] = [
    {
      header: 'Name',
      accessor: (row) => (
        <div className="flex items-center gap-2">
          <span
            className={
              row.deleted_at ? 'font-medium text-muted-foreground line-through' : 'font-medium'
            }
          >
            {row.name}
          </span>
          {row.shared && <SharedBadge onClick={switchToSharedOrg} />}
          {row.deleted_at && (
            <span className="text-xs px-1.5 py-0.5 bg-destructive/10 text-destructive rounded">
              Deleted
            </span>
          )}
        </div>
      ),
      className: 'font-medium',
      sortValue: (row) => row.name,
      filterValue: (row) => row.name,
    },
    {
      header: 'Type',
      accessor: (row) => (row.schedule_type === 'one_time' ? 'One-time' : 'Recurring'),
      sortValue: (row) => row.schedule_type,
      filterValue: (row) => (row.schedule_type === 'one_time' ? 'One-time' : 'Recurring'),
      filterType: 'select',
    },
    {
      header: 'Schedule',
      accessor: (row) => {
        if (row.schedule_type === 'one_time') {
          return row.run_at ? formatDateWithOffset(row.run_at) : '-';
        }
        if (row.cron_expression) return `Cron (UTC): ${row.cron_expression}`;
        if (row.interval_seconds) return `Every ${row.interval_seconds}s`;
        return '-';
      },
      sortValue: (row) =>
        row.schedule_type === 'one_time'
          ? row.run_at || ''
          : row.cron_expression || row.interval_seconds || '',
      filterValue: (row) =>
        row.schedule_type === 'one_time'
          ? row.run_at || ''
          : row.cron_expression || String(row.interval_seconds || ''),
    },
    {
      header: 'Next run',
      accessor: (row) => {
        if (!row.next_run_at) return '-';
        const relative = formatRelativeTime(row.next_run_at);
        return (
          <div className="flex flex-col">
            <span>{formatDateWithOffset(row.next_run_at)}</span>
            <span className="text-xs text-muted-foreground">{relative}</span>
          </div>
        );
      },
      sortValue: (row) => row.next_run_at || '',
      filterValue: (row) => row.next_run_at || '',
    },
    {
      header: 'Status',
      accessor: (row) => (
        <div className="flex items-center gap-2">
          <Badge variant={scheduleStatusVariant(row.status)} className="capitalize">
            {row.status}
          </Badge>
          {/* An active schedule whose last trigger was refused never runs;
              say so here rather than only on the detail page. The reason is
              carried as visually hidden text as well as a tooltip: a title
              attribute needs a pointer, and screen readers do not announce it
              reliably on a plain span. */}
          {row.last_error && (
            <span
              className="flex items-center gap-1 text-xs text-destructive"
              title={row.last_error}
              data-testid="schedule-last-error-badge"
            >
              <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
              Trigger failed
              <span className="sr-only">: {row.last_error}</span>
            </span>
          )}
        </div>
      ),
      sortValue: (row) => row.status,
      filterValue: (row) => row.status,
      filterType: 'select',
    },
    {
      id: 'actions',
      header: '',
      accessor: (row) => <RowActions actions={scheduleRowActions(row)} />,
      sortable: false,
      filterable: false,
    },
  ];

  const deletedColumns: Column<ScheduleListItem>[] = [
    {
      header: 'Name',
      accessor: (row) => (
        <div className="flex items-center gap-2">
          <span className="font-medium text-muted-foreground line-through">{row.name}</span>
          <span className="text-xs px-1.5 py-0.5 bg-destructive/10 text-destructive rounded">
            Deleted
          </span>
        </div>
      ),
      sortValue: (row) => row.name,
      filterValue: (row) => row.name,
    },
    {
      header: 'Type',
      accessor: (row) => (
        <span className="text-muted-foreground">
          {row.schedule_type === 'one_time' ? 'One-time' : 'Recurring'}
        </span>
      ),
      sortValue: (row) => row.schedule_type,
      filterValue: (row) => (row.schedule_type === 'one_time' ? 'One-time' : 'Recurring'),
      filterType: 'select',
    },
    {
      header: 'Flow',
      accessor: (row) => <span className="text-muted-foreground">{row.flow_name}</span>,
      sortValue: (row) => row.flow_name,
      filterValue: (row) => row.flow_name,
      filterType: 'select',
    },
    {
      header: 'Deleted At',
      accessor: (row) => (
        <span className="text-muted-foreground">
          {row.deleted_at ? formatDateWithOffset(row.deleted_at) : '-'}
        </span>
      ),
      sortValue: (row) => row.deleted_at || '',
      filterValue: (row) => row.deleted_at || '',
    },
    {
      id: 'actions',
      header: '',
      accessor: (row) => (
        <DeletedTabActions
          onRestore={(e) => {
            e.stopPropagation();
            handleRestore(row);
          }}
          onDelete={(e) => {
            e.stopPropagation();
            setPermanentDeleteConfirmId(row.id);
          }}
          isRestoring={restoring === row.id}
          isDeleting={deleting === row.id}
          restoreTooltip="Restore schedule"
          deleteTooltip="Permanently delete"
        />
      ),
      sortable: false,
      filterable: false,
      className: 'w-[100px]',
    },
  ];

  const headerControls = (
    <div className="flex items-center gap-4">
      <TableTabs
        tabs={[
          { label: 'Upcoming', value: 'upcoming', count: upcomingSchedules.length },
          { label: 'All schedules', value: 'all', count: schedules.length },
          { label: 'Deleted', value: 'deleted', count: deletedSchedules.length },
        ]}
        activeTab={activeTab}
        onTabChange={(v) => setActiveTab(v as 'upcoming' | 'all' | 'deleted')}
      />
      <PermissionButton
        requires={{ method: 'POST', path: '/schedules' }}
        onClick={() => navigate('/schedules/new')}
        className="gap-2"
      >
        <Plus className="h-4 w-4" /> New Schedule
      </PermissionButton>
    </div>
  );

  return (
    <div className="space-y-6">
      {embedded ? (
        <div className="flex items-center justify-between gap-4">{headerControls}</div>
      ) : (
        <PageHeader title="Schedules">{headerControls}</PageHeader>
      )}

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'Failed to load schedules'}
        </div>
      )}

      {actionError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {actionError}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {activeTab === 'upcoming' && (
            <>
              {isLoading ? (
                <div className="flex justify-center py-8">
                  <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
                </div>
              ) : upcomingSchedules.length === 0 ? (
                <EmptyState
                  icon={<CalendarClock className="h-12 w-12" />}
                  title="No upcoming schedules"
                  description="Create a schedule to automate one-time or recurring workflow runs."
                />
              ) : (
                <DataTable
                  columns={columns}
                  data={upcomingSchedules}
                  keyAccessor="id"
                  emptyMessage="No upcoming schedules."
                  onRowClick={(schedule) => navigate(`/schedules/${schedule.id}`)}
                />
              )}
            </>
          )}
          {activeTab === 'all' && (
            <DataTable
              columns={columns}
              data={schedules}
              keyAccessor="id"
              emptyMessage="No schedules have been created yet."
              onRowClick={(schedule) => navigate(`/schedules/${schedule.id}`)}
            />
          )}
          {activeTab === 'deleted' && (
            <>
              {deletedSchedules.length === 0 ? (
                <EmptyState
                  icon={<CalendarClock className="h-12 w-12" />}
                  title="No deleted schedules"
                  description="Deleted schedules will appear here."
                />
              ) : (
                <DataTable
                  columns={deletedColumns}
                  data={deletedSchedules}
                  keyAccessor="id"
                  emptyMessage="No deleted schedules."
                />
              )}
            </>
          )}
        </CardContent>
      </Card>

      {/* Run Now Confirmation */}
      <ConfirmDialog
        open={!!runNowSchedule}
        onOpenChange={(open) => !open && setRunNowSchedule(null)}
        title="Run Schedule Now"
        description={`This will immediately start a new run using the flow "${runNowSchedule?.flow_name || 'Unknown'}". Continue?`}
        confirmLabel="Run Now"
        onConfirm={async () => {
          if (runNowSchedule) await triggerSchedule.mutateAsync(runNowSchedule.id);
        }}
      />

      {/* Delete Confirmation */}
      <ConfirmDialog
        open={!!softDeleteConfirmId}
        onOpenChange={(open) => !open && setSoftDeleteConfirmId(null)}
        title="Delete Schedule"
        description={`Are you sure you want to delete the schedule "${schedules.find((s) => s.id === softDeleteConfirmId)?.name || 'this schedule'}"? It will be moved to the Deleted tab and can be restored later.`}
        confirmLabel="Delete"
        onConfirm={async () => {
          if (softDeleteConfirmId) await handleSoftDelete(softDeleteConfirmId);
        }}
        loading={deleting === softDeleteConfirmId}
        variant="destructive"
      />

      {/* Permanent Delete Confirmation */}
      <ConfirmDialog
        open={!!permanentDeleteConfirmId}
        onOpenChange={(open) => !open && setPermanentDeleteConfirmId(null)}
        title="Permanently Delete Schedule"
        description={`Are you sure you want to permanently delete the schedule "${deletedSchedules.find((s) => s.id === permanentDeleteConfirmId)?.name || 'this schedule'}"? This action cannot be undone.`}
        confirmLabel="Permanently Delete"
        onConfirm={async () => {
          if (permanentDeleteConfirmId) {
            const schedule = deletedSchedules.find((s) => s.id === permanentDeleteConfirmId);
            if (schedule) await handlePermanentDelete(schedule);
          }
        }}
        loading={deleting === permanentDeleteConfirmId}
        variant="destructive"
      />
    </div>
  );
}
