// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ScheduleDetail Page - Shows detailed view of a schedule
 */
import { formatInputValue } from '@/lib/maintenanceWindow';
import { useMemo, useState } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import cronstrue from 'cronstrue';
import {
  AlertTriangle,
  ArrowLeft,
  Play,
  Pause,
  Trash2,
  Calendar,
  Clock,
  RefreshCw,
  Pencil,
  Copy,
} from 'lucide-react';
import {
  useSchedule,
  useDeleteSchedule,
  useTriggerSchedule,
  useUpdateSchedule,
  useDevicesByIds,
} from '@/lib/queries';
import type { Device } from '@/api/contract';
import { StatusBadge } from '../components/StatusBadge';
import { PageHeader } from '../layout/PageHeader';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { formatDateWithOffset } from '@/lib/formatters';
import { getDeviceDisplayLabel, getShortDeviceIdLabel } from '@/lib/deviceLabels';

function formatInterval(seconds: number | null): string {
  if (!seconds) return '-';
  if (seconds < 60) return `${seconds} seconds`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} minutes`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} hours`;
  return `${Math.floor(seconds / 86400)} days`;
}

function getStatusVariant(
  status: string,
): 'success' | 'active' | 'inactive' | 'completed' | 'default' {
  if (status === 'active') return 'active';
  if (status === 'disabled') return 'inactive';
  if (status === 'completed') return 'completed';
  return 'default';
}

function normalizeRelatedTargets(value: unknown): Record<string, string[]> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};

  return Object.entries(value).reduce<Record<string, string[]>>((targets, [role, deviceIds]) => {
    if (!Array.isArray(deviceIds)) return targets;

    const ids = deviceIds.filter(
      (deviceId): deviceId is string => typeof deviceId === 'string' && deviceId.length > 0,
    );
    if (ids.length > 0) {
      targets[role] = ids;
    }
    return targets;
  }, {});
}

function targetDeviceLabel(
  deviceId: string,
  device: Device | undefined,
  isLoading: boolean,
): string {
  if (device) return getDeviceDisplayLabel(device);
  if (isLoading) return 'Resolving device...';
  return getShortDeviceIdLabel(deviceId, { withEllipsis: true });
}

function CronExpressionDisplay({ expression }: { expression: string }) {
  const explanation = useMemo(() => {
    try {
      return cronstrue.toString(expression, { use24HourTimeFormat: true });
    } catch {
      return null;
    }
  }, [expression]);

  return (
    <div>
      <p className="text-xs text-muted-foreground">Cron Expression (UTC)</p>
      <p className="font-mono text-sm">{expression}</p>
      {explanation && <p className="text-xs text-muted-foreground mt-1">{explanation}</p>}
    </div>
  );
}

export default function ScheduleDetail() {
  const { scheduleId } = useParams<{ scheduleId: string }>();
  const navigate = useNavigate();
  const { data: schedule, isLoading, error } = useSchedule(scheduleId || '');
  const deleteSchedule = useDeleteSchedule();
  const triggerSchedule = useTriggerSchedule({
    onSuccess: (runId) => navigate(`/runs/${runId}`),
  });
  const updateSchedule = useUpdateSchedule();

  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [showRunNowDialog, setShowRunNowDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const relatedTargets = useMemo(
    () => normalizeRelatedTargets(schedule?.related_targets_json),
    [schedule?.related_targets_json],
  );
  const targetDeviceIds = useMemo(
    () => Array.from(new Set(Object.values(relatedTargets).flat())),
    [relatedTargets],
  );
  const targetDeviceQueries = useDevicesByIds(targetDeviceIds, targetDeviceIds.length > 0);
  const targetDevicesById = new Map<string, Device>();
  const loadingTargetDeviceIds = new Set<string>();
  targetDeviceQueries.forEach((query, index) => {
    const deviceId = targetDeviceIds[index];
    if (!deviceId) return;
    if (query.data) {
      targetDevicesById.set(deviceId, query.data);
    } else if (query.isLoading || query.isFetching) {
      loadingTargetDeviceIds.add(deviceId);
    }
  });

  const handleDelete = async () => {
    if (!scheduleId) return;
    try {
      setActionError(null);
      await deleteSchedule.mutateAsync(scheduleId);
      navigate('/schedules');
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to delete schedule');
    }
  };

  const handleDeleteDialogChange = (open: boolean) => {
    setShowDeleteDialog(open);
    setActionError(null);
  };

  const handleToggleStatus = async () => {
    if (!schedule || !scheduleId) return;
    const newEnabled = schedule.status !== 'active';
    await updateSchedule.mutateAsync({
      id: scheduleId,
      payload: { enabled: newEnabled },
    });
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !schedule) {
    return (
      <div className="space-y-4">
        <Link to="/schedules" className="inline-flex items-center gap-1 text-sm text-accent">
          <ArrowLeft className="h-3 w-3" />
          Back to Schedules
        </Link>
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'Schedule not found'}
        </div>
      </div>
    );
  }

  const params = schedule.params_json as Record<string, unknown> | null;

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Schedule"
        itemName={schedule.name}
        backTo={{ label: 'Schedules', to: '/schedules' }}
      >
        <div className="flex items-center gap-2">
          {!schedule.shared && (
            <PermissionButton
              variant="outline"
              requires={{ method: 'PATCH', path: '/schedules/{schedule_id}' }}
              onClick={() => navigate(`/schedules/${schedule.id}/edit`)}
              className="gap-2"
            >
              <Pencil className="h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          <PermissionButton
            variant="outline"
            requires={{ method: 'POST', path: '/schedules' }}
            onClick={() => navigate(`/schedules/${schedule.id}/duplicate`)}
            className="gap-2"
          >
            <Copy className="h-4 w-4" />
            Duplicate
          </PermissionButton>
          {!schedule.shared && (
            <PermissionButton
              variant="outline"
              requires={{ method: 'POST', path: '/schedules/{schedule_id}/run' }}
              onClick={() => setShowRunNowDialog(true)}
              disabled={schedule.status !== 'active' || triggerSchedule.isPending}
              className="gap-2"
            >
              <Play className="h-4 w-4" />
              Run Now
            </PermissionButton>
          )}
          {!schedule.shared && (
            <PermissionButton
              variant="outline"
              requires={{ method: 'PATCH', path: '/schedules/{schedule_id}' }}
              onClick={handleToggleStatus}
              disabled={updateSchedule.isPending}
              className="gap-2"
            >
              {schedule.status === 'active' ? (
                <>
                  <Pause className="h-4 w-4" /> Disable
                </>
              ) : (
                <>
                  <RefreshCw className="h-4 w-4" /> Enable
                </>
              )}
            </PermissionButton>
          )}
          {!schedule.shared && (
            <PermissionButton
              variant="destructive"
              requires={{ method: 'DELETE', path: '/schedules/{schedule_id}' }}
              onClick={() => handleDeleteDialogChange(true)}
              className="gap-2"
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

      {/* The last automated trigger produced no run. Without this the schedule
          reads as healthy while silently never running. */}
      {schedule.last_error && (
        <div
          role="alert"
          data-testid="schedule-last-error"
          className="flex items-start gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <div className="space-y-1">
            <p className="font-medium">
              Last trigger did not start a run
              {schedule.last_error_at ? ` (${formatDateWithOffset(schedule.last_error_at)})` : ''}
            </p>
            <p className="break-words">{schedule.last_error}</p>
            <p className="text-destructive/80">
              The next automatic attempt is shown under Next run. Fix the cause, then use Run Now to
              verify.
            </p>
          </div>
        </div>
      )}

      <div className="grid gap-6 md:grid-cols-2">
        {/* Schedule Info */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Calendar className="h-5 w-5" />
              Schedule Details
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid grid-cols-2 gap-4">
              <div>
                <p className="text-xs text-muted-foreground">Status</p>
                <StatusBadge status={getStatusVariant(schedule.status)} showDot>
                  {schedule.status}
                </StatusBadge>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Type</p>
                <p className="font-medium capitalize">{schedule.schedule_type.replace('_', ' ')}</p>
              </div>
            </div>

            <div>
              <p className="text-xs text-muted-foreground">Flow</p>
              {schedule.flow_id ? (
                <Link
                  to={`/flows/${schedule.flow_id}`}
                  className="font-medium text-primary hover:underline"
                >
                  {schedule.flow_name}
                  {schedule.flow_definition_version && (
                    <span className="ml-1 text-muted-foreground">
                      v{schedule.flow_definition_version}
                    </span>
                  )}
                </Link>
              ) : (
                <p className="font-medium">{schedule.flow_name}</p>
              )}
            </div>

            {schedule.schedule_type === 'one_time' && schedule.run_at && (
              <div>
                <p className="text-xs text-muted-foreground">Scheduled For (UTC)</p>
                <p className="font-medium">{formatDateWithOffset(schedule.run_at)}</p>
              </div>
            )}

            {schedule.schedule_type === 'recurring' && (
              <>
                {schedule.cron_expression && (
                  <CronExpressionDisplay expression={schedule.cron_expression} />
                )}
                {schedule.interval_seconds && (
                  <div>
                    <p className="text-xs text-muted-foreground">Interval</p>
                    <p className="font-medium">{formatInterval(schedule.interval_seconds)}</p>
                  </div>
                )}
              </>
            )}
          </CardContent>
        </Card>

        {/* Timing Info */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Clock className="h-5 w-5" />
              Timing
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Next Run</p>
              <p className="font-medium">{formatDateWithOffset(schedule.next_run_at)}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Last Run</p>
              <p className="font-medium">{formatDateWithOffset(schedule.last_run_at)}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p className="font-medium">{formatDateWithOffset(schedule.created_at)}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Updated</p>
              <p className="font-medium">{formatDateWithOffset(schedule.updated_at)}</p>
            </div>
          </CardContent>
        </Card>

        {/* Target Devices */}
        {relatedTargets && Object.keys(relatedTargets).length > 0 && (
          <Card>
            <CardHeader>
              <CardTitle>Target Devices</CardTitle>
            </CardHeader>
            <CardContent>
              <div className="space-y-3">
                {Object.entries(relatedTargets).map(([role, deviceIds]) => (
                  <div key={role}>
                    <p className="text-xs text-muted-foreground mb-1">{role}</p>
                    <div className="flex flex-wrap gap-1">
                      {deviceIds.map((id) => (
                        <span
                          key={id}
                          title={id}
                          className="inline-flex rounded bg-muted px-2 py-1 text-xs"
                        >
                          {targetDeviceLabel(
                            id,
                            targetDevicesById.get(id),
                            loadingTargetDeviceIds.has(id),
                          )}
                        </span>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </CardContent>
          </Card>
        )}

        {/* Parameters */}
        {params && Object.keys(params).length > 0 && (
          <Card>
            <CardHeader>
              <CardTitle>Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <div className="space-y-2">
                {Object.entries(params).map(([key, value]) => (
                  <div key={key} className="flex justify-between">
                    <span className="text-muted-foreground">{key}:</span>
                    <span className="font-mono text-sm">{formatInputValue(value)}</span>
                  </div>
                ))}
              </div>
            </CardContent>
          </Card>
        )}
      </div>

      {/* Delete Confirmation */}
      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={handleDeleteDialogChange}
        title="Delete Schedule"
        description={`Are you sure you want to delete the schedule "${schedule.name}"? This action cannot be undone.`}
        confirmLabel="Delete"
        onConfirm={handleDelete}
        variant="destructive"
      />

      {/* Run Now Confirmation */}
      <ConfirmDialog
        open={showRunNowDialog}
        onOpenChange={setShowRunNowDialog}
        title="Run Schedule Now"
        description={`This will immediately start a new run using the flow "${schedule.flow_name || 'Unknown'}". Continue?`}
        confirmLabel="Run Now"
        onConfirm={async () => {
          await triggerSchedule.mutateAsync(schedule.id);
        }}
      />
    </div>
  );
}
