// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ScheduleForm Page - Create/Edit/Duplicate schedules
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useParams, useNavigate, useLocation } from 'react-router-dom';
import { Clock, Settings, AlertCircle, Info } from 'lucide-react';
import cronstrue from 'cronstrue';
import {
  useSchedule,
  useCreateSchedule,
  useUpdateSchedule,
  useFlows,
  useInterfaceGraph,
} from '@/lib/queries';
import { getFlowVersions } from '@/api/client';
import type { ScheduleType } from '@/api/contract';
import { apiDefaults } from '@/api/contract';
import { PageHeader } from '@/layout/PageHeader';
import { Button } from '@/components/ui/button';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { ErrorBanner } from '@/components/ui/error-banner';
import { EmptyState } from '@/components/EmptyState';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { collectContractIssues, contractValuesToSubmit } from './FlowInterfaceBuilder/validation';
import { RuntimeFormRenderer } from './FlowInterfaceBuilder/RuntimeFormRenderer';

const SCHEDULE_TYPES: { value: ScheduleType; label: string }[] = [
  { value: 'one_time', label: 'One-time' },
  { value: 'recurring', label: 'Recurring' },
];

const CADENCE_TYPES = [
  { value: 'interval', label: 'Interval' },
  { value: 'cron', label: 'Cron expression' },
];

/**
 * Unsupported cron shortcuts (system-level, not time-based).
 * cronstrue accepts @reboot but it's not valid for scheduled jobs.
 */
const UNSUPPORTED_CRON_SHORTCUTS = ['@reboot'];

type Mode = 'create' | 'edit' | 'duplicate';

export default function ScheduleForm() {
  const { scheduleId } = useParams<{ scheduleId: string }>();
  const location = useLocation();
  const navigate = useNavigate();

  // Determine mode from URL
  const mode: Mode = location.pathname.includes('/edit')
    ? 'edit'
    : location.pathname.includes('/duplicate')
      ? 'duplicate'
      : 'create';
  const isEditing = mode === 'edit';

  const { data: schedule, isLoading: scheduleLoading } = useSchedule(
    mode !== 'create' && scheduleId ? scheduleId : '',
  );
  const { data: flows = [], error: flowsError, isLoading: flowsLoading } = useFlows();

  const createSchedule = useCreateSchedule();
  const updateSchedule = useUpdateSchedule();

  // Form state
  const [name, setName] = useState('');
  // Create mode accepts a ?flowId= prefill (e.g. from a flow's trigger panel).
  // Seeded in the initializer so the dirty-state baseline includes it.
  const [selectedFlowId, setSelectedFlowId] = useState(() =>
    mode === 'create' ? (new URLSearchParams(location.search).get('flowId') ?? '') : '',
  );
  const [availableVersions, setAvailableVersions] = useState<
    Array<{ version: number; message: string | null }>
  >([]);
  const [selectedVersion, setSelectedVersion] = useState<number | null>(null);
  const [scheduleType, setScheduleType] = useState<ScheduleType>('one_time');
  const [cadenceType, setCadenceType] = useState('interval');
  const [runAt, setRunAt] = useState('');
  const [intervalSeconds, setIntervalSeconds] = useState('300');
  const [cronExpression, setCronExpression] = useState('0 * * * *');
  const [cronError, setCronError] = useState<string | null>(null);
  const [contractValues, setContractValues] = useState<Record<string, unknown>>({});
  const [relatedTargets, setRelatedTargets] = useState<Record<string, string[]>>({});
  const [formInitialized, setFormInitialized] = useState(false);
  const [loadingVersions, setLoadingVersions] = useState(false);
  const [versionsError, setVersionsError] = useState<string | null>(null);

  const {
    data: interfaceGraphData,
    isLoading: interfaceGraphLoading,
    error: interfaceGraphError,
  } = useInterfaceGraph(selectedFlowId || undefined, selectedVersion);
  const compiledContract = interfaceGraphData?.compiled_contract ?? null;
  // A window is a fixed pair of dates: a schedule replays them on every run.
  const hasWindowField = Object.values(compiledContract?.fields ?? {}).some(
    (field) => field.type === 'core.time_window',
  );

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({
        name,
        selectedFlowId,
        selectedVersion,
        scheduleType,
        cadenceType,
        runAt,
        intervalSeconds,
        cronExpression,
        contractValues,
        relatedTargets,
      }),
    [
      cadenceType,
      cronExpression,
      contractValues,
      intervalSeconds,
      name,
      relatedTargets,
      runAt,
      scheduleType,
      selectedFlowId,
      selectedVersion,
    ],
  );
  const isDirty = useFormDirtyState(formSnapshot, {
    isReady: mode === 'create' || formInitialized,
    resetKey: `${mode}:${scheduleId ?? 'new'}:${location.key}`,
  });
  const detailPath = scheduleId ? `/schedules/${scheduleId}` : '/schedules';
  const cancelPath = mode === 'create' ? '/schedules' : detailPath;
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${scheduleId ?? 'new'}:${location.key}`,
  });

  // Reset edit-session initialization for each navigation attempt to this form
  useEffect(() => {
    setFormInitialized(false);
    setValidationErrors([]);
  }, [location.key, scheduleId]);

  // Validate and generate human-readable cron explanation using cronstrue
  // cronstrue natively supports @yearly, @daily, @hourly, etc. shortcuts
  const cronValidation = useMemo((): { text: string | null; error: string | null } => {
    const trimmed = cronExpression.trim();
    if (!trimmed) return { text: null, error: null };

    // Reject unsupported shortcuts (cronstrue accepts @reboot but we don't)
    if (UNSUPPORTED_CRON_SHORTCUTS.includes(trimmed.toLowerCase())) {
      return { text: null, error: `'${trimmed}' is not supported for scheduled jobs` };
    }

    // Reject expressions with more or fewer than 5 fields
    // 6-field with seconds or 7-field with year are not supported
    const parts = trimmed.split(/\s+/);
    if (parts.length !== 5 && !trimmed.startsWith('@')) {
      return {
        text: null,
        error: `Expected 5 fields (minute hour day month weekday), got ${parts.length}`,
      };
    }

    // Reject ? character (cronstrue accepts but cronsim/scheduler does not)
    if (trimmed.includes('?')) {
      return {
        text: null,
        error: "'?' is not supported. Use '*' for 'any value'",
      };
    }

    // Reject W modifier with number (e.g., 15W, 1W) - cronstrue accepts but cronsim doesn't
    // This is a Quartz-specific extension for "nearest weekday"
    if (/\d+W\b/i.test(trimmed)) {
      return {
        text: null,
        error: "'W' modifier (nearest weekday) is not supported. Use explicit day numbers",
      };
    }

    // Reject W before number or WL (e.g., W1, WL) - cronstrue accepts but cronsim doesn't
    if (/W\d|WL/i.test(trimmed)) {
      return {
        text: null,
        error: "'W' modifier is not supported. Use explicit day numbers or 'LW' for last weekday",
      };
    }

    // Reject L-offset patterns (e.g., L-5, L-1) - cronstrue accepts but cronsim doesn't
    if (/L-\d+/i.test(trimmed)) {
      return {
        text: null,
        error: "'L-N' (offset from last day) is not supported. Use 'L' for last day",
      };
    }

    // Reject LW+number patterns (e.g., LW2) - cronstrue accepts but cronsim doesn't
    // Only plain LW (last weekday of month) is supported
    if (/LW\d/i.test(trimmed)) {
      return {
        text: null,
        error: "'LW' with a number is not supported. Use 'LW' alone for last weekday of month",
      };
    }

    // Reject named day + L patterns (e.g., THUL, SUNL) - cronstrue accepts but cronsim doesn't
    // Use numeric format like 0L (last Sunday) or 4L (last Thursday) instead
    if (/[A-Z]{3}L\b/i.test(trimmed)) {
      return {
        text: null,
        error:
          'Named weekday with L (e.g., THUL) is not supported. Use numeric format like 4L for last Thursday',
      };
    }

    try {
      // Explicit options for consistency with cronsim backend:
      // - dayOfWeekStartIndexZero: Sunday = 0 (standard cron)
      // - monthStartIndexZero: false = January is 1 (standard cron)
      // - throwExceptionOnParseError: ensure invalid expressions are caught
      // - use24HourTimeFormat: display in 24h format
      // - verbose: clearer explanation text
      // - logicalAndDayFields: false = OR logic for day-of-month + day-of-week (standard cron)
      //   Note: logicalAndDayFields works at runtime but is missing from @types/cronstrue
      const text = cronstrue.toString(trimmed, {
        use24HourTimeFormat: true,
        throwExceptionOnParseError: true,
        dayOfWeekStartIndexZero: true,
        monthStartIndexZero: false,
        verbose: true,
        logicalAndDayFields: false,
      } as Parameters<typeof cronstrue.toString>[1]);
      return { text, error: null };
    } catch {
      return { text: null, error: 'Invalid cron expression' };
    }
  }, [cronExpression]);

  const selectedFlow = flows.find((flow) => flow.id === selectedFlowId);

  const selectedFlowNeedsCommit = selectedFlowId !== '' && selectedFlow?.committed_version == null;
  const interfaceContractBlocked =
    selectedFlowId !== '' &&
    !selectedFlowNeedsCommit &&
    (loadingVersions || selectedVersion === null || interfaceGraphLoading || !!interfaceGraphError);

  // Old schedules may still carry device selections in related_targets_json.
  // Hydrate matching form-backed device fields so an edit can save them into
  // params_json and clear the legacy snapshot.
  useEffect(() => {
    if (!compiledContract) return;
    const deviceFields = Object.entries(compiledContract.fields ?? {}).filter(
      ([, f]) => f.routes_to === 'related_targets',
    );
    if (deviceFields.length === 0) return;

    setContractValues((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const [fieldId, field] of deviceFields) {
        const role = field.role || fieldId;
        const ids = relatedTargets[role];
        if (ids && ids.length > 0 && next[fieldId] === undefined) {
          next[fieldId] = field.multiple ? ids : ids[0];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [compiledContract, relatedTargets]);

  const handleFlowSelect = useCallback(async (flowId: string) => {
    setSelectedFlowId(flowId);
    setSelectedVersion(null);
    setAvailableVersions([]);
    setContractValues({});
    setRelatedTargets({});
    if (!flowId) return;
    setLoadingVersions(true);
    setVersionsError(null);
    try {
      const versions = await getFlowVersions(flowId);
      setAvailableVersions(versions);
      if (versions.length > 0) {
        setSelectedVersion(versions[0].version);
      }
    } catch {
      setAvailableVersions([]);
      setVersionsError('Failed to load flow versions. Try selecting the flow again.');
    } finally {
      setLoadingVersions(false);
    }
  }, []);

  // Load versions for a ?flowId= prefill. Unlike a user selection, no version
  // is auto-picked: the snapshot fields stay at their baseline so the form
  // does not start out dirty.
  const prefillVersionsLoadedRef = useRef(false);
  useEffect(() => {
    if (mode !== 'create' || !selectedFlowId || prefillVersionsLoadedRef.current) return;
    prefillVersionsLoadedRef.current = true;
    let cancelled = false;
    setLoadingVersions(true);
    setVersionsError(null);
    getFlowVersions(selectedFlowId)
      .then((versions) => {
        if (!cancelled) setAvailableVersions(versions);
      })
      .catch(() => {
        if (!cancelled) {
          setAvailableVersions([]);
          setVersionsError('Failed to load flow versions. Try selecting the flow again.');
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingVersions(false);
      });
    return () => {
      cancelled = true;
    };
  }, [mode, selectedFlowId]);

  // Initialize form from schedule data (for edit/duplicate)
  // Wait for flows to be loaded before initializing to ensure flow selector works
  useEffect(() => {
    if (mode === 'create' || !schedule || formInitialized || flowsLoading) return;

    const currentSchedule = schedule;

    let cancelled = false;

    async function initializeForm() {
      setName(mode === 'duplicate' ? `${currentSchedule.name} (copy)` : currentSchedule.name);
      setScheduleType(currentSchedule.schedule_type);

      if (currentSchedule.schedule_type === 'one_time' && currentSchedule.run_at) {
        // Convert UTC time to datetime-local format (no timezone adjustment needed)
        const utcIso = new Date(currentSchedule.run_at).toISOString().slice(0, 16);
        setRunAt(utcIso);
      }

      if (currentSchedule.cron_expression) {
        setCadenceType('cron');
        setCronExpression(currentSchedule.cron_expression);
      } else if (currentSchedule.interval_seconds) {
        setCadenceType('interval');
        setIntervalSeconds(String(currentSchedule.interval_seconds));
      }

      setRelatedTargets((currentSchedule.related_targets_json as Record<string, string[]>) || {});
      setContractValues((currentSchedule.params_json as Record<string, unknown>) || {});

      if (currentSchedule.flow_id) {
        setSelectedFlowId(currentSchedule.flow_id);
        setLoadingVersions(true);
        setVersionsError(null);
        try {
          const versions = await getFlowVersions(currentSchedule.flow_id);
          if (cancelled) return;
          setAvailableVersions(versions);
          setSelectedVersion(
            currentSchedule.flow_definition_version ?? versions[0]?.version ?? null,
          );
        } catch {
          if (!cancelled) {
            setAvailableVersions([]);
            setVersionsError('Failed to load flow versions.');
          }
        } finally {
          if (!cancelled) {
            setLoadingVersions(false);
          }
        }
      }

      if (!cancelled) {
        setFormInitialized(true);
      }
    }

    void initializeForm();

    return () => {
      cancelled = true;
    };
  }, [mode, schedule, formInitialized, flowsLoading]);

  // Form-level validation errors (set on submit)
  const [validationErrors, setValidationErrors] = useState<string[]>([]);
  // Counts the submits a problem stopped, so the form turns its hints into errors.
  const [submitAttempt, setSubmitAttempt] = useState(0);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const errors: string[] = [];

    if (!name.trim()) errors.push('Schedule name is required.');
    if (!selectedFlowId) errors.push('A flow must be selected.');
    if (selectedFlowNeedsCommit) {
      errors.push(
        'Selected flow has no committed version. Commit the flow before creating a schedule.',
      );
    }
    if (interfaceContractBlocked) {
      errors.push(
        interfaceGraphError
          ? 'Flow parameters could not be loaded. Refresh or reselect the flow version before saving this schedule.'
          : 'Flow parameters are still loading. Wait for the selected version to finish loading.',
      );
    }
    if (scheduleType === 'one_time' && !runAt)
      errors.push('Run-at time is required for one-time schedules.');

    // Validate cron expression using cronstrue
    if (scheduleType === 'recurring' && cadenceType === 'cron') {
      if (cronValidation.error) {
        setCronError(cronValidation.error);
        errors.push('Cron expression is invalid.');
      } else {
        setCronError(null);
      }
    }

    if (compiledContract) {
      // Shared with RunFlowForm + the Start Run gate: honors enabled_when and
      // surfaces field-rule failures, so schedules can't accept values the run
      // path would reject.
      for (const issue of collectContractIssues(compiledContract, contractValues)) {
        errors.push(...issue.messages);
      }
    }

    if (errors.length > 0) {
      setValidationErrors(errors);
      setSubmitAttempt((count) => count + 1);
      return;
    }
    setValidationErrors([]);

    // Untouched template defaults stay out, so each firing applies the author's.
    const params = compiledContract
      ? contractValuesToSubmit(compiledContract, contractValues)
      : contractValues;

    if (mode === 'edit' && scheduleId) {
      await updateSchedule.mutateAsync({
        id: scheduleId,
        payload: {
          name: name.trim(),
          version: selectedVersion ?? null,
          run_at: scheduleType === 'one_time' && runAt ? new Date(runAt + 'Z').toISOString() : null,
          interval_seconds:
            scheduleType === 'recurring' && cadenceType === 'interval'
              ? Number(intervalSeconds)
              : null,
          cron_expression:
            scheduleType === 'recurring' && cadenceType === 'cron' ? cronExpression : null,
          related_targets: {},
          params,
        },
      });
      allowNextNavigation(() => navigate(detailPath));
    } else {
      const created = await createSchedule.mutateAsync({
        name: name.trim(),
        flow_id: selectedFlowId,
        version: selectedVersion ?? undefined,
        schedule_type: scheduleType,
        run_at: scheduleType === 'one_time' ? new Date(runAt + 'Z').toISOString() : undefined,
        interval_seconds:
          scheduleType === 'recurring' && cadenceType === 'interval'
            ? Number(intervalSeconds)
            : undefined,
        cron_expression:
          scheduleType === 'recurring' && cadenceType === 'cron' ? cronExpression : undefined,
        timezone: apiDefaults.ScheduleCreate.timezone,
        related_targets: {},
        params,
        enabled: apiDefaults.ScheduleCreate.enabled,
      });
      allowNextNavigation(() => navigate(`/schedules/${created.id}`));
    }
  };

  const waitingForFormInitialization =
    !!schedule && !formInitialized && !flowsLoading && !flowsError;
  const isLoading = mode !== 'create' && (scheduleLoading || waitingForFormInitialization);
  const isPending = createSchedule.isPending || updateSchedule.isPending;

  const actionWord = mode === 'edit' ? 'Edit' : mode === 'duplicate' ? 'Duplicate' : 'New';

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <PageHeader
        titleAction={actionWord}
        titleEntity="Schedule"
        itemName={mode === 'edit' && schedule ? schedule.name : undefined}
        backTo={{ label: 'Schedules', to: '/schedules' }}
      />

      {/* Error banner for mutation errors */}
      {(createSchedule.error || updateSchedule.error) && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive flex items-center gap-2">
          <AlertCircle className="h-4 w-4 flex-shrink-0" />
          {createSchedule.error instanceof Error
            ? createSchedule.error.message
            : updateSchedule.error instanceof Error
              ? updateSchedule.error.message
              : 'Failed to save schedule'}
        </div>
      )}

      {/* Error banner for data loading errors */}
      {flowsError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive flex items-center gap-2">
          <AlertCircle className="h-4 w-4 flex-shrink-0" />
          Failed to load flows.
        </div>
      )}

      {/* Validation errors */}
      {validationErrors.length > 0 && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          <div className="flex items-center gap-2 mb-1">
            <AlertCircle className="h-4 w-4 flex-shrink-0" />
            <span className="font-medium">Please fix the following errors:</span>
          </div>
          <ul className="list-disc list-inside pl-6">
            {validationErrors.map((err) => (
              <li key={err}>{err}</li>
            ))}
          </ul>
        </div>
      )}

      <form
        onSubmit={handleSubmit}
        // A required input the browser checks itself stops the submit before
        // handleSubmit runs: that is a refused attempt too.
        onInvalidCapture={() => setSubmitAttempt((count) => count + 1)}
        className="space-y-3"
      >
        <div className="grid gap-4 md:grid-cols-2">
          {/* Basic Info */}
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <Settings className="h-5 w-5" />
                Basic Information
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="space-y-1.5">
                <Label>
                  Schedule name <span className="text-destructive">*</span>
                </Label>
                <Input
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="Enter schedule name"
                  maxLength={255}
                  required
                />
              </div>

              <div className="space-y-1.5">
                <Label>
                  Flow <span className="text-destructive">*</span>
                </Label>
                <Select
                  value={selectedFlowId}
                  onValueChange={handleFlowSelect}
                  disabled={mode === 'edit'}
                >
                  <SelectTrigger>
                    <SelectValue placeholder="Select a flow..." />
                  </SelectTrigger>
                  <SelectContent>
                    {flows.map((flow) => {
                      const versionLabel =
                        flow.committed_version != null
                          ? `v${flow.committed_version}`
                          : 'No committed version';
                      return (
                        <SelectItem key={flow.id} value={flow.id}>
                          {flow.name} ({versionLabel})
                        </SelectItem>
                      );
                    })}
                  </SelectContent>
                </Select>
              </div>

              {selectedFlowId && (
                <div className="space-y-1.5">
                  <Label>Version</Label>
                  {loadingVersions ? (
                    <div className="text-sm text-muted-foreground">Loading versions...</div>
                  ) : availableVersions.length > 0 ? (
                    <Select
                      value={selectedVersion?.toString() || ''}
                      onValueChange={(val) => {
                        // A different version has a different contract; drop any
                        // values entered against the previous one.
                        setSelectedVersion(val ? parseInt(val, 10) : null);
                        setContractValues({});
                        setRelatedTargets({});
                      }}
                    >
                      <SelectTrigger>
                        <SelectValue placeholder="Select version..." />
                      </SelectTrigger>
                      <SelectContent>
                        {availableVersions.map((version) => (
                          <SelectItem key={version.version} value={version.version.toString()}>
                            v{version.version} - {version.message || 'No message'}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  ) : (
                    <div className="text-sm text-muted-foreground italic">
                      {selectedFlowNeedsCommit
                        ? 'Commit this flow before creating a schedule.'
                        : 'No committed versions available.'}
                    </div>
                  )}
                </div>
              )}
            </CardContent>
          </Card>

          {/* Schedule Timing */}
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <Clock className="h-5 w-5" />
                Schedule Timing
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="space-y-1.5">
                <Label>Schedule type</Label>
                <Select
                  value={scheduleType}
                  onValueChange={(value) => setScheduleType(value as ScheduleType)}
                  disabled={mode === 'edit'}
                >
                  <SelectTrigger>
                    <SelectValue placeholder="Select schedule type..." />
                  </SelectTrigger>
                  <SelectContent>
                    {SCHEDULE_TYPES.map((option) => (
                      <SelectItem key={option.value} value={option.value}>
                        {option.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              {scheduleType === 'one_time' ? (
                <div className="space-y-1.5">
                  <Label>Run at (UTC)</Label>
                  <Input
                    type="datetime-local"
                    value={runAt}
                    onChange={(e) => setRunAt(e.target.value)}
                    required
                  />
                  <p className="text-xs text-muted-foreground">
                    Enter time in UTC. Your local timezone is UTC
                    {new Date().getTimezoneOffset() <= 0 ? '+' : '-'}
                    {Math.abs(Math.floor(new Date().getTimezoneOffset() / 60))}.
                  </p>
                </div>
              ) : (
                <>
                  <div className="space-y-1.5">
                    <Label>Cadence type</Label>
                    <Select value={cadenceType} onValueChange={setCadenceType}>
                      <SelectTrigger>
                        <SelectValue placeholder="Select cadence..." />
                      </SelectTrigger>
                      <SelectContent>
                        {CADENCE_TYPES.map((option) => (
                          <SelectItem key={option.value} value={option.value}>
                            {option.label}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>

                  {cadenceType === 'interval' ? (
                    <div className="space-y-1.5">
                      <Label>Interval seconds</Label>
                      <Input
                        type="number"
                        min={60}
                        value={intervalSeconds}
                        onChange={(e) => setIntervalSeconds(e.target.value)}
                        required
                      />
                    </div>
                  ) : (
                    <div className="space-y-1.5">
                      <Label>Cron expression</Label>
                      <Input
                        value={cronExpression}
                        onChange={(e) => {
                          setCronExpression(e.target.value);
                          setCronError(null);
                        }}
                        placeholder="0 * * * *"
                        required
                        className={cronValidation.error || cronError ? 'border-destructive' : ''}
                      />
                      {(cronValidation.error || cronError) && (
                        <p className="text-xs text-destructive">
                          {cronValidation.error || cronError}
                        </p>
                      )}
                      {cronValidation.text && !cronValidation.error && !cronError && (
                        <div className="flex items-center gap-2 text-sm text-primary bg-primary/10 rounded-md px-3 py-2">
                          <Info className="h-4 w-4 flex-shrink-0" />
                          <span>{cronValidation.text} (UTC)</span>
                        </div>
                      )}
                      <div className="text-xs text-muted-foreground space-y-1">
                        <p className="font-medium">
                          Format: <code className="bg-muted px-1 rounded">minute</code>{' '}
                          <code className="bg-muted px-1 rounded">hour</code>{' '}
                          <code className="bg-muted px-1 rounded">day</code>{' '}
                          <code className="bg-muted px-1 rounded">month</code>{' '}
                          <code className="bg-muted px-1 rounded">weekday</code> (UTC)
                        </p>
                        <p>
                          • <code className="bg-muted px-1 rounded">*</code> any,{' '}
                          <code className="bg-muted px-1 rounded">*/N</code> every N,{' '}
                          <code className="bg-muted px-1 rounded">1-5</code> range,{' '}
                          <code className="bg-muted px-1 rounded">1,3,5</code> list
                        </p>
                        <p>
                          • <code className="bg-muted px-1 rounded">L</code> last day,{' '}
                          <code className="bg-muted px-1 rounded">LW</code> last weekday,{' '}
                          <code className="bg-muted px-1 rounded">4L</code> last Thursday,{' '}
                          <code className="bg-muted px-1 rounded">1#2</code> 2nd Monday
                        </p>
                        <p className="pt-1">Examples:</p>
                        <ul className="list-disc list-inside pl-2">
                          <li>
                            <code className="bg-muted px-1 rounded">0 * * * *</code> – every hour
                          </li>
                          <li>
                            <code className="bg-muted px-1 rounded">*/15 * * * *</code> – every 15
                            min
                          </li>
                          <li>
                            <code className="bg-muted px-1 rounded">0 9 * * 1-5</code> – 9am
                            weekdays
                          </li>
                          <li>
                            <code className="bg-muted px-1 rounded">0 0 L * *</code> – last day of
                            month
                          </li>
                          <li>
                            <code className="bg-muted px-1 rounded">0 0 * * 5#3</code> – 3rd Friday
                          </li>
                        </ul>
                        <p className="pt-1">Shortcuts:</p>
                        <ul className="list-disc list-inside pl-2">
                          <li>
                            <code className="bg-muted px-1 rounded">@hourly</code>{' '}
                            <code className="bg-muted px-1 rounded">@daily</code>{' '}
                            <code className="bg-muted px-1 rounded">@weekly</code>{' '}
                            <code className="bg-muted px-1 rounded">@monthly</code>{' '}
                            <code className="bg-muted px-1 rounded">@yearly</code>
                          </li>
                        </ul>
                      </div>
                    </div>
                  )}
                </>
              )}
            </CardContent>
          </Card>
        </div>

        {/* Flow Parameters */}
        {!selectedFlowId ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <EmptyState
                title="Select a flow"
                description="Choose a committed flow version to load its schedule parameters."
                className="py-6"
              />
            </CardContent>
          </Card>
        ) : selectedFlowNeedsCommit ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <EmptyState
                title="Commit required"
                description="Commit this flow before loading runtime parameters for a schedule."
                className="py-6"
              />
            </CardContent>
          </Card>
        ) : versionsError ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <ErrorBanner error={versionsError} />
            </CardContent>
          </Card>
        ) : loadingVersions || selectedVersion === null || interfaceGraphLoading ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <div className="flex items-center justify-center py-8 text-sm text-muted-foreground">
                Loading flow parameters...
              </div>
            </CardContent>
          </Card>
        ) : interfaceGraphError ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <ErrorBanner
                error={
                  interfaceGraphError instanceof Error
                    ? interfaceGraphError.message
                    : 'Failed to load flow parameters.'
                }
              />
            </CardContent>
          </Card>
        ) : compiledContract ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              {hasWindowField && (
                <p
                  role="note"
                  className="mb-4 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-sm text-foreground"
                >
                  {scheduleType === 'one_time'
                    ? 'This flow asks for a maintenance window. The schedule stores the dates you pick: the window must end after the schedule runs, or the run is refused.'
                    : 'This flow asks for a maintenance window. A repeating schedule stores one fixed window: once it has passed, every later run is refused. Use a one-time schedule, or start the runs another way.'}
                </p>
              )}
              <RuntimeFormRenderer
                contract={compiledContract}
                flowId={selectedFlowId}
                version={selectedVersion}
                mode="schedule"
                values={contractValues}
                onChange={setContractValues}
                submitAttempt={submitAttempt}
              />
            </CardContent>
          </Card>
        ) : (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <EmptyState
                title="No form defined yet"
                description="This flow version does not define any runtime form parameters."
                className="py-6"
              />
            </CardContent>
          </Card>
        )}

        {/* Actions */}
        <Card>
          <CardContent className="pt-6">
            <div className="flex gap-2">
              <Button type="button" variant="secondary" onClick={() => navigate(cancelPath)}>
                Cancel
              </Button>
              <Button
                type="submit"
                disabled={
                  isPending ||
                  selectedFlowNeedsCommit ||
                  interfaceContractBlocked ||
                  (isEditing && !isDirty)
                }
              >
                {mode === 'edit'
                  ? isPending
                    ? 'Saving...'
                    : 'Save Changes'
                  : isPending
                    ? 'Creating...'
                    : 'Create Schedule'}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
