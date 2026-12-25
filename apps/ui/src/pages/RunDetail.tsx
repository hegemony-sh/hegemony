// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RunDetail Page - Shows detailed view of a flow run execution
 */
import { useState, useEffect, useCallback, useMemo, useRef, lazy, Suspense } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import { ArrowLeft, Pause, Radio, GitBranch, TerminalSquare, Download } from 'lucide-react';
import { toast } from 'sonner';
import {
  getRun,
  listDevices,
  listRunMonitors,
  cancelRun,
  pauseRun,
  resumeRun,
  turnOffRunStepMode,
  moveRunWindow,
  startRunWindowNow,
  updateRun,
  submitApprovalDecision,
  overrideExternalApproval,
  getFlow,
  getFlowVersion,
  downloadAllRunArtifacts,
} from '../api/client';
import type {
  RunDetail,
  Device,
  Monitor,
  ApprovalRequest,
  FlowDefinitionJson,
  FlowGraphDefinition,
} from '../api/contract';
import { Button } from '@/components/ui/button';
import { usePermissions } from '@/auth';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Card, CardContent, CardHeader } from '@/components/ui/card';
import {
  ApprovalDialog,
  externalApprovalFields,
  type ApprovalData,
} from '@/components/ApprovalDialog';
import { buildApprovalDecisionRequest, type ApprovalDecisionAction } from '@/lib/approvalDecision';
import {
  RunHeader,
  ApprovalCard,
  PausedCard,
  WaitingWindowCard,
  EventsTab,
  ArtifactsTab,
  RunGraphTab,
  LogsTab,
  filterArtifacts,
} from './RunDetailComponents';
import { useRunEventStream } from '../lib/useRunEventStream';
import type { TimeWindowValue } from '@/components/TimeWindowInput';
import { parseTriggersSnapshot } from './FlowGraphEditor/triggers/projection';
import { useRunEventHistory } from '../lib/useRunEventHistory';
import { mergeVisibleRunEvents } from '../lib/runEventFilters';
import type { StepInfo } from '../components/UnifiedTerminal';
import './RunDetail.css';

// Lazy load MonitorPanel (includes heavy recharts dependency)
const MonitorPanel = lazy(() =>
  import('../components/MonitorPanel').then((m) => ({ default: m.MonitorPanel })),
);

type TabType = 'events' | 'artifacts' | 'monitors' | 'graph' | 'logs';

// The run events the pause and resume routes write for a person's action.
const PERSON_PAUSE_OR_RESUME = /^Run (paused|resumed) by /;

/**
 * The flow-level settings a step inherits when it does not set its own.
 *
 * Read off the definition the run executed, not the flow's current one: a step
 * that inherits its timeout should report the number that applied to this run.
 */
interface FlowGraphDefaults {
  executionAffinity?: FlowDefinitionJson['execution_affinity'];
  stepTimeoutSeconds?: number;
}

function readFlowDefaults(
  definition: Partial<FlowDefinitionJson> | null | undefined,
): FlowGraphDefaults {
  const timeout = definition?.step_timeout_seconds;
  return {
    ...(definition?.execution_affinity ? { executionAffinity: definition.execution_affinity } : {}),
    ...(typeof timeout === 'number' && timeout > 0 ? { stepTimeoutSeconds: timeout } : {}),
  };
}

export default function RunDetailPage() {
  const { runId } = useParams<{ runId: string }>();
  const navigate = useNavigate();
  const [runDetail, setRunDetail] = useState<RunDetail | null>(null);
  const [devices, setDevices] = useState<Device[]>([]);
  const [monitors, setMonitors] = useState<Monitor[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<TabType>('graph');
  const [expandedArtifact, setExpandedArtifact] = useState<string | null>(null);
  const [downloadingArtifacts, setDownloadingArtifacts] = useState(false);
  const [actionLoading, setActionLoading] = useState<'cancel' | 'pause' | 'resume' | null>(null);
  const [continuing, setContinuing] = useState(false);
  const { can } = usePermissions();
  const mayDebugRuns = can('DELETE', '/runs/{run_id}/step-mode');

  // Run name editing
  const [isEditingName, setIsEditingName] = useState(false);
  const [editedName, setEditedName] = useState('');
  const [nameSaving, setNameSaving] = useState(false);

  // Approval dialog state
  const [showApprovalDialog, setShowApprovalDialog] = useState(false);
  const [selectedApprovalId, setSelectedApprovalId] = useState<string | null>(null);

  // Pause dialog state
  const [showPauseDialog, setShowPauseDialog] = useState(false);

  // Flow graph for v2 visualization, with the flow-level settings a step
  // inherits - the node panel reports what an unset step setting resolved to,
  // and for a run that must come from the definition that actually ran.
  const [flowGraph, setFlowGraph] = useState<FlowGraphDefinition | null>(null);
  const [flowDefaults, setFlowDefaults] = useState<FlowGraphDefaults>({});
  // Loads of one run overlap (poll, SSE refetch, StrictMode), and a load started
  // before the graph arrived must still see that it has. Refs, not state: state
  // would give each load the value from the render that started it.
  const flowGraphSourceKeyRef = useRef<string | null>(null);
  const currentRunIdRef = useRef(runId);

  // ─── Step output streaming (must be before early returns) ────────────────────
  const stepRuns = runDetail?.step_runs ?? [];
  const nestedRuns = runDetail?.child_runs ?? [];
  const hasActiveNestedRun = nestedRuns.some((childRun) =>
    ['PENDING', 'RUNNING', 'WAITING_APPROVAL', 'WAITING_WINDOW', 'PAUSED'].includes(
      childRun.status as string,
    ),
  );

  const {
    lines: terminalLines,
    connected: terminalConnected,
    completed: terminalCompleted,
    error: terminalError,
    lastEventSeq,
    pullProgress,
    linesTrimmed,
  } = useRunEventStream({
    runId: runId ?? '',
    // Any handler may emit output events (attrs.milestone === 'output'), so
    // stream whenever a run is loaded. Runs without output events carry few
    // events, so the finished-run replay stays cheap and the stream closes
    // itself on the server's `complete` frame.
    enabled: !!runId,
  });

  // ─── Run events (also before early returns) ──────────────────────────────────
  // The Events tab renders these, and the tab bar counts them. Both live here
  // because Radix unmounts an inactive tab: sourced inside the tab, the count
  // would be blank until someone opened it, and stale the moment they left.
  const runEventWindow = useMemo(() => runDetail?.events ?? [], [runDetail]);
  const [newestKnownSeq, oldestKnownSeq] = useMemo(() => {
    const seqs = runEventWindow.filter((e) => e.seq != null).map((e) => e.seq);
    if (seqs.length === 0) return [undefined, undefined] as const;
    return [Math.max(...seqs), Math.min(...seqs)] as const;
  }, [runEventWindow]);

  // Milestones only: container output is the Logs tab's business, and on a
  // noisy run it is nearly the whole feed. Paging forward from the run's first
  // event backfills on open and catches up as events arrive.
  const { history: runEventHistory, backfilling: eventsBackfilling } = useRunEventHistory({
    runId,
    output: 'exclude',
    direction: 'forward',
    newestKnownSeq,
    oldestKnownSeq,
  });

  const visibleEvents = useMemo(
    () => mergeVisibleRunEvents(runEventHistory, runEventWindow),
    [runEventHistory, runEventWindow],
  );

  const outputStepInfos: StepInfo[] = useMemo(() => {
    // Terminal lanes come from the streamed lines themselves: any step run
    // that produced output gets a lane, whatever its handler. Key per STEP
    // RUN (not per graph node): a step inside a loop fires once per
    // iteration under the same step_id, and keying by node id collapsed
    // every iteration into one badge/color. The lane key must mirror
    // UnifiedTerminal's per-line identity (stepRunId, falling back to the
    // node id for events predating step_run_id enrichment).
    const byId = new Map(stepRuns.map((sr) => [sr.id, sr]));
    const byStepId = new Map<string, (typeof stepRuns)[number]>();
    for (const sr of stepRuns) {
      if (!byStepId.has(sr.step_id)) byStepId.set(sr.step_id, sr);
    }
    const lanes = new Map<string, string>();
    for (const line of terminalLines) {
      const key = line.stepRunId || line.stepId;
      if (!key || lanes.has(key)) continue;
      const sr = byId.get(line.stepRunId) ?? byStepId.get(line.stepId);
      lanes.set(key, sr?.name || sr?.step_id || line.stepId);
    }
    return Array.from(lanes, ([stepRunId, name]) => ({ stepRunId, name }));
  }, [stepRuns, terminalLines]);

  // ─────────────────────────────────────────────────────────────────────────────
  // Data Loading
  // ─────────────────────────────────────────────────────────────────────────────

  const loadRunDetail = useCallback(async () => {
    if (!runId) return;
    try {
      const [data, devicesData, monitorsData] = await Promise.all([
        getRun(runId),
        listDevices(),
        listRunMonitors(runId).catch(() => ({ monitors: [] })),
      ]);
      // The page moved on to another run while this one loaded.
      if (currentRunIdRef.current !== runId) return;
      setRunDetail(data);
      setDevices(devicesData);
      setMonitors(monitorsData.monitors);
      setError(null);

      // Load flow definition for graph visualization
      // Use the version that was actually executed (if available)
      const runFlowId = data.run.flow_id;
      if (!runFlowId) {
        setFlowGraph(null);
        setFlowDefaults({});
        flowGraphSourceKeyRef.current = null;
        return;
      }
      const nextFlowGraphSourceKey = `${runFlowId}:${data.run.flow_definition_version ?? 'current'}`;
      if (flowGraphSourceKeyRef.current === nextFlowGraphSourceKey) return;

      let graphDef: FlowGraphDefinition | null = null;
      let defaults: FlowGraphDefaults = {};
      try {
        // If run has a specific version, load that version's definition
        if (data.run.flow_definition_version) {
          const versionData = await getFlowVersion(runFlowId, data.run.flow_definition_version);
          if (versionData?.definition_json?.graph) {
            graphDef = versionData.definition_json.graph as FlowGraphDefinition;
            defaults = readFlowDefaults(versionData.definition_json);
          }
        }

        // Fallback to current flow definition if version not found
        if (!graphDef) {
          const flowData = await getFlow(runFlowId);
          const defJson = flowData.definition_json;
          if (defJson?.graph) {
            graphDef = defJson.graph as FlowGraphDefinition;
            defaults = readFlowDefaults(defJson);
          }
        }
      } catch {
        // Flow might be deleted: the run then has no graph to show.
      }

      // Another run is open now, or an overlapping load already set this graph.
      if (
        currentRunIdRef.current !== runId ||
        flowGraphSourceKeyRef.current === nextFlowGraphSourceKey
      ) {
        return;
      }
      setFlowGraph(graphDef);
      setFlowDefaults(defaults);
      flowGraphSourceKeyRef.current = graphDef ? nextFlowGraphSourceKey : null;
    } catch (err) {
      if (currentRunIdRef.current !== runId) return;
      setError(err instanceof Error ? err.message : 'Failed to load run');
    } finally {
      if (currentRunIdRef.current === runId) setLoading(false);
    }
  }, [runId]);

  useEffect(() => {
    currentRunIdRef.current = runId;
    flowGraphSourceKeyRef.current = null;
    setRunDetail(null);
    setFlowGraph(null);
    setLoading(true);
    setError(null);
  }, [runId]);

  // Check if any monitor is still running
  const hasRunningMonitor = monitors.some((m) => m.status === 'running');

  useEffect(() => {
    loadRunDetail();
    // Poll for updates if run is in active state OR if monitors are still running
    const interval = setInterval(() => {
      const status = runDetail?.run.status as string;
      // Keep polling for active states AND recently-changed states (CANCELLED)
      // to ensure we catch all final updates
      if (
        status === 'RUNNING' ||
        status === 'PENDING' ||
        status === 'WAITING_APPROVAL' ||
        status === 'WAITING_WINDOW' ||
        status === 'PAUSED' ||
        hasRunningMonitor ||
        hasActiveNestedRun
      ) {
        loadRunDetail();
      }
    }, 3000);
    return () => clearInterval(interval);
  }, [loadRunDetail, runDetail?.run.status, hasRunningMonitor, hasActiveNestedRun]);

  // Refresh run detail (and step_runs powering the graph) as soon as any
  // SSE run event arrives, so the run graph stays in sync with the events
  // tab instead of lagging behind the 3 s poll.
  useEffect(() => {
    if (lastEventSeq === undefined) return;
    const status = runDetail?.run.status as string;
    if (
      status !== 'RUNNING' &&
      status !== 'PENDING' &&
      status !== 'WAITING_APPROVAL' &&
      status !== 'WAITING_WINDOW' &&
      status !== 'PAUSED'
    ) {
      return;
    }
    const t = setTimeout(() => {
      loadRunDetail();
    }, 250);
    return () => clearTimeout(t);
  }, [lastEventSeq, loadRunDetail, runDetail?.run.status]);

  // ─────────────────────────────────────────────────────────────────────────────
  // Handlers
  // ─────────────────────────────────────────────────────────────────────────────

  const getDeviceName = (deviceId: string | null): string => {
    if (!deviceId) return '-';
    const device = devices.find((d) => d.id === deviceId);
    return device?.name || deviceId.slice(0, 8);
  };

  const handleSaveName = async () => {
    if (!runId || !editedName.trim()) return;
    setNameSaving(true);
    try {
      await updateRun(runId, { name: editedName.trim() });
      await loadRunDetail();
      setIsEditingName(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update run name');
    } finally {
      setNameSaving(false);
    }
  };

  const handleCancelEdit = () => {
    setIsEditingName(false);
    if (runDetail?.run.name) {
      setEditedName(runDetail.run.name);
    }
  };

  const handleStartEdit = () => {
    if (runDetail?.run.name) {
      setEditedName(runDetail.run.name);
    }
    setIsEditingName(true);
  };

  const handleRerun = () => {
    if (!runDetail || !runDetail.run.flow_id) return;
    const { run } = runDetail;
    const params = new URLSearchParams({
      rerun: 'true',
      flowId: run.flow_id as string,
      ...(run.flow_definition_version && { version: run.flow_definition_version.toString() }),
      ...(run.params_json && { params: JSON.stringify(run.params_json) }),
      ...(run.related_targets_json && { relatedTargets: JSON.stringify(run.related_targets_json) }),
    });
    navigate(`/runs/new?${params.toString()}`);
  };

  const handleCancel = async () => {
    if (!runId) return;
    setActionLoading('cancel');
    try {
      await cancelRun(runId);
      // Reload immediately and then again after a short delay
      // to catch all final state updates from the backend
      await loadRunDetail();
      setTimeout(() => loadRunDetail(), 1000);
      setTimeout(() => loadRunDetail(), 3000);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to cancel run');
    } finally {
      setActionLoading(null);
    }
  };

  const handlePauseClick = async () => {
    if (!runId) return;

    // Pause the run first (without pausing monitors)
    setActionLoading('pause');
    try {
      await pauseRun(runId, false);
      // Reload to get fresh data
      const monitorsData = await listRunMonitors(runId).catch(() => ({ monitors: [] }));
      setMonitors(monitorsData.monitors);
      await loadRunDetail();

      // Check if there are active monitors AFTER pausing
      const hasActiveMonitors = monitorsData.monitors.some(
        (m: Monitor) => m.status === 'running' || m.status === 'pending',
      );

      // Show dialog to optionally pause monitors too
      if (hasActiveMonitors) {
        setShowPauseDialog(true);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to pause run');
    } finally {
      setActionLoading(null);
    }
  };

  const confirmPauseMonitors = async (pauseMonitors: boolean) => {
    if (!runId) return;
    setShowPauseDialog(false);
    if (pauseMonitors) {
      setActionLoading('pause');
      try {
        await pauseRun(runId, true);
        await loadRunDetail();
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to pause monitors');
      } finally {
        setActionLoading(null);
      }
    }
  };

  const [windowBusy, setWindowBusy] = useState<'move' | 'start' | null>(null);

  // Errors are shown as a toast (the dialog may be closed by then) and also
  // propagate, so an open dialog stays open and shows them. Either way the
  // run is reloaded: a refusal usually means the wait is over.
  const handleMoveWindow = async (window: TimeWindowValue, input: string | null) => {
    if (!runId) return;
    setWindowBusy('move');
    try {
      await moveRunWindow(runId, { ...window, input });
      toast.success('Maintenance window moved');
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to move the window');
      throw err;
    } finally {
      await loadRunDetail();
      setWindowBusy(null);
    }
  };

  const handleStartWindowNow = async (input: string | null) => {
    if (!runId) return;
    setWindowBusy('start');
    try {
      await startRunWindowNow(runId, input);
      toast.success('Run starting now');
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to start the run');
      throw err;
    } finally {
      await loadRunDetail();
      setWindowBusy(null);
    }
  };

  const handleResume = async () => {
    if (!runId) return;
    setActionLoading('resume');
    try {
      await resumeRun(runId);
      await loadRunDetail();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to resume run');
    } finally {
      setActionLoading(null);
    }
  };

  // Continue to end: step mode off, then resume. In that order, so the step
  // the run paused before is not followed by another pause.
  const handleContinueToEnd = async () => {
    if (!runId) return;
    setContinuing(true);
    try {
      await turnOffRunStepMode(runId);
      await resumeRun(runId);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to continue the run');
    } finally {
      await loadRunDetail();
      setContinuing(false);
    }
  };

  const handleDownloadAllArtifacts = useCallback(async () => {
    if (!runId || downloadingArtifacts) return;
    setDownloadingArtifacts(true);
    try {
      await downloadAllRunArtifacts(runId);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to download artifacts');
    } finally {
      setDownloadingArtifacts(false);
    }
  }, [downloadingArtifacts, runId]);

  const handleApprovalDecision = async (
    decision: ApprovalDecisionAction,
    comment?: string,
    option?: string,
  ) => {
    if (!runId || !selectedApprovalId) return;

    await submitApprovalDecision(
      runId,
      selectedApprovalId,
      buildApprovalDecisionRequest(decision, comment, option),
    );
    setSelectedApprovalId(null);
    await loadRunDetail();
  };

  // An admin deciding an external approval here instead of in its system.
  const handleApprovalOverride = async (
    decision: ApprovalDecisionAction,
    comment: string,
    option?: string,
  ) => {
    if (!selectedApprovalId) return;

    await overrideExternalApproval(
      selectedApprovalId,
      buildApprovalDecisionRequest(decision, comment, option),
    );
    setSelectedApprovalId(null);
    await loadRunDetail();
  };

  const handleReviewApproval = (approvalId: string) => {
    setSelectedApprovalId(approvalId);
    setShowApprovalDialog(true);
  };

  // ─────────────────────────────────────────────────────────────────────────────
  // Render
  // ─────────────────────────────────────────────────────────────────────────────

  if (loading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        Loading run details...
      </div>
    );
  }

  if (error || !runDetail) {
    return (
      <div className="space-y-4">
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error || 'Run not found'}
        </div>
        <Link to="/runs" className="inline-flex items-center gap-2 text-accent hover:underline">
          <ArrowLeft className="h-4 w-4" />
          Back to Runs
        </Link>
      </div>
    );
  }

  const { run, step_runs, events, artifacts } = runDetail;

  const artifactCount = filterArtifacts(artifacts, step_runs).length;

  // Get ALL pending approvals - check all approvals regardless of run status
  // because parallel approval branches can be pending while run is RUNNING
  const pendingApprovals = (
    (runDetail as unknown as { approvals?: ApprovalRequest[] }).approvals || []
  ).filter((a) => a.status === 'PENDING');

  // Paused banner: when the pause came from a control.pause step, surface its
  // message and timeout (from the step's pause_wait milestone event)
  const pausedInfo = (() => {
    if (run.status !== 'PAUSED') return null;
    const pauseStepRun = step_runs.find(
      (sr) => sr.handler === 'control.pause' && sr.status === 'RUNNING',
    );
    if (!pauseStepRun) {
      // User-initiated pause (Pause button / API) - no step message
      return { message: null, timeoutSeconds: null, pausedAt: run.paused_at ?? null };
    }
    let message: string | null = null;
    let timeoutSeconds: number | null = null;
    for (let i = events.length - 1; i >= 0; i--) {
      const event = events[i];
      if (event.step_id !== pauseStepRun.step_id) continue;
      const attrs = event.attrs as Record<string, unknown> | undefined;
      if (attrs?.milestone !== 'pause_wait') continue;
      message = typeof attrs.message === 'string' ? attrs.message : null;
      timeoutSeconds = typeof attrs.timeout_seconds === 'number' ? attrs.timeout_seconds : null;
      break;
    }
    return { message, timeoutSeconds, pausedAt: pauseStepRun.started_at ?? null };
  })();

  // Step mode: the step the run paused before, from step mode's own pause
  // event. A pause or resume by a person after it means this pause is not
  // that one, so the search stops there. Only those events stop it: others
  // carry an actor too (an approval decision in a parallel branch, say) and
  // leave the run in step mode's pause. The milestone history comes first:
  // the run detail holds only the newest events, and output from a step
  // still running in another branch can push the pause event out of them.
  const stepModeNextStep = (() => {
    if (!run.step_mode || run.status !== 'PAUSED') return null;
    for (const source of [visibleEvents, events]) {
      for (let i = source.length - 1; i >= 0; i--) {
        const attrs = source[i].attrs as Record<string, unknown> | undefined;
        if (attrs?.milestone === 'step_mode_pause') {
          return typeof attrs.next_step_name === 'string' ? attrs.next_step_name : null;
        }
        if (attrs && 'actor' in attrs && PERSON_PAUSE_OR_RESUME.test(source[i].message ?? '')) {
          return null;
        }
      }
    }
    return null;
  })();

  // Waiting-for-window banners: the waits the API reports, from the waiting
  // step runs themselves (not from the event log, which may not be loaded
  // yet and lags a moved window).
  const waitingWindows = runDetail.maintenance_windows ?? [];

  // Build approval data for dialog based on selected approval
  const selectedApproval = pendingApprovals.find((a) => a.id === selectedApprovalId);
  const approvalDialogData: ApprovalData | null = selectedApproval
    ? {
        id: selectedApproval.id,
        title: selectedApproval.title,
        message: selectedApproval.message,
        run_id: run.id,
        run_name: run.name,
        flow_name: run.flow_name,
        timeout_seconds: selectedApproval.timeout_seconds,
        requested_at: selectedApproval.requested_at,
        kind: selectedApproval.kind,
        options: selectedApproval.options,
        chosen_option: selectedApproval.chosen_option,
        ...externalApprovalFields(selectedApproval),
      }
    : null;

  return (
    <div className="run-detail-page">
      <div className="space-y-4 mb-6">
        <RunHeader
          run={run}
          isEditingName={isEditingName}
          editedName={editedName}
          nameSaving={nameSaving}
          actionLoading={actionLoading}
          nestedRuns={nestedRuns}
          onStartEdit={handleStartEdit}
          onCancelEdit={handleCancelEdit}
          onSaveName={handleSaveName}
          onEditedNameChange={setEditedName}
          onRerun={handleRerun}
          onCancel={handleCancel}
          onPause={handlePauseClick}
          onResume={handleResume}
          getDeviceName={getDeviceName}
        />

        {pausedInfo && (
          <PausedCard
            message={pausedInfo.message}
            timeoutSeconds={pausedInfo.timeoutSeconds}
            pausedAt={pausedInfo.pausedAt}
            resuming={actionLoading === 'resume'}
            onResume={handleResume}
            stepMode={
              run.step_mode
                ? {
                    nextStepName: stepModeNextStep,
                    continuing,
                    onContinue: mayDebugRuns ? () => void handleContinueToEnd() : undefined,
                  }
                : undefined
            }
          />
        )}

        {waitingWindows.map((waitingWindow) => (
          <WaitingWindowCard
            key={waitingWindow.step_id ?? waitingWindow.input ?? waitingWindow.start}
            window={waitingWindow}
            othersWorking={run.status !== 'WAITING_WINDOW'}
            busy={windowBusy}
            onMove={(next) => handleMoveWindow(next, waitingWindow.input ?? null)}
            onStartNow={() => handleStartWindowNow(waitingWindow.input ?? null)}
          />
        ))}

        {pendingApprovals.length > 0 && (
          <div className="space-y-3">
            <h3 className="text-sm font-medium text-muted-foreground">
              Pending Approval{pendingApprovals.length > 1 ? 's' : ''} ({pendingApprovals.length})
            </h3>
            {pendingApprovals.map((approval) => (
              <ApprovalCard
                key={approval.id}
                approval={approval}
                onReviewClick={() => handleReviewApproval(approval.id)}
              />
            ))}
          </div>
        )}
      </div>

      <Tabs value={activeTab} onValueChange={(v) => setActiveTab(v as TabType)} className="w-full">
        <Card>
          <CardHeader>
            <div className="grid grid-cols-5">
              <TabsList className="col-span-5 col-start-1 row-start-1 grid w-full grid-cols-5">
                <TabsTrigger value="graph" className="flex items-center gap-1">
                  <GitBranch className="h-4 w-4" /> Graph
                </TabsTrigger>
                <TabsTrigger value="logs" className="flex items-center gap-1">
                  <TerminalSquare className="h-4 w-4" /> Logs{' '}
                  {terminalLines.length > 0 && `(${terminalLines.length})`}
                </TabsTrigger>
                <TabsTrigger value="events">
                  Events {visibleEvents.length > 0 && `(${visibleEvents.length})`}
                </TabsTrigger>
                <TabsTrigger value="artifacts" className="gap-1.5 pr-8">
                  Artifacts ({artifactCount})
                </TabsTrigger>
                <TabsTrigger value="monitors" className="flex items-center gap-1">
                  <Radio className="h-4 w-4" /> Monitors{' '}
                  {monitors.length > 0 && `(${monitors.length})`}
                </TabsTrigger>
              </TabsList>
              {artifactCount > 0 && runId && (
                <div className="pointer-events-none col-start-4 row-start-1 flex items-center justify-end pr-1">
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label="Download all artifacts as ZIP"
                    title="Download all as ZIP"
                    aria-busy={downloadingArtifacts}
                    className="pointer-events-auto h-6 w-6"
                    disabled={downloadingArtifacts}
                    onClick={() => {
                      void handleDownloadAllArtifacts();
                    }}
                  >
                    <Download className="h-3.5 w-3.5" />
                  </Button>
                </div>
              )}
            </div>
          </CardHeader>

          <CardContent>
            <TabsContent value="graph" className="mt-0">
              <RunGraphTab
                graph={flowGraph}
                stepRuns={step_runs}
                forkStates={runDetail.fork_states}
                joinStates={runDetail.join_states}
                runStatus={run.status as string}
                runId={runId!}
                monitors={monitors}
                nestedRuns={nestedRuns}
                terminalLines={terminalLines}
                terminalConnected={terminalConnected}
                terminalCompleted={terminalCompleted}
                pullProgress={pullProgress}
                flowId={run.flow_id ?? undefined}
                flowExecutionAffinity={flowDefaults.executionAffinity}
                flowStepTimeoutSeconds={flowDefaults.stepTimeoutSeconds}
                triggerContext={{
                  flowId: run.flow_id,
                  definitionVersion: run.flow_definition_version ?? null,
                  scheduleId: run.schedule_id,
                  scheduleName: run.schedule_name,
                  webhookEndpointId: run.webhook_endpoint_id,
                  webhookEndpointName: run.webhook_endpoint_name,
                  createdBy: run.created_by,
                  parentRunId: run.parent_run_id,
                  parentRunName: run.parent_run_name,
                  parentFlowName: run.parent_flow_name,
                  snapshot: parseTriggersSnapshot(run.triggers_snapshot_json),
                }}
              />
            </TabsContent>

            <TabsContent value="logs" className="mt-0">
              <LogsTab
                runId={runId}
                linesTrimmed={linesTrimmed}
                lines={terminalLines}
                steps={outputStepInfos}
                connected={terminalConnected}
                completed={terminalCompleted}
                error={terminalError}
              />
            </TabsContent>

            <TabsContent value="events" className="mt-0">
              <EventsTab
                events={visibleEvents}
                backfilling={eventsBackfilling}
                stepRuns={step_runs}
              />
            </TabsContent>

            <TabsContent value="artifacts" className="mt-0">
              <ArtifactsTab
                artifacts={artifacts}
                stepRuns={step_runs}
                expandedArtifact={expandedArtifact}
                onToggleArtifact={setExpandedArtifact}
                runId={runId}
              />
            </TabsContent>

            <TabsContent value="monitors" className="mt-0">
              {runId && (
                <Suspense
                  fallback={
                    <div className="flex items-center justify-center h-32">
                      <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-primary"></div>
                    </div>
                  }
                >
                  <MonitorPanel
                    runId={runId}
                    isRunning={run.status === 'RUNNING' || run.status === 'PENDING'}
                    devices={devices}
                    stepRuns={step_runs}
                  />
                </Suspense>
              )}
            </TabsContent>
          </CardContent>
        </Card>
      </Tabs>

      {/* Pause Monitors Dialog */}
      <Dialog open={showPauseDialog} onOpenChange={setShowPauseDialog}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Pause Monitors?</DialogTitle>
            <DialogDescription>
              The run has been paused. There are active monitors running in the background. Would
              you like to pause them as well?
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="secondary" onClick={() => confirmPauseMonitors(false)}>
              No, Keep Running
            </Button>
            <Button onClick={() => confirmPauseMonitors(true)}>
              <Pause className="h-4 w-4 mr-1" />
              Yes, Pause Monitors
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Approval Review Dialog */}
      <ApprovalDialog
        approval={approvalDialogData}
        // A run poll drops an approval decided elsewhere (Jira, another
        // person) from the pending list; the dialog closes with it rather
        // than staying open with nothing to decide.
        open={showApprovalDialog && !!approvalDialogData}
        onOpenChange={setShowApprovalDialog}
        onDecision={handleApprovalDecision}
        onOverride={handleApprovalOverride}
        hideRunLink={true}
      />
    </div>
  );
}
