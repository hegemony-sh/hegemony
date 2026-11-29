// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FlowSettingsPanel - Panel for editing flow-level settings
 *
 * Edits flow-level settings: notification subscriptions (event → destination
 * mappings).
 */
import { useState, useCallback, useEffect, useMemo, useRef } from 'react';
import { useQuery } from '@tanstack/react-query';
import { toast } from 'sonner';
import { X, Plus, Trash2, Bell, ChevronDown, ChevronRight, Pencil, Settings } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { WorkerCombobox } from '@/components/WorkerCombobox';
import { TagChipInput, tagsToChips, chipsToTags } from '@/components/TagChipInput';
import { EgressPolicyEditor } from '@/components/flow/EgressPolicyEditor';
import { TargetDeviceDefaultBadges } from '@/components/flow/TargetDeviceDefaultBadges';
import { VariablePicker } from '@/components/flow/VariablePicker';
import { insertAtCursor } from '@/lib/insertAtCursor';
import type { FlowGraphSettings, LocalSubscription, NotificationTemplateOverride } from './types';
import {
  apiDefaults,
  type ExecutionAffinity,
  type FlowEgressPolicy,
  type FlowNetworkPolicy,
  type FlowOutputDefinition,
  type FlowRunLimits,
} from '../../api/contract';
import type { CompiledField, NotificationDestination, NotificationEvent } from '../../api/contract';
import {
  createFlowSubscription,
  deleteFlowSubscription,
  getFlowNotificationDefaults,
} from '../../api/client';

// All notification events with display labels
const NOTIFICATION_EVENTS: { value: NotificationEvent; label: string; group: string }[] = [
  { value: 'run.started', label: 'Started', group: 'Run' },
  { value: 'run.completed', label: 'Completed', group: 'Run' },
  { value: 'run.failed', label: 'Failed', group: 'Run' },
  { value: 'run.paused', label: 'Paused', group: 'Run' },
  { value: 'run.resumed', label: 'Resumed', group: 'Run' },
  { value: 'run.cancelled', label: 'Cancelled', group: 'Run' },
  { value: 'approval.requested', label: 'Requested', group: 'Approval' },
  { value: 'approval.approved', label: 'Approved', group: 'Approval' },
  { value: 'approval.rejected', label: 'Rejected', group: 'Approval' },
  { value: 'approval.decided', label: 'Decided', group: 'Approval' },
  { value: 'approval.expired', label: 'Expired', group: 'Approval' },
];

const OUTPUT_TYPE_OPTIONS: Array<{ value: FlowOutputDefinition['type']; label: string }> = [
  { value: 'any', label: 'Any' },
  { value: 'string', label: 'String' },
  { value: 'number', label: 'Number' },
  { value: 'boolean', label: 'Boolean' },
  { value: 'object', label: 'Object' },
  { value: 'array', label: 'Array' },
];

const FLOW_OUTPUT_ID_PATTERN = /^[A-Za-z][A-Za-z0-9_]{0,99}$/;
const FLOW_OUTPUT_ID_ERROR_MESSAGE =
  'Flow output IDs must start with a letter and contain only letters, numbers, or underscores';

function getFlowOutputIdError(
  nextId: string,
  currentId: string,
  outputs: Record<string, FlowOutputDefinition>,
): string | null {
  const trimmed = nextId.trim();
  if (!trimmed || trimmed === currentId) {
    return null;
  }
  if (!FLOW_OUTPUT_ID_PATTERN.test(trimmed)) {
    return FLOW_OUTPUT_ID_ERROR_MESSAGE;
  }
  if (outputs[trimmed] !== undefined) {
    return `Flow output ID '${trimmed}' already exists`;
  }
  return null;
}

// Re-export from types.ts (moved there for shared access)
export type { LocalSubscription } from './types';

/** Parse a run-limit number input; blank or invalid reads as 0 ("no limit"). */
function parseLimit(raw: string): number {
  const parsed = Number.parseInt(raw.trim(), 10);
  return Number.isNaN(parsed) || parsed < 0 ? 0 : parsed;
}

/** Backend ceiling for the duration limits (FlowRunLimits, le=604_800). */
const MAX_LIMIT_SECONDS = 604_800;

const DEFAULT_EGRESS: FlowEgressPolicy = { mode: 'open', allow: [], deny: [] };

/** Clamp a seconds input to [min, MAX_LIMIT_SECONDS] so the form can't submit
 *  a value the API would reject only after a round-trip. */
function parseSeconds(raw: string, min: number, fallback: number): number {
  const parsed = parseLimit(raw) || fallback;
  return Math.min(MAX_LIMIT_SECONDS, Math.max(min, parsed));
}

/** Engine concurrency window (FlowGraphDefinition.max_parallelism, ge=1 le=100). */
const DEFAULT_MAX_PARALLELISM = 20;
const MAX_PARALLELISM_CEILING = 100;

/** Blank clears the override (the engine default applies); otherwise clamp to
 *  the backend bounds so the form can't submit a value the API would reject. */
function parseParallelism(raw: string): number | undefined {
  if (raw.trim() === '') return undefined;
  // Parse the whole value, not a prefix of it: parseInt would silently accept
  // "1.5" as 1, saving a number the user did not type.
  const parsed = Number(raw.trim());
  if (!Number.isInteger(parsed)) return undefined;
  return Math.min(MAX_PARALLELISM_CEILING, Math.max(1, parsed));
}

interface FlowSettingsPanelProps {
  flowId?: string; // If provided, subscriptions are synced to API immediately
  // The flow name is deliberately absent: it is edited only in the editor
  // header (FlowNameField), so there is no second copy to drift.
  flowDescription: string;
  flowTags: Record<string, string>;
  stepTimeoutSeconds?: number;
  executionAffinity: ExecutionAffinity;
  executionWorker: string;
  outputs: Record<string, FlowOutputDefinition>;
  /** Compiled interface contract fields, keyed by field id. Form parameters and
   *  targets are derived from these fields (split by routing). */
  parameters?: Record<string, CompiledField>;
  subscriptions: LocalSubscription[];
  availableDestinations: NotificationDestination[];
  notificationTemplates: NotificationTemplateOverride;
  runLimits: FlowRunLimits;
  networkPolicy: FlowNetworkPolicy;
  graphSettings: FlowGraphSettings;
  onFlowDescriptionChange: (description: string) => void;
  onFlowTagsChange: (tags: Record<string, string>) => void;
  onStepTimeoutSecondsChange: (seconds: number | undefined) => void;
  onExecutionAffinityChange: (affinity: ExecutionAffinity) => void;
  onExecutionWorkerChange: (worker: string) => void;
  onOutputsChange: (outputs: Record<string, FlowOutputDefinition>) => void;
  onNotificationTemplatesChange: (templates: NotificationTemplateOverride) => void;
  onRunLimitsChange: (limits: FlowRunLimits) => void;
  onNetworkPolicyChange: (policy: FlowNetworkPolicy) => void;
  onGraphSettingsChange: (settings: FlowGraphSettings) => void;
  onSubscriptionsChange: (subs: LocalSubscription[]) => void;
  onClose: () => void;
  readOnly?: boolean;
  /** Render mode: 'sidebar' (original 320px overlay) or 'tab' (full-width) */
  mode?: 'sidebar' | 'tab';
}

export function FlowSettingsPanel({
  flowId,
  flowDescription,
  flowTags,
  stepTimeoutSeconds,
  executionAffinity,
  executionWorker,
  outputs,
  parameters,
  subscriptions,
  availableDestinations,
  notificationTemplates,
  runLimits,
  networkPolicy,
  graphSettings,
  onFlowDescriptionChange,
  onFlowTagsChange,
  onStepTimeoutSecondsChange,
  onExecutionAffinityChange,
  onExecutionWorkerChange,
  onOutputsChange,
  onNotificationTemplatesChange,
  onRunLimitsChange,
  onNetworkPolicyChange,
  onGraphSettingsChange,
  onSubscriptionsChange,
  onClose,
  readOnly = false,
  mode = 'sidebar',
}: FlowSettingsPanelProps) {
  const [generalExpanded, setGeneralExpanded] = useState(true);
  const [generalAdvancedExpanded, setGeneralAdvancedExpanded] = useState(false);
  const [draftFlowDescription, setDraftFlowDescription] = useState(flowDescription);
  const [subscriptionsExpanded, setSubscriptionsExpanded] = useState(true);
  const [notificationTemplatesExpanded, setNotificationTemplatesExpanded] = useState(false);
  const [targetRolesExpanded, setTargetRolesExpanded] = useState(true);
  const [parametersExpanded, setParametersExpanded] = useState(true);
  const [outputsExpanded, setOutputsExpanded] = useState(true);
  const [draftOutputIds, setDraftOutputIds] = useState<Record<string, string>>({});

  // Container egress policy: controls are shared with the step editor
  // (EgressPolicyEditor) so both levels look and validate identically.
  const egress = networkPolicy.egress ?? DEFAULT_EGRESS;

  const updateEgress = useCallback(
    (patch: Partial<FlowEgressPolicy>) => {
      onNetworkPolicyChange({
        egress: { ...DEFAULT_EGRESS, ...networkPolicy.egress, ...patch },
      });
    },
    [networkPolicy, onNetworkPolicyChange],
  );

  // Flow-level notification message template defaults (backend single source of
  // truth) -- fetched so the override fields can prefill/reset.
  const { data: notifDefaults, isLoading: notifDefaultsLoading } = useQuery({
    queryKey: ['flow-notification-defaults'],
    queryFn: getFlowNotificationDefaults,
    staleTime: Number.POSITIVE_INFINITY,
  });
  const defaultNotifTitle = notifDefaults?.notification_templates?.title ?? '';
  const defaultNotifBody = notifDefaults?.notification_templates?.body ?? '';
  const notifTitleValue = notificationTemplates.title ?? defaultNotifTitle;
  const notifBodyValue = notificationTemplates.body ?? defaultNotifBody;
  const notifTitleRef = useRef<HTMLInputElement>(null);
  const notifBodyRef = useRef<HTMLTextAreaElement>(null);

  const updateNotifTemplate = useCallback(
    (key: 'title' | 'body', value: string, defaultValue: string) => {
      const next: NotificationTemplateOverride = { ...notificationTemplates };
      if (!value || value === defaultValue) {
        delete next[key];
      } else {
        next[key] = value;
      }
      onNotificationTemplatesChange(next);
    },
    [notificationTemplates, onNotificationTemplatesChange],
  );

  const insertNotifTemplate = useCallback(
    (
      key: 'title' | 'body',
      element: HTMLInputElement | HTMLTextAreaElement | null,
      currentValue: string,
      defaultValue: string,
      text: string,
    ) => {
      const { value, cursorPos } = insertAtCursor(element, currentValue, text);
      updateNotifTemplate(key, value, defaultValue);
      requestAnimationFrame(() => {
        element?.setSelectionRange(cursorPos, cursorPos);
        element?.focus();
      });
    },
    [updateNotifTemplate],
  );

  useEffect(() => {
    setDraftFlowDescription(flowDescription);
  }, [flowDescription]);

  useEffect(() => {
    setDraftOutputIds((prev) =>
      Object.fromEntries(
        Object.entries(prev).filter(([outputId]) => outputs[outputId] !== undefined),
      ),
    );
  }, [outputs]);

  // Subscription form state
  const [showAddSubscription, setShowAddSubscription] = useState(false);
  const [editingSubscriptionDestId, setEditingSubscriptionDestId] = useState<string | null>(null); // Set when editing existing
  const [newSubDestination, setNewSubDestination] = useState('');
  const [newSubEvents, setNewSubEvents] = useState<Set<NotificationEvent>>(new Set());

  // Subscription handlers - handles both add and edit (sync) mode
  const saveSubscriptions = useCallback(async () => {
    if (!newSubDestination) return;

    const dest = availableDestinations.find((d) => d.id === newSubDestination);
    if (!dest) return;

    // Get current subscriptions for this destination
    const existingSubs = subscriptions.filter((s) => s.destination_id === newSubDestination);
    const existingEvents = new Set(existingSubs.map((s) => s.event));

    // Determine what to add and remove
    const eventsToAdd = Array.from(newSubEvents).filter((event) => !existingEvents.has(event));
    const subsToRemove = existingSubs.filter((s) => !newSubEvents.has(s.event));

    // If nothing to do, just close
    if (eventsToAdd.length === 0 && subsToRemove.length === 0) {
      setNewSubEvents(new Set());
      setShowAddSubscription(false);
      setEditingSubscriptionDestId(null);
      return;
    }

    let updatedSubs = [...subscriptions];
    let hasError = false;

    // If we have a flowId, sync to API immediately
    if (flowId) {
      // Remove unchecked subscriptions
      for (const sub of subsToRemove) {
        if (!sub.id.startsWith('temp-')) {
          try {
            await deleteFlowSubscription(flowId, sub.id);
          } catch (err) {
            console.error('Failed to delete subscription:', err);
            hasError = true;
            // Continue with other deletions
          }
        }
        updatedSubs = updatedSubs.filter((s) => s.id !== sub.id);
      }

      // Add new subscriptions
      for (const event of eventsToAdd) {
        try {
          const sub = await createFlowSubscription(flowId, {
            destination_id: newSubDestination,
            event: event,
            enabled: apiDefaults.FlowNotificationSubscriptionCreate.enabled,
          });
          updatedSubs.push({
            id: sub.id,
            destination_id: sub.destination_id,
            destination_name: dest.name,
            event: sub.event,
          });
        } catch (err) {
          console.error('Failed to create subscription:', err);
          hasError = true;
          // Continue with other events
        }
      }

      if (hasError) {
        toast.error('Some subscription changes failed', {
          description: 'Check the console for details. Other changes were saved.',
        });
      }
    } else {
      // No flowId yet - handle locally
      // Remove unchecked
      const removeIds = new Set(subsToRemove.map((s) => s.id));
      updatedSubs = updatedSubs.filter((s) => !removeIds.has(s.id));

      // Add new with temp IDs
      for (const event of eventsToAdd) {
        updatedSubs.push({
          id: `temp-${Date.now()}-${event}`,
          destination_id: newSubDestination,
          destination_name: dest.name,
          event,
        });
      }
    }

    onSubscriptionsChange(updatedSubs);
    setNewSubEvents(new Set());
    setShowAddSubscription(false);
    setEditingSubscriptionDestId(null);
  }, [
    flowId,
    newSubDestination,
    newSubEvents,
    subscriptions,
    availableDestinations,
    onSubscriptionsChange,
  ]);

  // Remove all subscriptions for a destination
  const removeDestinationSubscriptions = useCallback(
    async (destId: string) => {
      const toRemove = subscriptions.filter((s) => s.destination_id === destId);
      let hasError = false;

      // If flowId exists, delete from API
      if (flowId) {
        for (const sub of toRemove) {
          if (!sub.id.startsWith('temp-')) {
            try {
              await deleteFlowSubscription(flowId, sub.id);
            } catch (err) {
              console.error('Failed to delete subscription:', err);
              hasError = true;
              // Continue with other deletions
            }
          }
        }

        if (hasError) {
          toast.error('Some subscriptions could not be deleted', {
            description: 'Check the console for details.',
          });
        }
      }

      onSubscriptionsChange(subscriptions.filter((s) => s.destination_id !== destId));
    },
    [flowId, subscriptions, onSubscriptionsChange],
  );

  // Group subscriptions by destination for display
  const subsByDestination = useMemo(() => {
    const grouped = new Map<string, { name: string; subs: LocalSubscription[] }>();
    for (const sub of subscriptions) {
      if (!grouped.has(sub.destination_id)) {
        grouped.set(sub.destination_id, { name: sub.destination_name, subs: [] });
      }
      grouped.get(sub.destination_id)!.subs.push(sub);
    }
    return grouped;
  }, [subscriptions]);

  const outputEntries = useMemo(() => Object.entries(outputs), [outputs]);
  const updateOutput = useCallback(
    (outputId: string, patch: Partial<FlowOutputDefinition>) => {
      const current = outputs[outputId];
      if (!current) return;
      onOutputsChange({
        ...outputs,
        [outputId]: { ...current, ...patch },
      });
    },
    [outputs, onOutputsChange],
  );
  const addOutput = useCallback(() => {
    let index = Object.keys(outputs).length + 1;
    let outputId = `output_${index}`;
    while (outputs[outputId]) {
      index += 1;
      outputId = `output_${index}`;
    }
    onOutputsChange({
      ...outputs,
      [outputId]: {
        label: outputId,
        type: 'any',
        expression: '',
      },
    });
  }, [outputs, onOutputsChange]);
  const removeOutput = useCallback(
    (outputId: string) => {
      const next = { ...outputs };
      delete next[outputId];
      onOutputsChange(next);
    },
    [outputs, onOutputsChange],
  );
  const renameOutput = useCallback(
    (oldId: string, nextId: string) => {
      const trimmed = nextId.trim();
      if (!trimmed || trimmed === oldId || outputs[trimmed]) return;
      const next: Record<string, FlowOutputDefinition> = {};
      for (const [outputId, outputDef] of Object.entries(outputs)) {
        next[outputId === oldId ? trimmed : outputId] = outputDef;
      }
      onOutputsChange(next);
    },
    [outputs, onOutputsChange],
  );
  const commitOutputRename = useCallback(
    (outputId: string) => {
      const nextId = draftOutputIds[outputId];
      if (nextId != null) {
        const error = getFlowOutputIdError(nextId, outputId, outputs);
        if (error) {
          toast.error('Invalid flow output ID', { description: error });
        } else {
          renameOutput(outputId, nextId);
        }
      }
      setDraftOutputIds((prev) => {
        if (!(outputId in prev)) return prev;
        const next = { ...prev };
        delete next[outputId];
        return next;
      });
    },
    [draftOutputIds, outputs, renameOutput],
  );

  return (
    <div
      className={
        mode === 'tab'
          ? 'h-full bg-background flex flex-col'
          : 'w-80 h-full bg-background border-l shadow-lg flex flex-col'
      }
    >
      {/* Header (sidebar mode only) */}
      {mode === 'sidebar' && (
        <div className="flex items-center justify-between px-3 py-2 border-b">
          <h3 className="font-semibold text-sm">Flow Settings</h3>
          <Button variant="ghost" size="icon" onClick={onClose}>
            <X className="w-4 h-4" />
          </Button>
        </div>
      )}

      {/* Content */}
      <div
        className={
          mode === 'tab'
            ? 'flex-1 overflow-y-auto p-4 space-y-3 w-full'
            : 'flex-1 overflow-y-auto p-3 space-y-3'
        }
      >
        {/* General Section */}
        <div className="space-y-1.5">
          <button
            type="button"
            className="flex items-center gap-2 w-full text-left"
            onClick={() => setGeneralExpanded(!generalExpanded)}
          >
            {generalExpanded ? (
              <ChevronDown className="w-4 h-4" />
            ) : (
              <ChevronRight className="w-4 h-4" />
            )}
            <Settings className="w-4 h-4 text-slate-500" />
            <span className="font-medium text-sm">General</span>
          </button>

          {generalExpanded && (
            <div className="ml-6 space-y-3">
              <div className="space-y-1">
                <Label className="text-xs">Description</Label>
                <textarea
                  value={draftFlowDescription}
                  onChange={(e) => {
                    setDraftFlowDescription(e.target.value);
                    onFlowDescriptionChange(e.target.value);
                  }}
                  placeholder="Enter flow description"
                  disabled={readOnly}
                  rows={3}
                  className="w-full px-3 py-2 text-sm rounded-md border border-input bg-background resize-none focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50"
                />
              </div>

              <div className="space-y-1">
                <Label className="text-xs" htmlFor="flow-tags">
                  Tags
                </Label>
                <TagChipInput
                  id="flow-tags"
                  values={tagsToChips(flowTags)}
                  onChange={(chips) => onFlowTagsChange(chipsToTags(chips))}
                  placeholder="team=netops"
                  disabled={readOnly}
                />
                <p className="text-xs text-muted-foreground">
                  Group and filter the flow list by these. Same key=value tags as devices and sites.
                </p>
              </div>

              <div className="space-y-1.5 pt-2 border-t">
                <button
                  type="button"
                  className="flex items-center gap-1 text-sm font-medium w-full"
                  onClick={() => setGeneralAdvancedExpanded(!generalAdvancedExpanded)}
                >
                  {generalAdvancedExpanded ? (
                    <ChevronDown className="w-4 h-4" />
                  ) : (
                    <ChevronRight className="w-4 h-4" />
                  )}
                  Advanced Options
                </button>

                {generalAdvancedExpanded && (
                  <div className="space-y-3 pl-2">
                    <div className="space-y-1">
                      <Label className="text-xs">Execution Affinity</Label>
                      <p className="text-xs text-muted-foreground">
                        Default worker placement for this flow. Steps can override this
                        individually.
                      </p>
                      <Select
                        value={executionAffinity}
                        onValueChange={(v) => {
                          const next = v as ExecutionAffinity;
                          onExecutionAffinityChange(next);
                          if (next !== 'explicit' && executionWorker) {
                            onExecutionWorkerChange('');
                          }
                        }}
                        disabled={readOnly}
                      >
                        <SelectTrigger className="h-8 text-sm">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="distributed">Distributed (any worker)</SelectItem>
                          <SelectItem value="shared">
                            Shared (one worker, shared workspace)
                          </SelectItem>
                          <SelectItem value="explicit">Explicit (pin to a named worker)</SelectItem>
                        </SelectContent>
                      </Select>
                      {executionAffinity === 'explicit' && (
                        <WorkerCombobox
                          value={executionWorker}
                          onChange={onExecutionWorkerChange}
                          disabled={readOnly}
                          className="h-8 text-sm"
                        />
                      )}
                    </div>

                    <div className="space-y-1">
                      <Label className="text-xs">Default Step Timeout (seconds)</Label>
                      <Input
                        id="flow-step-timeout"
                        type="number"
                        min={1}
                        value={stepTimeoutSeconds ?? ''}
                        onChange={(e) => {
                          const value = e.target.value.trim();
                          const parsed = value === '' ? undefined : Number.parseInt(value, 10);
                          const nextTimeoutSeconds =
                            parsed !== undefined && !Number.isNaN(parsed) && parsed > 0
                              ? parsed
                              : undefined;

                          onStepTimeoutSecondsChange(nextTimeoutSeconds);
                        }}
                        placeholder="Use built-in defaults"
                        disabled={readOnly}
                        className="h-8 text-sm"
                      />
                      <p className="text-xs text-muted-foreground">
                        Leave empty to keep built-in handler defaults. Step-level advanced timeout
                        overrides take precedence when set.
                      </p>
                    </div>

                    <div className="space-y-2 pt-2 border-t">
                      <div className="space-y-0.5">
                        <Label className="text-xs">Run Limits</Label>
                        <p className="text-xs text-muted-foreground">
                          Refuse new runs of this flow once a limit is reached. 0 means no limit.
                          Counted per organization; runs started by another flow (child runs) are
                          exempt.
                        </p>
                      </div>

                      <div className="space-y-1">
                        <Label htmlFor="flow-max-concurrent-runs" className="text-xs font-normal">
                          Max concurrent runs
                        </Label>
                        <Input
                          id="flow-max-concurrent-runs"
                          type="number"
                          min={0}
                          value={runLimits.max_concurrent_runs ?? 0}
                          onChange={(e) =>
                            onRunLimitsChange({
                              ...runLimits,
                              max_concurrent_runs: parseLimit(e.target.value),
                            })
                          }
                          disabled={readOnly}
                          className="h-8 text-sm"
                        />
                        <p className="text-xs text-muted-foreground">
                          Runs still pending, running, paused or awaiting approval count.
                        </p>
                      </div>

                      <div className="grid grid-cols-2 gap-2">
                        <div className="space-y-1">
                          <Label htmlFor="flow-max-runs-window" className="text-xs font-normal">
                            Max runs per window
                          </Label>
                          <Input
                            id="flow-max-runs-window"
                            type="number"
                            min={0}
                            value={runLimits.max_runs_per_window ?? 0}
                            onChange={(e) =>
                              onRunLimitsChange({
                                ...runLimits,
                                max_runs_per_window: parseLimit(e.target.value),
                              })
                            }
                            disabled={readOnly}
                            className="h-8 text-sm"
                          />
                        </div>
                        <div className="space-y-1">
                          <Label htmlFor="flow-run-window-seconds" className="text-xs font-normal">
                            Window (seconds)
                          </Label>
                          <Input
                            id="flow-run-window-seconds"
                            type="number"
                            min={1}
                            max={MAX_LIMIT_SECONDS}
                            value={runLimits.window_seconds ?? 3600}
                            onChange={(e) =>
                              onRunLimitsChange({
                                ...runLimits,
                                window_seconds: parseSeconds(e.target.value, 1, 3600),
                              })
                            }
                            disabled={readOnly || !runLimits.max_runs_per_window}
                            className="h-8 text-sm"
                          />
                        </div>
                      </div>

                      <div className="space-y-1">
                        <Label htmlFor="flow-run-cooldown" className="text-xs font-normal">
                          Cooldown between runs (seconds)
                        </Label>
                        <Input
                          id="flow-run-cooldown"
                          type="number"
                          min={0}
                          max={MAX_LIMIT_SECONDS}
                          value={runLimits.cooldown_seconds ?? 0}
                          onChange={(e) =>
                            onRunLimitsChange({
                              ...runLimits,
                              cooldown_seconds: parseSeconds(e.target.value, 0, 0),
                            })
                          }
                          disabled={readOnly}
                          className="h-8 text-sm"
                        />
                      </div>
                    </div>

                    <div className="space-y-2 pt-2 border-t">
                      <div className="space-y-0.5">
                        <Label className="text-xs">Engine Concurrency</Label>
                        <p className="text-xs text-muted-foreground">
                          How much of this flow the engine runs at the same time.
                        </p>
                      </div>

                      <div className="space-y-1">
                        <Label htmlFor="flow-max-parallelism" className="text-xs font-normal">
                          Max parallel steps
                        </Label>
                        <Input
                          id="flow-max-parallelism"
                          type="number"
                          min={1}
                          max={MAX_PARALLELISM_CEILING}
                          value={graphSettings.max_parallelism ?? ''}
                          onChange={(e) =>
                            onGraphSettingsChange({
                              ...graphSettings,
                              max_parallelism: parseParallelism(e.target.value),
                            })
                          }
                          disabled={readOnly}
                          placeholder={`${DEFAULT_MAX_PARALLELISM} (default)`}
                          className="h-8 text-sm"
                        />
                        <p className="text-xs text-muted-foreground">
                          Step activities this flow&apos;s runs may keep in flight at once — fork
                          branches and parallel loop iterations share this window. Raising it puts
                          more concurrent load on the workers running this flow.
                        </p>
                      </div>
                    </div>

                    <div className="space-y-2 pt-2 border-t">
                      <div className="space-y-0.5">
                        <Label className="text-xs">Egress Policy</Label>
                        <p className="text-xs text-muted-foreground">
                          Outbound network policy for the flow&apos;s steps. container.run steps get
                          a kernel firewall on the sandbox Docker daemon (and may narrow this policy
                          further; widening a step beyond it requires the admin role); worker-side
                          steps (device CLI, probes, monitors) have every target checked against it
                          before connecting.
                        </p>
                      </div>

                      <EgressPolicyEditor
                        value={{
                          mode: egress.mode ?? 'open',
                          allow: egress.allow ?? [],
                          deny: egress.deny ?? [],
                        }}
                        onChange={(patch) => updateEgress(patch as Partial<FlowEgressPolicy>)}
                        disabled={readOnly}
                        idPrefix="flow-egress"
                      />
                    </div>
                  </div>
                )}
              </div>
            </div>
          )}
        </div>

        {/* Targets Section */}
        {parameters !== undefined &&
          (() => {
            // Targets are the contract device fields (routed to related
            // targets); render them from the same source as parameters.
            const targetRoleEntries = Object.entries(parameters).filter(
              ([, field]) => field.routes_to === 'related_targets',
            );
            return (
              <div className="space-y-1.5">
                <button
                  type="button"
                  className="flex items-center gap-2 w-full text-left"
                  onClick={() => setTargetRolesExpanded(!targetRolesExpanded)}
                >
                  {targetRolesExpanded ? (
                    <ChevronDown className="w-4 h-4" />
                  ) : (
                    <ChevronRight className="w-4 h-4" />
                  )}
                  <span className="font-medium text-sm">Targets</span>
                  <span className="ml-auto text-xs text-muted-foreground">
                    {targetRoleEntries.length}
                  </span>
                </button>

                {targetRolesExpanded && (
                  <div className="pl-6 space-y-2">
                    <p className="text-xs text-muted-foreground">
                      Targets are generated from the device fields in the Form Builder graph and
                      can&apos;t be edited here. Add or remove device fields in the Form tab to
                      change them.
                    </p>
                    {targetRoleEntries.length === 0 ? (
                      <p className="text-xs text-muted-foreground italic">
                        No targets defined. This flow can run without device targets. Add a device
                        field in the Form tab if any step should target devices.
                      </p>
                    ) : (
                      targetRoleEntries.map(([fieldId, field]) => {
                        const roleName = field.role || fieldId;
                        return (
                          <div key={fieldId} className="rounded-md border p-2 text-sm">
                            <div className="flex flex-wrap items-center gap-2">
                              <code className="text-xs font-medium">{roleName}</code>
                              {field.required && (
                                <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                                  Required
                                </span>
                              )}
                              {field.multiple && (
                                <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                                  Multiple
                                </span>
                              )}
                            </div>
                            {field.label && field.label !== roleName && (
                              <p className="mt-1 text-xs text-muted-foreground">{field.label}</p>
                            )}
                            <p className="mt-1 text-xs text-muted-foreground">
                              {field.description || 'No description'}
                            </p>
                            {field.default_value !== undefined && field.default_value !== null && (
                              <TargetDeviceDefaultBadges value={field.default_value} />
                            )}
                          </div>
                        );
                      })
                    )}
                  </div>
                )}
              </div>
            );
          })()}

        {/* Parameters Section */}
        {parameters !== undefined &&
          (() => {
            const parameterEntries = Object.entries(parameters).filter(
              ([, field]) => field.routes_to !== 'related_targets',
            );
            return (
              <div className="space-y-1.5">
                <button
                  type="button"
                  className="flex items-center gap-2 w-full text-left"
                  onClick={() => setParametersExpanded(!parametersExpanded)}
                >
                  {parametersExpanded ? (
                    <ChevronDown className="w-4 h-4" />
                  ) : (
                    <ChevronRight className="w-4 h-4" />
                  )}
                  <span className="font-medium text-sm">Parameters</span>
                  <span className="ml-auto text-xs text-muted-foreground">
                    {parameterEntries.length}
                  </span>
                </button>

                {parametersExpanded && (
                  <div className="pl-6 space-y-2">
                    <p className="text-xs text-muted-foreground">
                      Parameters are generated from the fields in the Form Builder graph and
                      can&apos;t be edited here. Add or remove fields in the Form tab to change
                      them.
                    </p>
                    {parameterEntries.length === 0 ? (
                      <p className="text-xs text-muted-foreground italic">
                        No parameters defined. Add input fields in the Form tab to collect values at
                        run time.
                      </p>
                    ) : (
                      parameterEntries.map(([name, param]) => (
                        <div key={name} className="rounded-md border p-2 text-sm">
                          <div className="flex flex-wrap items-center gap-2">
                            <code className="text-xs font-medium">{name}</code>
                            <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                              {param.type}
                            </span>
                            {param.required && (
                              <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                                Required
                              </span>
                            )}
                            {param.multiple && (
                              <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                                Multiple
                              </span>
                            )}
                          </div>
                          {param.label && param.label !== name && (
                            <p className="mt-1 text-xs text-muted-foreground">{param.label}</p>
                          )}
                          <p className="mt-1 text-xs text-muted-foreground">
                            {param.description || 'No description'}
                          </p>
                          {param.default_value !== undefined && param.default_value !== null && (
                            <p className="mt-1 text-xs text-muted-foreground">
                              Default: <code>{JSON.stringify(param.default_value)}</code>
                            </p>
                          )}
                        </div>
                      ))
                    )}
                  </div>
                )}
              </div>
            );
          })()}

        {/* Outputs Section */}
        <div className="space-y-1.5">
          <button
            type="button"
            className="flex items-center gap-2 w-full text-left"
            onClick={() => setOutputsExpanded(!outputsExpanded)}
          >
            {outputsExpanded ? (
              <ChevronDown className="w-4 h-4" />
            ) : (
              <ChevronRight className="w-4 h-4" />
            )}
            <span className="font-medium text-sm">Outputs</span>
            <span className="ml-auto text-xs text-muted-foreground">{outputEntries.length}</span>
          </button>

          {outputsExpanded && (
            <div className="pl-6 space-y-3">
              <div className="flex justify-end">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={addOutput}
                  disabled={readOnly}
                >
                  <Plus className="h-3.5 w-3.5 mr-1" />
                  Add
                </Button>
              </div>
              {outputEntries.length === 0 ? (
                <p className="text-xs text-muted-foreground italic">No outputs defined.</p>
              ) : (
                outputEntries.map(([outputId, outputDef]) => (
                  <div key={outputId} className="rounded-md border p-3 space-y-2">
                    <div className="grid grid-cols-1 gap-2 md:grid-cols-3">
                      <div className="space-y-1">
                        <Label className="text-xs">ID</Label>
                        <Input
                          value={draftOutputIds[outputId] ?? outputId}
                          disabled={readOnly}
                          className="h-8 text-sm"
                          onChange={(event) =>
                            setDraftOutputIds((prev) => ({
                              ...prev,
                              [outputId]: event.target.value,
                            }))
                          }
                          onBlur={() => commitOutputRename(outputId)}
                          onKeyDown={(event) => {
                            if (event.key === 'Enter') {
                              event.preventDefault();
                              event.currentTarget.blur();
                            }
                          }}
                        />
                      </div>
                      <div className="space-y-1">
                        <Label className="text-xs">Label</Label>
                        <Input
                          value={outputDef.label}
                          disabled={readOnly}
                          className="h-8 text-sm"
                          onChange={(event) =>
                            updateOutput(outputId, { label: event.target.value })
                          }
                        />
                      </div>
                      <div className="space-y-1">
                        <Label className="text-xs">Type</Label>
                        <Select
                          value={outputDef.type}
                          disabled={readOnly}
                          onValueChange={(value) =>
                            updateOutput(outputId, {
                              type: value as FlowOutputDefinition['type'],
                            })
                          }
                        >
                          <SelectTrigger className="h-8 text-sm">
                            <SelectValue />
                          </SelectTrigger>
                          <SelectContent>
                            {OUTPUT_TYPE_OPTIONS.map((option) => (
                              <SelectItem key={option.value} value={option.value}>
                                {option.label}
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                      </div>
                    </div>
                    <div className="space-y-1">
                      <Label className="text-xs">Expression</Label>
                      <OutputExpressionInput
                        flowId={flowId}
                        value={outputDef.expression}
                        disabled={readOnly}
                        onChange={(expression) => updateOutput(outputId, { expression })}
                      />
                    </div>
                    <div className="space-y-1">
                      <Label className="text-xs">Description</Label>
                      <Input
                        value={outputDef.description ?? ''}
                        disabled={readOnly}
                        className="h-8 text-sm"
                        onChange={(event) =>
                          updateOutput(outputId, { description: event.target.value || null })
                        }
                      />
                    </div>
                    <div className="flex justify-end">
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        onClick={() => removeOutput(outputId)}
                        disabled={readOnly}
                        aria-label={`Delete output ${outputId}`}
                        title={`Delete output ${outputId}`}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  </div>
                ))
              )}
            </div>
          )}
        </div>

        {/* Notification Subscriptions Section */}
        <div className="space-y-1.5">
          <button
            type="button"
            className="flex items-center gap-2 w-full text-left"
            onClick={() => setSubscriptionsExpanded(!subscriptionsExpanded)}
          >
            {subscriptionsExpanded ? (
              <ChevronDown className="w-4 h-4" />
            ) : (
              <ChevronRight className="w-4 h-4" />
            )}
            <Bell className="w-4 h-4 text-amber-500" />
            <span className="font-medium text-sm">Notifications</span>
            <span className="ml-auto text-xs text-muted-foreground">{subscriptions.length}</span>
          </button>

          {subscriptionsExpanded && (
            <div className="pl-6 space-y-3">
              <p className="text-xs text-muted-foreground">
                Send notifications to destinations when flow events occur.
              </p>

              {/* Existing subscriptions grouped by destination - hide if currently editing that specific destination */}
              {Array.from(subsByDestination.entries())
                .filter(
                  ([destId]) => !(showAddSubscription && editingSubscriptionDestId === destId),
                )
                .map(([destId, { name, subs }]) => (
                  <div key={destId} className="p-2 bg-muted/50 rounded text-sm space-y-1">
                    <div className="flex items-center justify-between">
                      <div className="font-medium text-xs">{name}</div>
                      {!readOnly && (
                        <div className="flex items-center gap-1">
                          <Button
                            variant="ghost"
                            size="icon"
                            className="h-5 w-5"
                            onClick={() => {
                              setNewSubDestination(destId);
                              setEditingSubscriptionDestId(destId); // Mark as editing this destination
                              // Pre-select existing events for this destination
                              const existingEvents = new Set(
                                subs.map((s) => s.event),
                              ) as Set<NotificationEvent>;
                              setNewSubEvents(existingEvents);
                              setShowAddSubscription(true);
                            }}
                            title="Edit events for this destination"
                          >
                            <Pencil className="w-3 h-3" />
                          </Button>
                          <Button
                            variant="ghost"
                            size="icon"
                            className="h-5 w-5"
                            onClick={() => removeDestinationSubscriptions(destId)}
                            title="Remove all notifications for this destination"
                          >
                            <Trash2 className="w-3 h-3" />
                          </Button>
                        </div>
                      )}
                    </div>
                    <div className="flex flex-wrap gap-1">
                      {subs.map((sub) => (
                        <span
                          key={sub.id}
                          className="inline-flex items-center gap-1 px-2 py-0.5 bg-background rounded text-xs"
                        >
                          {sub.event}
                        </span>
                      ))}
                    </div>
                  </div>
                ))}

              {subscriptions.length === 0 && !showAddSubscription && (
                <p className="text-xs text-muted-foreground italic">No notifications configured</p>
              )}

              {/* Add subscription form */}
              {!readOnly && !showAddSubscription && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => setShowAddSubscription(true)}
                  disabled={availableDestinations.filter((d) => d.enabled).length === 0}
                >
                  <Plus className="w-3 h-3 mr-1" />
                  Add Notification
                </Button>
              )}

              {!readOnly && showAddSubscription && (
                <div className="space-y-1.5 p-2 border rounded">
                  <div className="space-y-1">
                    <Label className="text-xs">Destination</Label>
                    <Select
                      value={newSubDestination}
                      onValueChange={setNewSubDestination}
                      disabled={editingSubscriptionDestId !== null}
                    >
                      <SelectTrigger className="h-8">
                        <SelectValue placeholder="Select destination" />
                      </SelectTrigger>
                      <SelectContent>
                        {availableDestinations
                          .filter((d) => d.enabled)
                          .map((d) => (
                            <SelectItem key={d.id} value={d.id}>
                              {d.name} ({d.type})
                            </SelectItem>
                          ))}
                      </SelectContent>
                    </Select>
                  </div>

                  <div className="space-y-1">
                    <div className="flex items-center justify-between">
                      <Label className="text-xs">Events</Label>
                      <div className="flex gap-1">
                        <button
                          type="button"
                          className="text-xs text-primary hover:underline"
                          onClick={() => {
                            // Select ALL events
                            setNewSubEvents(new Set(NOTIFICATION_EVENTS.map((e) => e.value)));
                          }}
                        >
                          All
                        </button>
                        <span className="text-xs text-muted-foreground">|</span>
                        <button
                          type="button"
                          className="text-xs text-primary hover:underline"
                          onClick={() => setNewSubEvents(new Set())}
                        >
                          None
                        </button>
                      </div>
                    </div>

                    <div className="grid grid-cols-1 gap-2 text-xs">
                      {['Run', 'Approval'].map((group) => {
                        const groupEvents = NOTIFICATION_EVENTS.filter((e) => e.group === group);
                        if (groupEvents.length === 0) return null;

                        return (
                          <div key={group} className="space-y-1">
                            <span className="font-medium text-muted-foreground uppercase text-[10px]">
                              {group}
                            </span>
                            <div className="flex flex-wrap gap-1">
                              {groupEvents.map((e) => (
                                <button
                                  key={e.value}
                                  type="button"
                                  className={`inline-flex items-center gap-1 px-2 py-0.5 rounded cursor-pointer text-xs ${
                                    newSubEvents.has(e.value)
                                      ? 'bg-primary text-primary-foreground'
                                      : 'bg-muted hover:bg-muted/80'
                                  }`}
                                  onClick={() => {
                                    setNewSubEvents((prev) => {
                                      const next = new Set(prev);
                                      if (next.has(e.value)) {
                                        next.delete(e.value);
                                      } else {
                                        next.add(e.value);
                                      }
                                      return next;
                                    });
                                  }}
                                >
                                  {e.label}
                                </button>
                              ))}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  </div>

                  <div className="flex gap-2">
                    {(() => {
                      const isEditing = subscriptions.some(
                        (s) => s.destination_id === newSubDestination,
                      );
                      // When editing, allow 0 events (to clear all). When adding, require at least 1
                      const canSave = newSubDestination && (isEditing || newSubEvents.size > 0);
                      return (
                        <Button size="sm" onClick={saveSubscriptions} disabled={!canSave}>
                          {isEditing ? `Save (${newSubEvents.size})` : `Add (${newSubEvents.size})`}
                        </Button>
                      );
                    })()}
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => {
                        setShowAddSubscription(false);
                        setNewSubEvents(new Set());
                        setEditingSubscriptionDestId(null);
                      }}
                    >
                      Cancel
                    </Button>
                  </div>
                </div>
              )}

              {availableDestinations.filter((d) => d.enabled).length === 0 && (
                <p className="text-xs text-muted-foreground italic">
                  No notification destinations available. Configure them in Settings.
                </p>
              )}
            </div>
          )}
        </div>

        {/* Notification Template Section */}
        <div className="space-y-1.5">
          <button
            type="button"
            className="flex items-center gap-2 w-full text-left"
            onClick={() => setNotificationTemplatesExpanded(!notificationTemplatesExpanded)}
          >
            {notificationTemplatesExpanded ? (
              <ChevronDown className="w-4 h-4" />
            ) : (
              <ChevronRight className="w-4 h-4" />
            )}
            <Bell className="w-4 h-4 text-amber-500" />
            <span className="font-medium text-sm">Notification Template</span>
          </button>

          {notificationTemplatesExpanded && (
            <div className="space-y-3 pl-6">
              <p className="text-xs text-muted-foreground">
                Title and body for run-event notifications sent to this flow&apos;s destinations.
                Leave as-is to use the defaults; overrides are saved with the flow.
              </p>

              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-3">
                  <Label htmlFor="flow-notification-title-template">Title template</Label>
                  {!readOnly && (
                    <div className="flex items-center gap-1">
                      <VariablePicker
                        context="notification_template"
                        disabled={notifDefaultsLoading}
                        onInsert={(text) =>
                          insertNotifTemplate(
                            'title',
                            notifTitleRef.current,
                            notifTitleValue,
                            defaultNotifTitle,
                            text,
                          )
                        }
                      />
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        disabled={notifDefaultsLoading || notificationTemplates.title === undefined}
                        onClick={() =>
                          updateNotifTemplate('title', defaultNotifTitle, defaultNotifTitle)
                        }
                      >
                        Reset
                      </Button>
                    </div>
                  )}
                </div>
                <Input
                  ref={notifTitleRef}
                  id="flow-notification-title-template"
                  value={notifTitleValue}
                  disabled={readOnly || notifDefaultsLoading}
                  onChange={(e) => updateNotifTemplate('title', e.target.value, defaultNotifTitle)}
                  className="font-mono text-xs"
                />
              </div>

              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-3">
                  <Label htmlFor="flow-notification-body-template">Body template</Label>
                  {!readOnly && (
                    <div className="flex items-center gap-1">
                      <VariablePicker
                        context="notification_template"
                        disabled={notifDefaultsLoading}
                        onInsert={(text) =>
                          insertNotifTemplate(
                            'body',
                            notifBodyRef.current,
                            notifBodyValue,
                            defaultNotifBody,
                            text,
                          )
                        }
                      />
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        disabled={notifDefaultsLoading || notificationTemplates.body === undefined}
                        onClick={() =>
                          updateNotifTemplate('body', defaultNotifBody, defaultNotifBody)
                        }
                      >
                        Reset
                      </Button>
                    </div>
                  )}
                </div>
                <Textarea
                  ref={notifBodyRef}
                  id="flow-notification-body-template"
                  value={notifBodyValue}
                  disabled={readOnly || notifDefaultsLoading}
                  onChange={(e) => updateNotifTemplate('body', e.target.value, defaultNotifBody)}
                  rows={16}
                  className="font-mono text-xs"
                />
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

function OutputExpressionInput({
  flowId,
  value,
  disabled,
  onChange,
}: {
  flowId?: string;
  value: string;
  disabled?: boolean;
  onChange: (value: string) => void;
}) {
  const ref = useRef<HTMLInputElement>(null);

  return (
    <div className="flex items-center gap-2">
      <Input
        ref={ref}
        value={value}
        disabled={disabled}
        className="h-8 flex-1 text-sm"
        onChange={(event) => onChange(event.target.value)}
      />
      <VariablePicker
        flowId={flowId}
        context="flow"
        disabled={disabled}
        onInsert={(text) => {
          const { value: next, cursorPos } = insertAtCursor(ref.current, value, text);
          onChange(next);
          requestAnimationFrame(() => {
            ref.current?.focus();
            ref.current?.setSelectionRange(cursorPos, cursorPos);
          });
        }}
      />
    </div>
  );
}
