// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Trigger side panel — live details and quick actions for a projected
 * trigger node. Identical in editable and read-only editors: triggers are
 * standalone entities, so everything here is capability-gated API calls and
 * deep links, never part of the flow definition.
 */
import { useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import {
  Ban,
  CalendarClock,
  Check,
  GitBranch,
  Copy,
  ExternalLink,
  MoreHorizontal,
  MousePointerClick,
  Pause,
  Pencil,
  Play,
  Webhook as WebhookIcon,
  X,
} from 'lucide-react';
import { toast } from 'sonner';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { PermissionButton } from '@/components/PermissionButton';
import { formatDateWithOffset, formatRelativeTime } from '@/lib/formatters';
import {
  useFlowVersionDefinition,
  useSetFlowManualRuns,
  useTriggerSchedule,
  useUpdateSchedule,
  useUpdateWebhook,
  useWebhook,
} from '@/lib/queries';
import { useCopyToClipboard } from '@/lib/useCopyToClipboard';
import type { Flow, ScheduleListItem, WebhookEndpointListItem } from '../../../api/contract';
import { ResizableSidePanel } from '../ResizableSidePanel';
import type {
  CallerStep,
  TriggerNodeData,
  TriggerOverflowEntry,
  TriggerSelection,
} from './projection';

interface TriggerPanelProps {
  selection: TriggerSelection;
  /** Data of the selected projected node (run-view provenance, overflow…). */
  trigger?: TriggerNodeData | null;
  overflow?: TriggerOverflowEntry[];
  flowId?: string;
  committedVersion: number | null;
  /** Flow triggers hidden on this surface because they pin other versions. */
  hiddenPinnedCount?: number;
  /** Whether the flow currently allows runs started by hand. */
  manualRunsEnabled?: boolean;
  /**
   * Show the Manual card's on/off control. Opt-in, and off by default, so a
   * surface that cannot supply a live `manualRunsEnabled` (the run view reads a
   * finished run, not the flow) never renders a mutating button against a value
   * it guessed.
   */
  canEditManualRuns?: boolean;
  /**
   * Projected triggers other than Manual. 0 means turning Manual off would
   * leave nothing able to start the flow; undefined means the caller does not
   * know, and the confirmation is skipped rather than shown on a guess.
   */
  otherTriggerCount?: number;
  schedules: ScheduleListItem[];
  webhooks: WebhookEndpointListItem[];
  /** Flow list (with definitions) — resolves a caller's parent flow. */
  flows?: Flow[];
  onClose: () => void;
}

function versionFieldText(pin: number | null | undefined, committedVersion: number | null): string {
  if (pin != null) return `v${pin} (pinned)`;
  return committedVersion != null ? `Latest committed (v${committedVersion})` : 'Latest committed';
}

function ActualRunNote() {
  return (
    <p className="rounded bg-muted px-2 py-1.5 text-xs text-foreground">
      This trigger started the run you are viewing.
    </p>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="space-y-0.5">
      <p className="text-xs font-medium text-muted-foreground">{label}</p>
      <div className="text-sm">{children}</div>
    </div>
  );
}

function EmptyValue() {
  return <span className="text-muted-foreground italic">—</span>;
}

function PanelShell({
  icon,
  title,
  badge,
  onClose,
  children,
}: {
  icon: React.ReactNode;
  title: string;
  badge?: React.ReactNode;
  onClose: () => void;
  children: React.ReactNode;
}) {
  return (
    <ResizableSidePanel>
      <div className="flex items-center justify-between border-b p-4">
        <div className="flex min-w-0 items-center gap-2">
          {icon}
          <h3 className="truncate font-semibold">{title}</h3>
          {badge}
        </div>
        <Button type="button" variant="ghost" size="icon" onClick={onClose} aria-label="Close">
          <X className="h-4 w-4" />
        </Button>
      </div>
      <div className="flex-1 space-y-4 overflow-y-auto p-4">{children}</div>
    </ResizableSidePanel>
  );
}

function scheduleCadence(schedule: ScheduleListItem): string {
  if (schedule.schedule_type === 'one_time') {
    return schedule.run_at ? `Once at ${formatDateWithOffset(schedule.run_at)}` : 'One-time';
  }
  if (schedule.cron_expression) return `Cron (UTC): ${schedule.cron_expression}`;
  if (schedule.interval_seconds) return `Every ${schedule.interval_seconds}s`;
  return 'Recurring';
}

function SchedulePanel({
  schedule,
  committedVersion,
  isActual,
  onClose,
}: {
  schedule: ScheduleListItem;
  committedVersion: number | null;
  isActual?: boolean;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const updateSchedule = useUpdateSchedule();
  const triggerSchedule = useTriggerSchedule({
    onSuccess: (runId) => navigate(`/runs/${runId}`),
  });
  const [runNowOpen, setRunNowOpen] = useState(false);
  const isActive = schedule.status === 'active';
  const isCompleted = schedule.status === 'completed';

  return (
    <PanelShell
      icon={<CalendarClock className="h-4 w-4 shrink-0 text-indigo-500 dark:text-indigo-400" />}
      title={schedule.name}
      badge={
        <Badge variant={isActive ? 'default' : 'secondary'} className="capitalize">
          {schedule.status}
        </Badge>
      }
      onClose={onClose}
    >
      {isActual && <ActualRunNote />}
      <Field label="Schedule">{scheduleCadence(schedule)}</Field>
      <Field label="Runs version">
        {versionFieldText(schedule.flow_definition_version, committedVersion)}
      </Field>
      <Field label="Next run">
        {schedule.next_run_at ? (
          <div className="flex flex-col">
            <span>{formatDateWithOffset(schedule.next_run_at)}</span>
            <span className="text-xs text-muted-foreground">
              {formatRelativeTime(schedule.next_run_at)}
            </span>
          </div>
        ) : (
          <EmptyValue />
        )}
      </Field>
      {schedule.shared && (
        <p className="text-xs text-muted-foreground">
          Shared-organization schedule — view only from this organization.
        </p>
      )}

      {!schedule.shared && (
        <div className="flex flex-wrap gap-2 pt-1">
          {!isCompleted && (
            <PermissionButton
              type="button"
              variant="outline"
              size="sm"
              requires={{ method: 'PATCH', path: '/schedules/{schedule_id}' }}
              disabled={updateSchedule.isPending}
              onClick={() =>
                updateSchedule.mutate(
                  { id: schedule.id, payload: { enabled: !isActive } },
                  {
                    onError: (error) =>
                      toast.error('Failed to update schedule', {
                        description: error instanceof Error ? error.message : undefined,
                      }),
                  },
                )
              }
            >
              {isActive ? (
                <>
                  <Pause className="mr-1 h-4 w-4" />
                  Pause
                </>
              ) : (
                <>
                  <Play className="mr-1 h-4 w-4" />
                  Resume
                </>
              )}
            </PermissionButton>
          )}
          {isActive && (
            <PermissionButton
              type="button"
              variant="outline"
              size="sm"
              requires={{ method: 'POST', path: '/schedules/{schedule_id}/run' }}
              disabled={triggerSchedule.isPending}
              onClick={() => setRunNowOpen(true)}
            >
              <Play className="mr-1 h-4 w-4" />
              Run now
            </PermissionButton>
          )}
        </div>
      )}

      <div className="flex flex-wrap gap-2 border-t pt-3">
        <Button type="button" variant="ghost" size="sm" asChild>
          <Link to={`/schedules/${schedule.id}`}>
            <ExternalLink className="mr-1 h-4 w-4" />
            View
          </Link>
        </Button>
        {!schedule.shared && (
          <Button type="button" variant="ghost" size="sm" asChild>
            <Link to={`/schedules/${schedule.id}/edit`}>
              <Pencil className="mr-1 h-4 w-4" />
              Edit
            </Link>
          </Button>
        )}
      </div>

      <ConfirmDialog
        open={runNowOpen}
        onOpenChange={setRunNowOpen}
        title="Run schedule now"
        description={`Trigger "${schedule.name}" immediately with its configured parameters? The schedule's normal timing is not affected.`}
        confirmLabel="Run now"
        onConfirm={() => triggerSchedule.mutate(schedule.id)}
      />
    </PanelShell>
  );
}

function WebhookPanel({
  webhook,
  committedVersion,
  isActual,
  onClose,
}: {
  webhook: WebhookEndpointListItem;
  committedVersion: number | null;
  isActual?: boolean;
  onClose: () => void;
}) {
  const updateWebhook = useUpdateWebhook();
  // The list payload deliberately carries no path_token; fetch the detail on
  // demand (viewer-permitted) so the trigger URL can be copied from here.
  const detailQuery = useWebhook(webhook.id);
  const { state: copyState, copy } = useCopyToClipboard();
  const pathToken = detailQuery.data?.path_token;
  const triggerUrl = pathToken ? `${window.location.origin}/api/hooks/${pathToken}` : null;

  return (
    <PanelShell
      icon={<WebhookIcon className="h-4 w-4 shrink-0 text-indigo-500 dark:text-indigo-400" />}
      title={webhook.name}
      badge={
        <Badge variant={webhook.enabled ? 'default' : 'secondary'}>
          {webhook.enabled ? 'Enabled' : 'Disabled'}
        </Badge>
      }
      onClose={onClose}
    >
      {isActual && <ActualRunNote />}
      <Field label="Authentication">
        {webhook.auth_mode === 'bearer'
          ? 'Bearer token'
          : webhook.auth_mode === 'hmac_sha512'
            ? 'HMAC-SHA512 (NetBox)'
            : 'HMAC-SHA256'}
      </Field>
      <Field label="Runs version">{versionFieldText(webhook.flow_version, committedVersion)}</Field>
      <Field label="Last triggered">
        {webhook.last_triggered_at ? (
          <div className="flex flex-col">
            <span>{formatDateWithOffset(webhook.last_triggered_at)}</span>
            <span className="text-xs text-muted-foreground">
              {formatRelativeTime(webhook.last_triggered_at)}
            </span>
          </div>
        ) : (
          <EmptyValue />
        )}
      </Field>
      <Field label="Trigger URL">
        {triggerUrl ? (
          <div className="flex items-center gap-1">
            <code className="min-w-0 flex-1 truncate rounded bg-muted px-2 py-1 font-mono text-xs">
              {triggerUrl}
            </code>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="Copy trigger URL"
              onClick={() => void copy(triggerUrl)}
            >
              {copyState === 'copied' ? (
                <Check className="h-4 w-4 text-green-600" />
              ) : (
                <Copy className="h-4 w-4" />
              )}
            </Button>
          </div>
        ) : detailQuery.isLoading ? (
          <span className="text-muted-foreground">Loading…</span>
        ) : (
          <EmptyValue />
        )}
      </Field>
      {webhook.shared && (
        <p className="text-xs text-muted-foreground">
          Shared-organization webhook — view only from this organization.
        </p>
      )}

      {!webhook.shared && (
        <div className="flex flex-wrap gap-2 pt-1">
          <PermissionButton
            type="button"
            variant="outline"
            size="sm"
            requires={{ method: 'PATCH', path: '/webhooks/{webhook_id}' }}
            disabled={updateWebhook.isPending}
            onClick={() =>
              updateWebhook.mutate(
                { id: webhook.id, payload: { enabled: !webhook.enabled } },
                {
                  onError: (error) =>
                    toast.error('Failed to update webhook', {
                      description: error instanceof Error ? error.message : undefined,
                    }),
                },
              )
            }
          >
            {webhook.enabled ? (
              <>
                <Pause className="mr-1 h-4 w-4" />
                Disable
              </>
            ) : (
              <>
                <Play className="mr-1 h-4 w-4" />
                Enable
              </>
            )}
          </PermissionButton>
        </div>
      )}

      <div className="flex flex-wrap gap-2 border-t pt-3">
        <Button type="button" variant="ghost" size="sm" asChild>
          <Link to={`/webhooks/${webhook.id}`}>
            <ExternalLink className="mr-1 h-4 w-4" />
            View
          </Link>
        </Button>
        {!webhook.shared && (
          <Button type="button" variant="ghost" size="sm" asChild>
            <Link to={`/webhooks/${webhook.id}/edit`}>
              <Pencil className="mr-1 h-4 w-4" />
              Edit
            </Link>
          </Button>
        )}
      </div>
    </PanelShell>
  );
}

function ManualPanel({
  flowId,
  committedVersion,
  hiddenPinnedCount = 0,
  manualRunsEnabled,
  canEditManualRuns = false,
  otherTriggerCount,
  isActual,
  createdBy,
  onClose,
}: {
  flowId?: string;
  committedVersion: number | null;
  hiddenPinnedCount?: number;
  /** Undefined where the surface does not know (the run view reads a run). */
  manualRunsEnabled?: boolean;
  canEditManualRuns?: boolean;
  /** Schedules, webhooks and parent-flow callers projected for this flow. */
  otherTriggerCount?: number;
  isActual?: boolean;
  createdBy?: string;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const setManualRuns = useSetFlowManualRuns();
  const [turnOffOpen, setTurnOffOpen] = useState(false);
  // Unknown counts as allowed: the run view has no live flow state, and this
  // panel must not disable a run shortcut on a value it did not receive. The
  // API refuses the run either way, and the run form says why.
  const isOff = manualRunsEnabled === false;
  const canStart = !!flowId && committedVersion != null && !isOff;
  // Nothing else projected means turning Manual off leaves the flow with no way
  // to start at all. A legitimate state - someone about to add a schedule is
  // here - so it asks rather than refuses. An unknown count asks nothing.
  const wouldStrandFlow = otherTriggerCount === 0;

  // Returns the promise rather than firing and forgetting: ConfirmDialog awaits
  // onConfirm to decide when to close, so a fire-and-forget mutate would dismiss
  // the dialog before the PATCH landed and leave a failure showing only as a
  // toast behind a closed dialog.
  const applyManualRuns = async (enabled: boolean): Promise<void> => {
    if (!flowId) return;
    await setManualRuns.mutateAsync(
      { id: flowId, enabled },
      {
        onError: (error) =>
          toast.error(
            enabled ? 'Failed to turn manual runs on' : 'Failed to turn manual runs off',
            { description: error instanceof Error ? error.message : undefined },
          ),
      },
    );
  };

  return (
    <PanelShell
      icon={<MousePointerClick className="h-4 w-4 shrink-0 text-indigo-500 dark:text-indigo-400" />}
      title="Manual"
      badge={
        // Only where the state is actually known, so a run view's card reads
        // exactly as it did before this switch existed.
        manualRunsEnabled === undefined ? undefined : (
          <Badge variant={manualRunsEnabled ? 'default' : 'secondary'}>
            {manualRunsEnabled ? 'on' : 'off'}
          </Badge>
        )
      }
      onClose={onClose}
    >
      {isActual && <ActualRunNote />}
      {createdBy && <Field label="Started by">{createdBy}</Field>}
      <p className="text-sm text-muted-foreground">
        Runs started by a person from the UI, or programmatically through the REST API.
      </p>
      {isOff && (
        <p className="rounded bg-muted px-2 py-1.5 text-xs text-foreground">
          Turned off for this flow: only a schedule, a webhook or another flow&apos;s Run Flow step
          can start it. Use this for a subflow, whose parameters come from its caller, or for a flow
          that must only run on its own cadence.
        </p>
      )}
      {hiddenPinnedCount > 0 && (
        <p className="text-xs text-muted-foreground">
          {hiddenPinnedCount} trigger{hiddenPinnedCount === 1 ? ' is' : 's are'} pinned to other
          flow versions and not shown here.
        </p>
      )}
      <div className="flex flex-wrap gap-2 pt-1">
        <PermissionButton
          type="button"
          size="sm"
          requires={{ method: 'POST', path: '/runs' }}
          disabled={!canStart}
          onClick={() => navigate(`/runs/new?flowId=${flowId}`)}
        >
          <Play className="mr-1 h-4 w-4" />
          Start a run
        </PermissionButton>
        {/* Beside "Start a run" the way Pause sits beside Run now on the
            schedule panel: the fourth trigger gets the same on/off control the
            other three have, and it takes effect without a commit. */}
        {flowId && canEditManualRuns && (
          <PermissionButton
            type="button"
            variant="outline"
            size="sm"
            requires={{ method: 'PATCH', path: '/flows/{flow_id}/manual-runs' }}
            disabled={setManualRuns.isPending}
            onClick={() => {
              if (!isOff && wouldStrandFlow) {
                setTurnOffOpen(true);
                return;
              }
              // The toast in onError is the report; this only stops the
              // rejection surfacing as an unhandled promise.
              void applyManualRuns(isOff).catch(() => undefined);
            }}
          >
            {!isOff ? (
              <>
                <Ban className="mr-1 h-4 w-4" />
                Turn off
              </>
            ) : (
              <>
                <Play className="mr-1 h-4 w-4" />
                Turn on
              </>
            )}
          </PermissionButton>
        )}
      </div>
      {!canStart && (
        <p className="text-xs text-muted-foreground">
          {!flowId
            ? 'Save the flow first to start runs.'
            : committedVersion == null
              ? 'Commit the flow first to start runs.'
              : 'Manual runs are turned off for this flow.'}
        </p>
      )}

      <ConfirmDialog
        open={turnOffOpen}
        onOpenChange={setTurnOffOpen}
        title="Turn off manual runs?"
        description={
          'No schedule, webhook or parent flow starts this flow, so nothing would be able to ' +
          'start it. You can turn manual runs back on here at any time.'
        }
        confirmLabel="Turn off"
        onConfirm={() => applyManualRuns(false)}
      />

      <div className="space-y-2 border-t pt-3">
        <p className="text-xs font-medium text-muted-foreground">Also trigger this flow with</p>
        <div className="flex flex-wrap gap-2">
          <PermissionButton
            type="button"
            variant="outline"
            size="sm"
            requires={{ method: 'POST', path: '/schedules' }}
            disabled={!flowId}
            onClick={() => navigate(`/schedules/new?flowId=${flowId}`)}
          >
            <CalendarClock className="mr-1 h-4 w-4" />
            Add schedule
          </PermissionButton>
          <PermissionButton
            type="button"
            variant="outline"
            size="sm"
            requires={{ method: 'POST', path: '/webhooks' }}
            disabled={!flowId}
            onClick={() => navigate(`/webhooks/new?flowId=${flowId}`)}
          >
            <WebhookIcon className="mr-1 h-4 w-4" />
            Add webhook
          </PermissionButton>
        </div>
      </div>
    </PanelShell>
  );
}

function stepVersionText(step: CallerStep): string {
  return step.versionPin != null ? `v${step.versionPin} (pinned)` : 'Latest committed';
}

/**
 * A parent flow whose `flow.run` steps start this one — one panel for the
 * whole parent, listing each calling step. The card is derived from the
 * parent's draft definition (that is what the flow list carries), so the panel
 * confirms each call against the parent's committed version — the one that
 * actually runs — rather than implying more precision than the list payload
 * has.
 */
function CallerPanel({
  trigger,
  flows,
  onClose,
}: {
  trigger: TriggerNodeData;
  flows: Flow[];
  onClose: () => void;
}) {
  const parentFlowId = trigger.entityId;
  const parentFlow = flows.find((flow) => flow.id === parentFlowId);
  const committedVersion = parentFlow?.committed_version ?? null;
  const committed = useFlowVersionDefinition(parentFlowId, committedVersion);
  const steps = trigger.callerSteps ?? [];

  const committedNodes = (
    committed.data?.definition_json as
      | { graph?: { nodes?: Array<Record<string, unknown>> } }
      | undefined
  )?.graph?.nodes;
  const isCommitted = (step: CallerStep): boolean =>
    Array.isArray(committedNodes) &&
    committedNodes.some((node) => node?.id === step.nodeId && node?.handler === 'flow.run');
  const draftOnly = steps.filter((step) => !isCommitted(step));

  // What is known about the parent's committed version as a whole, before any
  // single step can be checked against it.
  const committedNote =
    committedVersion == null
      ? parentFlow
        ? 'Parent flow has no committed version yet'
        : 'Parent flow not found'
      : committed.isLoading
        ? 'Checking…'
        : committed.isError
          ? `Could not read v${committedVersion}`
          : null;

  return (
    <PanelShell
      icon={<GitBranch className="h-4 w-4 shrink-0 text-indigo-500 dark:text-indigo-400" />}
      title={trigger.label}
      badge={<Badge variant="secondary">Parent flow</Badge>}
      onClose={onClose}
    >
      <p className="text-sm text-muted-foreground">
        This flow is started as a child flow by {steps.length === 1 ? 'a ' : `${steps.length} `}
        <code className="text-xs">flow.run</code> step{steps.length === 1 ? '' : 's'} in{' '}
        {trigger.label}.
      </p>
      {steps.length === 1 ? (
        <>
          <Field label="Calling step">{steps[0].name}</Field>
          <Field label="Runs version">{stepVersionText(steps[0])}</Field>
        </>
      ) : (
        <Field label={`Calling steps (${steps.length})`}>
          <ul className="divide-y rounded border">
            {steps.map((step) => (
              <li key={step.nodeId} className="px-2 py-1.5">
                <p className="truncate" title={step.name}>
                  {step.name}
                </p>
                <p className="text-xs text-muted-foreground">
                  {stepVersionText(step)}
                  {committedNote == null && !isCommitted(step) && (
                    <span className="text-amber-700 dark:text-amber-400">
                      {' '}
                      · Only in the parent&apos;s draft
                    </span>
                  )}
                </p>
              </li>
            ))}
          </ul>
        </Field>
      )}
      <Field label="In the parent's committed version">
        {committedNote != null ? (
          <span className="text-muted-foreground">{committedNote}</span>
        ) : draftOnly.length === 0 ? (
          <span>
            Yes — {steps.length === 1 ? '' : `all ${steps.length} steps `}committed in v
            {committedVersion}
          </span>
        ) : steps.length === 1 ? (
          <span className="text-amber-700 dark:text-amber-400">
            No — the step is only in the parent's draft, so it does not start this flow yet
          </span>
        ) : (
          <span className="text-amber-700 dark:text-amber-400">
            {draftOnly.length} of {steps.length} steps are only in the parent's draft, so they do
            not start this flow yet
          </span>
        )}
      </Field>
      {trigger.parentHasDraftChanges && (
        <p className="text-xs text-muted-foreground">
          The parent flow has uncommitted changes; its draft may differ from what runs.
        </p>
      )}

      <div className="flex flex-wrap gap-2 border-t pt-3">
        {parentFlowId && (
          <Button type="button" variant="ghost" size="sm" asChild>
            <Link to={`/flows/${parentFlowId}`}>
              <ExternalLink className="mr-1 h-4 w-4" />
              Open parent flow
            </Link>
          </Button>
        )}
      </div>
    </PanelShell>
  );
}

function SubflowPanel({ trigger, onClose }: { trigger: TriggerNodeData; onClose: () => void }) {
  return (
    <PanelShell
      icon={<Play className="h-4 w-4 shrink-0 text-indigo-500 dark:text-indigo-400" />}
      title={trigger.label}
      onClose={onClose}
    >
      <ActualRunNote />
      <p className="text-sm text-muted-foreground">
        This run was started by a <code className="text-xs">flow.run</code> step of a parent flow.
      </p>
      {trigger.sublabel && <Field label="Parent run">{trigger.sublabel}</Field>}
      {trigger.parentRunId && (
        <div className="flex flex-wrap gap-2 border-t pt-3">
          <Button type="button" variant="ghost" size="sm" asChild>
            <Link to={`/runs/${trigger.parentRunId}`}>
              <ExternalLink className="mr-1 h-4 w-4" />
              View parent run
            </Link>
          </Button>
        </div>
      )}
    </PanelShell>
  );
}

/**
 * A trigger the run recorded that no longer exists in live configuration —
 * either the trigger that started the run, or one that merely could have. The
 * facts come from the run's snapshot, so they describe the moment it ran.
 */
function RecordedTriggerPanel({
  trigger,
  onClose,
}: {
  trigger: TriggerNodeData;
  onClose: () => void;
}) {
  const Icon = trigger.kind === 'webhook' ? WebhookIcon : CalendarClock;
  const kindLabel = trigger.kind === 'webhook' ? 'webhook endpoint' : 'schedule';
  return (
    <PanelShell
      icon={<Icon className="h-4 w-4 shrink-0 text-muted-foreground" />}
      title={trigger.label}
      badge={<Badge variant="secondary">No longer exists</Badge>}
      onClose={onClose}
    >
      {trigger.actual && <ActualRunNote />}
      {trigger.sublabel && <Field label="Recorded as">{trigger.sublabel}</Field>}
      {trigger.versionLabel && (
        <Field label="Ran version">{`${trigger.versionLabel} (pinned)`}</Field>
      )}
      <p className="text-sm text-muted-foreground">
        This {kindLabel} was recorded with the run and has since been deleted, so only what the run
        captured is shown.
      </p>
    </PanelShell>
  );
}

const OVERFLOW_SECTIONS: Array<{
  kind: TriggerOverflowEntry['kind'];
  title: string;
  icon: typeof CalendarClock;
}> = [
  { kind: 'schedule', title: 'Schedules', icon: CalendarClock },
  { kind: 'webhook', title: 'Webhooks', icon: WebhookIcon },
  { kind: 'subflow', title: 'Parent flows', icon: GitBranch },
];

/** From this many entries on, the list gets a filter box. */
const OVERFLOW_FILTER_MIN_ENTRIES = 10;

function overflowHref(entry: TriggerOverflowEntry): string {
  if (entry.kind === 'schedule') return `/schedules/${entry.id}`;
  if (entry.kind === 'webhook') return `/webhooks/${entry.id}`;
  return `/flows/${entry.id}`;
}

function overflowMatches(entry: TriggerOverflowEntry, needle: string): boolean {
  return (
    entry.name.toLowerCase().includes(needle) ||
    (entry.steps ?? []).some((step) => step.toLowerCase().includes(needle))
  );
}

/**
 * The triggers folded into the "+N more" card, grouped by kind. A widely used
 * child flow can have dozens of parent flows here, so each parent names its
 * calling steps under it and a long list can be filtered by flow or step name.
 */
function OverflowPanel({
  overflow,
  onClose,
}: {
  overflow: TriggerOverflowEntry[];
  onClose: () => void;
}) {
  const [query, setQuery] = useState('');
  const needle = query.trim().toLowerCase();
  const matching = needle ? overflow.filter((entry) => overflowMatches(entry, needle)) : overflow;

  return (
    <PanelShell
      icon={<MoreHorizontal className="h-4 w-4 shrink-0 text-indigo-500 dark:text-indigo-400" />}
      title="More triggers"
      badge={<Badge variant="secondary">{overflow.length}</Badge>}
      onClose={onClose}
    >
      {overflow.length >= OVERFLOW_FILTER_MIN_ENTRIES && (
        <Input
          type="search"
          aria-label="Filter triggers"
          placeholder="Filter by name or step"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
      )}
      {OVERFLOW_SECTIONS.map(({ kind, title, icon: Icon }) => {
        const entries = matching.filter((entry) => entry.kind === kind);
        if (entries.length === 0) return null;
        return (
          <section key={kind} className="space-y-1" aria-label={title}>
            <h4 className="px-2 text-xs font-medium text-muted-foreground">
              {title} · {entries.length}
            </h4>
            <ul className="space-y-0.5">
              {entries.map((entry) => (
                <li key={`${entry.kind}:${entry.id}`}>
                  {/* Foreground text: the global link accent turns a long list
                      into a wall of colour. */}
                  <Link
                    to={overflowHref(entry)}
                    className="flex items-start gap-2 rounded px-2 py-1.5 text-sm font-normal text-foreground hover:bg-muted"
                  >
                    <Icon className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate" title={entry.name}>
                        {entry.name}
                      </span>
                      {entry.steps && entry.steps.length > 0 && (
                        <span className="block text-xs text-muted-foreground">
                          {entry.steps.join(' · ')}
                        </span>
                      )}
                    </span>
                    {!entry.active && (
                      <Badge variant="secondary" className="shrink-0">
                        {entry.kind === 'webhook' ? 'Disabled' : 'Paused'}
                      </Badge>
                    )}
                  </Link>
                </li>
              ))}
            </ul>
          </section>
        );
      })}
      {matching.length === 0 && (
        <p className="px-2 text-sm text-muted-foreground">
          No trigger in this list matches. The cards already on the canvas are not listed here.
        </p>
      )}
    </PanelShell>
  );
}

export function TriggerPanel({
  selection,
  trigger,
  overflow,
  flowId,
  committedVersion,
  hiddenPinnedCount,
  manualRunsEnabled,
  canEditManualRuns,
  otherTriggerCount,
  schedules,
  webhooks,
  flows,
  onClose,
}: TriggerPanelProps) {
  if (selection.kind === 'manual') {
    return (
      <ManualPanel
        flowId={flowId}
        committedVersion={committedVersion}
        hiddenPinnedCount={hiddenPinnedCount}
        manualRunsEnabled={manualRunsEnabled}
        canEditManualRuns={canEditManualRuns}
        otherTriggerCount={otherTriggerCount}
        isActual={trigger?.actual}
        createdBy={trigger?.createdBy}
        onClose={onClose}
      />
    );
  }
  if (selection.kind === 'overflow') {
    return <OverflowPanel overflow={overflow ?? []} onClose={onClose} />;
  }
  if (selection.kind === 'subflow') {
    if (!trigger) return null;
    // A caller node names the flow.run step that starts this flow; the run
    // view's subflow node names the parent run that already started it.
    if (trigger.callerSteps) {
      return <CallerPanel trigger={trigger} flows={flows ?? []} onClose={onClose} />;
    }
    return <SubflowPanel trigger={trigger} onClose={onClose} />;
  }
  if (selection.kind === 'schedule') {
    const schedule = schedules.find((item) => item.id === selection.entityId);
    if (!schedule) {
      return trigger?.missing || trigger?.fromSnapshot ? (
        <RecordedTriggerPanel trigger={trigger} onClose={onClose} />
      ) : null;
    }
    return (
      <SchedulePanel
        schedule={schedule}
        committedVersion={committedVersion}
        isActual={trigger?.actual}
        onClose={onClose}
      />
    );
  }
  const webhook = webhooks.find((item) => item.id === selection.entityId);
  if (!webhook) {
    return trigger?.missing || trigger?.fromSnapshot ? (
      <RecordedTriggerPanel trigger={trigger} onClose={onClose} />
    ) : null;
  }
  return (
    <WebhookPanel
      webhook={webhook}
      committedVersion={committedVersion}
      isActual={trigger?.actual}
      onClose={onClose}
    />
  );
}
