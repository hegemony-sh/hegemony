// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RunGraphTab - Graph visualization for v2 flow runs
 *
 * Reuses the FlowGraphEditor node components with status-based styling.
 * Shows the flow graph with node statuses overlaid based on StepRun states.
 * Supports fork/join visualization with arrival counts (from the server's
 * fork/join state, which covers the whole run, not the newest events only).
 * Shows monitor duration indicators on nodes that have active monitors.
 * Includes a detail panel for viewing step execution info when clicking nodes.
 */
import { layerFlowGraph } from '../FlowGraphEditor/layers';
import { useMemo, useCallback, useEffect, useState } from 'react';
import {
  ReactFlow,
  ReactFlowProvider,
  Controls,
  Background,
  BackgroundVariant,
  useNodesState,
  useEdgesState,
  type Node,
  type Edge,
  type NodeMouseHandler,
  useReactFlow,
  Panel,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';

import type {
  StepRun,
  FlowGraphDefinition,
  Monitor,
  RunForkState,
  RunJoinState,
} from '../../api/contract';
import { serverNow } from '../../lib/serverClock';
import type { FlowGraphDefinition as EditorFlowGraphDefinition } from '../FlowGraphEditor/types';
import { ReadOnlySmartEdge } from '../FlowGraphEditor/ReadOnlySmartEdge';
import { useGraphReady } from '../FlowGraphEditor/useGraphReady';
import type { NodeStatus, NodeExecutionStatus, MonitorInfo } from '../FlowGraphEditor/nodeStatus';
import type { ExecutionAffinity, FlowGraphNodeData } from '../FlowGraphEditor/types';
import { apiToReactFlow, isAnnotationNode } from '../FlowGraphEditor/mapping';
import { flowNodeTypes } from '../FlowGraphEditor/nodeTypes';
import { TriggerNode } from '../FlowGraphEditor/triggers/TriggerNode';
import { ProjectedTriggerEdge } from '../FlowGraphEditor/triggers/ProjectedTriggerEdge';
import { TriggerPanel } from '../FlowGraphEditor/triggers/TriggerPanel';
import {
  buildRunTriggerProjection,
  EMPTY_TRIGGER_PROJECTION,
  isProjectedTriggerId,
  parseTriggerId,
  type RunTriggerContext,
  type TriggerNodeData,
} from '../FlowGraphEditor/triggers/projection';
import { useFlowTriggers } from '../FlowGraphEditor/triggers/useFlowTriggers';
import { useFlow } from '@/lib/queries';
import { useLocalStorage } from '@/lib/hooks/useLocalStorage';
import { Button } from '@/components/ui/button';
import { Zap } from 'lucide-react';
import { NodeEditorPanel } from '../FlowGraphEditor/NodeEditorPanel';
import { StepDetailPanel } from './StepDetailPanel';
import type { TerminalLine, PullProgressInfo } from '../../lib/useRunEventStream';
import type { NestedRunSummary } from './types';
import { FLOW_MIN_ZOOM } from '@/lib/flowZoom';

// ============================================================
// Types
// ============================================================

export interface RunGraphTabProps {
  graph: FlowGraphDefinition | null;
  stepRuns: StepRun[];
  /** Every fork/join node's state, replayed by the server over all of the
   * run's fork/join events: the run's events window holds only the newest
   * ones, which on a long run no longer reach its early forks and joins. */
  forkStates?: RunForkState[];
  joinStates?: RunJoinState[];
  runStatus: string;
  runId: string;
  monitors?: Monitor[];
  nestedRuns?: NestedRunSummary[];
  /** Terminal lines from the parent (streamed via useRunEventStream) */
  terminalLines?: TerminalLine[];
  terminalConnected?: boolean;
  terminalCompleted?: boolean;
  /** Live image-pull state per step run (streamed via useRunEventStream) */
  pullProgress?: Map<string, PullProgressInfo>;
  /** The flow this run came from. The node panel's Files tab reads the flow's
   * attachments to show where they mount. */
  flowId?: string;
  /** Flow-level defaults from the definition this run executed, so a step that
   * inherits a setting reports what it inherited. */
  flowExecutionAffinity?: ExecutionAffinity;
  flowStepTimeoutSeconds?: number;
  /** Run provenance for the projected trigger overlay. */
  triggerContext?: RunTriggerContext;
}

// Stable fallbacks: a fresh [] per render would rebuild every node each render,
// and the effect syncing them into React Flow would then loop.
const NO_FORK_STATES: RunForkState[] = [];
const NO_JOIN_STATES: RunJoinState[] = [];

// Reuse node types from FlowGraphEditor (plus the projected trigger card)
const nodeTypes = { ...flowNodeTypes, triggerNode: TriggerNode };

// Read-only smart edge shared with the version preview; honors waypoints and moved ports.
// Registering 'termination' too keeps dashed monitor edges on the same
// renderer instead of React Flow's unknown-type fallback.
const edgeTypes = {
  default: ReadOnlySmartEdge,
  termination: ReadOnlySmartEdge,
  projected: ProjectedTriggerEdge,
};

// ============================================================
// Main Component
// ============================================================

function RunGraphTabInner({
  graph,
  stepRuns,
  forkStates = NO_FORK_STATES,
  joinStates = NO_JOIN_STATES,
  runStatus,
  runId: _runId,
  monitors = [],
  nestedRuns = [],
  terminalLines = [],
  terminalConnected = false,
  terminalCompleted = false,
  pullProgress,
  flowId,
  flowExecutionAffinity = 'distributed',
  flowStepTimeoutSeconds,
  triggerContext,
}: RunGraphTabProps) {
  const { fitView } = useReactFlow();

  // Selected node state for detail panel
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [selectedNodeName, setSelectedNodeName] = useState<string | null>(null);

  // Build all StepRuns grouped by step_id (node_id), sorted chronologically
  const allStepRunsByNodeId = useMemo(() => {
    const map = new Map<string, StepRun[]>();
    for (const sr of stepRuns) {
      if (sr.step_id) {
        const existing = map.get(sr.step_id) || [];
        existing.push(sr);
        map.set(sr.step_id, existing);
      }
    }
    // Sort each array by sequence, then started_at
    for (const [, runs] of map) {
      runs.sort((a, b) =>
        a.sequence !== b.sequence
          ? a.sequence - b.sequence
          : (a.started_at || '').localeCompare(b.started_at || ''),
      );
    }
    return map;
  }, [stepRuns]);

  // Derived: latest step run per node (for status, outcomes)
  const stepRunByNodeId = useMemo(() => {
    const map = new Map<string, StepRun>();
    for (const [nodeId, runs] of allStepRunsByNodeId) {
      map.set(nodeId, runs[runs.length - 1]);
    }
    return map;
  }, [allStepRunsByNodeId]);

  const stepRunById = useMemo(() => {
    const map = new Map<string, StepRun>();
    for (const sr of stepRuns) {
      map.set(sr.id, sr);
    }
    return map;
  }, [stepRuns]);

  const nestedRunsByStepRunId = useMemo(() => {
    const map = new Map<string, NestedRunSummary[]>();
    for (const childRun of nestedRuns) {
      if (!childRun.parent_step_run_id) continue;
      const existing = map.get(childRun.parent_step_run_id) || [];
      existing.push(childRun);
      map.set(childRun.parent_step_run_id, existing);
    }
    return map;
  }, [nestedRuns]);

  const nestedRunsByNodeId = useMemo(() => {
    const map = new Map<string, NestedRunSummary[]>();
    for (const childRun of nestedRuns) {
      const nodeId =
        childRun.parent_step_id ||
        (childRun.parent_step_run_id
          ? stepRunById.get(childRun.parent_step_run_id)?.step_id
          : undefined);
      if (!nodeId) continue;
      const existing = map.get(nodeId) || [];
      existing.push(childRun);
      map.set(nodeId, existing);
    }
    return map;
  }, [nestedRuns, stepRunById]);

  // Build Monitor lookup by step_id
  const monitorByStepId = useMemo(() => {
    const map = new Map<string, Monitor>();
    for (const m of monitors) {
      if (m.step_id) {
        map.set(m.step_id, m);
      }
    }
    return map;
  }, [monitors]);

  const joinStateByNodeId = useMemo(
    () => new Map(joinStates.map((state) => [state.node_id, state])),
    [joinStates],
  );

  const forkExecuted = useMemo(
    () => new Set(forkStates.map((state) => state.node_id)),
    [forkStates],
  );

  // Build a map of node_id -> actual outcome taken (for edge/handle styling)
  const nodeOutcomes = useMemo(() => {
    const outcomes = new Map<string, string>();

    // Start node always uses 'start' outcome once the run has started
    const startNode = graph?.nodes?.find((n: Record<string, unknown>) => n.type === 'start');
    const startNodeId = (startNode?.id as string) ?? '';
    if (startNodeId && stepRuns.length > 0) {
      outcomes.set(startNodeId, 'start');
    }

    // Nodes whose outcome is not simply step success/failure.
    const nodesByType = (type: string) =>
      new Set(
        (graph?.nodes ?? [])
          .filter((n: Record<string, unknown>) => n.type === type)
          .map((n: Record<string, unknown>) => n.id as string),
      );
    const branchNodeIds = nodesByType('branch');
    const decisionNodeIds = nodesByType('decision');
    const loopNodeIds = nodesByType('loop');
    const setVarsNodeIds = nodesByType('set_vars');

    // For step nodes, derive outcome from latest step run
    for (const [, sr] of stepRunByNodeId) {
      if (!sr.step_id || !sr.status) continue;

      const status = sr.status as string;
      const resultJson = sr.result_json as Record<string, unknown> | null;

      // Branch nodes: the fired outcome ('case:<id>' | 'else' | 'error') is
      // persisted in result_json.output.chosen by the engine
      if (branchNodeIds.has(sr.step_id)) {
        const output = resultJson?.output as Record<string, unknown> | undefined;
        const chosen = typeof output?.chosen === 'string' ? output.chosen : undefined;
        if (chosen) {
          outcomes.set(sr.step_id, chosen);
        } else if (status === 'FAILED') {
          outcomes.set(sr.step_id, 'error');
        }
        continue;
      }

      // Decision nodes: the chosen option id is the step output's `option`
      // and fires 'case:<id>'; a timed-out decision fires 'expired'.
      if (decisionNodeIds.has(sr.step_id)) {
        const output = resultJson?.output as Record<string, unknown> | undefined;
        const option =
          typeof output?.option === 'string'
            ? output.option
            : typeof resultJson?.option === 'string'
              ? resultJson.option
              : undefined;
        if (option) {
          outcomes.set(sr.step_id, `case:${option}`);
        } else if (
          resultJson?.decision === 'expired' ||
          (status === 'FAILED' && (sr.error as string | null)?.toLowerCase().includes('expired'))
        ) {
          outcomes.set(sr.step_id, 'expired');
        }
        continue;
      }

      // Loop head: exits via 'done' (or 'max_iterations' when capped). A loop
      // that FAILED for another reason (condition/collect error, body failure)
      // only lights the max_iterations edge if that was the recorded exit.
      if (loopNodeIds.has(sr.step_id)) {
        const output = resultJson?.output as Record<string, unknown> | undefined;
        if (output?.exit_reason === 'max_iterations') {
          outcomes.set(sr.step_id, 'max_iterations');
        } else if (status === 'SUCCESS') {
          outcomes.set(sr.step_id, 'done');
        } else if (status === 'RUNNING') {
          // Light the internal iterate handle while the loop is actively
          // re-arming its body; done/max_iterations take over on exit.
          outcomes.set(sr.step_id, 'iterate');
        }
        continue;
      }

      // Set-vars: success/error like a step — gated on terminal statuses so
      // a RUNNING/SKIPPED/CANCELLED node cannot light the success edge and
      // mark downstream nodes as reached (mirrors the loop/branch handling).
      if (setVarsNodeIds.has(sr.step_id)) {
        if (status === 'SUCCESS') {
          outcomes.set(sr.step_id, 'success');
        } else if (status === 'FAILED') {
          outcomes.set(sr.step_id, 'error');
        }
        continue;
      }

      // Check for approval decision in result_json
      if (resultJson?.decision) {
        const decision = resultJson.decision as string;
        if (decision === 'approved') {
          outcomes.set(sr.step_id, 'approved');
          continue;
        } else if (decision === 'rejected') {
          outcomes.set(sr.step_id, 'rejected');
          continue;
        }
      }

      // For regular steps, use status
      if (status === 'SUCCESS') {
        outcomes.set(sr.step_id, 'success');
      } else if (status === 'FAILED') {
        // Check if it's an approval that failed due to rejection/expiry
        const error = sr.error as string | null;
        if (error?.toLowerCase().includes('expired')) {
          outcomes.set(sr.step_id, 'expired');
        } else if (error?.toLowerCase().includes('rejected')) {
          outcomes.set(sr.step_id, 'rejected');
        } else {
          outcomes.set(sr.step_id, 'failure');
        }
      }
      // RUNNING, PENDING, WAITING_APPROVAL etc. don't have a final outcome yet
    }

    // For fork nodes, use 'fork' outcome when executed
    for (const forkId of forkExecuted) {
      outcomes.set(forkId, 'fork');
    }

    // For join nodes, derive outcome from join state. An any-mode join whose
    // branches were all cancelled fires 'cancelled', which takes neither exit.
    for (const state of joinStates) {
      if (state.complete) {
        const fired =
          state.result === 'joined' || state.result === 'cancelled' ? state.result : 'join_failed';
        outcomes.set(state.node_id, fired);
      }
    }

    return outcomes;
  }, [graph?.nodes, stepRunByNodeId, forkExecuted, joinStates]);

  // Helper to get monitor info for a node
  const getMonitorInfo = useCallback(
    (nodeId: string): MonitorInfo | undefined => {
      const monitor = monitorByStepId.get(nodeId);
      if (!monitor) return undefined;

      // Calculate duration if we have timestamps
      let duration: number | undefined;
      if (monitor.started_at) {
        const startTime = new Date(monitor.started_at).getTime();
        const endTime = monitor.stopped_at ? new Date(monitor.stopped_at).getTime() : serverNow();
        duration = Math.round((endTime - startTime) / 1000);
      }

      return {
        status: monitor.status as string,
        duration,
        startedAt: monitor.started_at ?? undefined,
        stoppedAt: monitor.stopped_at ?? undefined,
      };
    },
    [monitorByStepId],
  );

  // Map API step status to NodeExecutionStatus
  const mapStepStatus = useCallback((apiStatus: string): NodeExecutionStatus => {
    switch (apiStatus) {
      case 'RUNNING':
        return 'running';
      case 'SUCCESS':
        return 'success';
      case 'FAILED':
        return 'failed';
      case 'SKIPPED':
        return 'skipped';
      case 'CANCELLED':
        return 'cancelled';
      case 'WAITING_APPROVAL':
        return 'waiting';
      default:
        return 'pending';
    }
  }, []);

  // Determine node status based on StepRun and fork/join state
  const getNodeStatus = useCallback(
    (nodeId: string, nodeType: string, terminalStatus?: string): NodeStatus => {
      // Loop head: reuse StepRun status but surface the iteration count.
      if (nodeType === 'loop') {
        const stepRun = stepRunByNodeId.get(nodeId);
        if (!stepRun) {
          return { status: 'pending' };
        }
        const output = (stepRun.result_json as Record<string, unknown> | null)?.output as
          | Record<string, unknown>
          | undefined;
        const iterations = typeof output?.iterations === 'number' ? output.iterations : undefined;
        const waitingUntil =
          typeof output?.waiting_until === 'string' ? output.waiting_until : undefined;
        const waitingDelaySec =
          typeof output?.iteration_delay_sec === 'number' ? output.iteration_delay_sec : undefined;
        const inFlight = typeof output?.in_flight === 'number' ? output.in_flight : undefined;
        return {
          status: mapStepStatus(stepRun.status),
          loopIteration: iterations,
          loopInFlight: inFlight,
          waitingUntil,
          waitingDelaySec,
        };
      }

      // Branch / set-vars / loop_end reuse plain step status semantics. In a
      // loop body they fire once per iteration, so surface the multi-fire
      // count the way steps do.
      if (nodeType === 'branch' || nodeType === 'set_vars' || nodeType === 'loop_end') {
        const stepRun = stepRunByNodeId.get(nodeId);
        if (!stepRun) {
          return { status: 'pending' };
        }
        const allRuns = allStepRunsByNodeId.get(nodeId) || [];
        const executionCount = allRuns.length > 1 ? allRuns.length : undefined;
        const executionStatuses =
          allRuns.length > 1 ? allRuns.map((sr) => mapStepStatus(sr.status)) : undefined;
        // Set-vars: the engine records the values it assigned in
        // result_json.output.changed; the node shows them on hover. Read them
        // from the latest successful firing, so in a loop the values from the
        // previous pass stay visible while the next pass is still running.
        let varValues: Record<string, unknown> | undefined;
        const lastSuccess =
          nodeType === 'set_vars'
            ? [...allRuns].reverse().find((sr) => sr.status === 'SUCCESS')
            : undefined;
        if (lastSuccess) {
          const output = (lastSuccess.result_json as Record<string, unknown> | null)?.output as
            | Record<string, unknown>
            | undefined;
          const changed = output?.changed;
          if (changed && typeof changed === 'object' && !Array.isArray(changed)) {
            varValues = changed as Record<string, unknown>;
          }
        }
        return {
          status: mapStepStatus(stepRun.status),
          executionCount,
          executionStatuses,
          varValues,
        };
      }

      // For step/approval/decision/pause/wait_window nodes, use StepRun status
      if (
        nodeType === 'step' ||
        nodeType === 'approval' ||
        nodeType === 'decision' ||
        nodeType === 'pause' ||
        nodeType === 'wait_window'
      ) {
        const stepRun = stepRunByNodeId.get(nodeId);
        const monitorInfo = getMonitorInfo(nodeId);

        if (!stepRun) {
          return { status: 'pending', monitor: monitorInfo };
        }

        // Multi-fire tracking
        const allRuns = allStepRunsByNodeId.get(nodeId) || [];
        const executionCount = allRuns.length > 1 ? allRuns.length : undefined;
        const executionStatuses =
          allRuns.length > 1 ? allRuns.map((sr) => mapStepStatus(sr.status)) : undefined;

        let latestStatus = mapStepStatus(stepRun.status);
        // A running pause step while the run is PAUSED is waiting for resume
        if (nodeType === 'pause' && latestStatus === 'running' && runStatus === 'PAUSED') {
          latestStatus = 'waiting';
        }
        // A running wait_window step while the run waits for its window
        if (
          nodeType === 'wait_window' &&
          latestStatus === 'running' &&
          runStatus === 'WAITING_WINDOW'
        ) {
          latestStatus = 'waiting';
        }

        // Live image-pull progress while a container.run step is pulling
        const pull =
          latestStatus === 'running'
            ? (pullProgress?.get(stepRun.id) ?? pullProgress?.get(stepRun.step_id))
            : undefined;

        // Live countdown while a general.sleep step waits for its timer: the
        // worker stamps waiting_until on the step run when the timer starts.
        const runningOutput =
          latestStatus === 'running'
            ? ((stepRun.result_json as Record<string, unknown> | null)?.output as
                | Record<string, unknown>
                | undefined)
            : undefined;
        const sleepUntil =
          typeof runningOutput?.waiting_until === 'string'
            ? runningOutput.waiting_until
            : undefined;
        const sleepSeconds =
          typeof runningOutput?.sleep_seconds === 'number'
            ? runningOutput.sleep_seconds
            : undefined;

        return {
          status: latestStatus,
          monitor: monitorInfo,
          executionCount,
          executionStatuses,
          ...(sleepUntil ? { waitingUntil: sleepUntil, waitingDelaySec: sleepSeconds } : {}),
          ...(pull && !pull.done
            ? {
                pullProgress: {
                  pct: pull.pct,
                  bytesCurrent: pull.bytesCurrent,
                  bytesTotal: pull.bytesTotal,
                  layersComplete: pull.layersComplete,
                  layersTotal: pull.layersTotal,
                  phase: pull.phase,
                  image: pull.image,
                },
              }
            : {}),
        };
      }

      // For fork nodes
      if (nodeType === 'fork') {
        return { status: forkExecuted.has(nodeId) ? 'success' : 'pending' };
      }

      // For join nodes
      if (nodeType === 'join') {
        const joinState = joinStateByNodeId.get(nodeId);
        if (!joinState) {
          return { status: 'pending', arrived: 0, expected: 0 };
        }
        if (joinState.complete) {
          return {
            status:
              joinState.result === 'joined'
                ? 'success'
                : joinState.result === 'cancelled'
                  ? 'cancelled'
                  : 'failed',
            arrived: joinState.arrived,
            expected: joinState.expected,
          };
        }
        return {
          status: 'waiting',
          arrived: joinState.arrived,
          expected: joinState.expected,
        };
      }

      // For terminal nodes - check if run ended AND matches this terminal's expected status
      if (nodeType === 'terminal') {
        // Map run status to terminal_status convention
        const runEnded = ['SUCCESS', 'FAILED', 'CANCELLED'].includes(runStatus);
        if (!runEnded) {
          return { status: 'pending', finalStatus: terminalStatus };
        }
        // Check if this terminal was the one reached
        const runOutcome = runStatus === 'SUCCESS' ? 'success' : 'failure';
        const isMatching = terminalStatus === runOutcome;
        return { status: isMatching ? 'success' : 'skipped', finalStatus: terminalStatus };
      }

      // Start node - always success once run starts
      if (nodeType === 'start') {
        return { status: 'success' };
      }

      return { status: 'pending' };
    },
    [
      stepRunByNodeId,
      allStepRunsByNodeId,
      joinStateByNodeId,
      forkExecuted,
      runStatus,
      getMonitorInfo,
      mapStepStatus,
      pullProgress,
    ],
  );

  // Convert graph to React Flow nodes/edges with status overlay
  const { computedNodes, computedEdges } = useMemo(() => {
    if (!graph) {
      return { computedNodes: [] as Node[], computedEdges: [] as Edge[] };
    }

    // Cast API graph to editor type (compatible shapes, minor null vs undefined differences)
    const editorGraph = graph as unknown as EditorFlowGraphDefinition;
    const { nodes: baseNodes, edges: baseEdges } = apiToReactFlow(editorGraph);

    // Build a temporary map for status lookup
    const tempStatusMap = new Map<string, NodeStatus>();
    for (const node of baseNodes) {
      const nodeData = node.data as Record<string, unknown>;
      const nodeType = nodeData.type as string;
      const terminalStatus = nodeData.terminal_status as string | undefined;
      tempStatusMap.set(node.id, getNodeStatus(node.id, nodeType, terminalStatus));
    }

    // First pass: Determine which edges are "used" and collect reached nodes
    const nodesReached = new Set<string>();
    const terminationReachedNodes = new Set<string>();
    const edgeUsedMap = new Map<string, boolean>();

    for (const edge of baseEdges) {
      const edgeData = edge.data as Record<string, unknown> | undefined;
      const isTerminationEdge = edgeData?.type === 'termination';
      const sourceStatus = tempStatusMap.get(edge.source);
      const sourceOutcome = nodeOutcomes.get(edge.source);
      const edgeSourceHandle = edge.sourceHandle as string | undefined;

      // Check if source was executed (not pending/skipped)
      const sourceExecuted =
        sourceStatus?.status === 'success' ||
        sourceStatus?.status === 'failed' ||
        sourceStatus?.status === 'running';

      let isUsed = false;

      if (isTerminationEdge) {
        // Termination edges: join -> monitor
        // "Used" once the join has fired: joined, join_failed and cancelled
        // all stop its until_join monitors
        const joinCompleted =
          sourceOutcome === 'joined' ||
          sourceOutcome === 'join_failed' ||
          sourceOutcome === 'cancelled';
        isUsed = joinCompleted;

        if (isUsed) {
          // Mark monitor's termination handle as reached
          terminationReachedNodes.add(edge.target);
        }
      } else {
        // Regular edges: Check if this edge's source_outcome matches the actual outcome taken
        let outcomeMatches = sourceOutcome && edgeSourceHandle === sourceOutcome;

        // Loop heads take TWO paths across a run: the body ('iterate') on every
        // iteration and the exit ('done'/'max_iterations') once. sourceOutcome
        // only carries the exit, so also light the 'iterate' edge when the loop
        // ran at least one iteration.
        if (
          !outcomeMatches &&
          edgeSourceHandle === 'iterate' &&
          (sourceStatus?.loopIteration ?? 0) > 0
        ) {
          outcomeMatches = true;
        }

        // Check if target was reached (not pending)
        const targetStatus = tempStatusMap.get(edge.target);
        const targetReached =
          targetStatus?.status === 'success' ||
          targetStatus?.status === 'failed' ||
          targetStatus?.status === 'running' ||
          targetStatus?.status === 'waiting';

        // Edge is "used" only if source executed, outcome matches, and target reached
        isUsed = !!(sourceExecuted && outcomeMatches && targetReached);
      }

      if (isUsed && !isTerminationEdge) {
        nodesReached.add(edge.target);
      }
      edgeUsedMap.set(edge.id, isUsed);
    }

    // Track which join nodes have termination edges attached (source of termination edge)
    const hasTerminationEdge = new Set<string>();
    for (const edge of baseEdges) {
      const edgeData = edge.data as Record<string, unknown> | undefined;
      if (edgeData?.type === 'termination') {
        hasTerminationEdge.add(edge.source); // Join node is the source
      }
    }

    // Start node is always "reached" once run starts
    const graphStartNode = graph.nodes?.find((n: Record<string, unknown>) => n.type === 'start');
    const graphStartNodeId = (graphStartNode?.id as string) ?? '';
    if (graphStartNodeId && stepRuns.length > 0) {
      nodesReached.add(graphStartNodeId);
    }

    // Add status, usedOutcome, and isReached to each node
    const nodesWithStatus = baseNodes.map((node) => {
      // Canvas notes have no run status: show them as plain, inert text.
      if (isAnnotationNode(node)) {
        return {
          ...node,
          data: { ...node.data, onEdit: undefined, onDuplicate: undefined, onDelete: undefined },
          draggable: false,
          selectable: false,
        };
      }
      const nodeData = node.data as Record<string, unknown>;
      const nodeType = nodeData.type as string;
      const status = tempStatusMap.get(node.id);
      const usedOutcome = nodeOutcomes.get(node.id);
      const isReached = nodesReached.has(node.id);
      const terminationReached = terminationReachedNodes.has(node.id);
      // For join nodes: whether it has a termination edge attached
      const hasTermination = nodeType === 'join' ? hasTerminationEdge.has(node.id) : undefined;

      return {
        ...node,
        data: {
          ...node.data,
          status,
          usedOutcome, // Pass the actual outcome taken for output handle styling
          isReached, // Pass whether node was reached for input handle styling
          terminationReached, // Pass whether termination handle was reached (for monitors)
          hasTerminationEdge: hasTermination, // Pass whether join has termination edge attached
          nestedRuns: nestedRunsByNodeId.get(node.id) || [],
          // Clear edit/delete callbacks - run mode is read-only
          onEdit: undefined,
          onDelete: undefined,
        },
        // Disable dragging in run view
        draggable: false,
        // Allow selection for detail panel
        selectable: true,
      };
    });

    // Build a map for quick node lookup
    const nodeMap = new Map(nodesWithStatus.map((n) => [n.id, n]));

    // Style edges based on actual traversal
    const styledEdges = baseEdges.map((edge) => {
      const targetNode = nodeMap.get(edge.target);
      const targetStatus = (targetNode?.data as Record<string, unknown>)?.status as
        | NodeStatus
        | undefined;

      const isUsed = edgeUsedMap.get(edge.id) ?? false;

      // Edge is animated if target is currently running
      const isRunning = targetStatus?.status === 'running';

      return {
        ...edge,
        style: {
          ...edge.style,
          opacity: isUsed ? 1 : 0.3,
          strokeWidth: isUsed ? 2 : 1,
        },
        animated: isRunning,
      };
    });

    return { computedNodes: nodesWithStatus as Node[], computedEdges: styledEdges as Edge[] };
  }, [graph, getNodeStatus, nestedRunsByNodeId, nodeOutcomes, stepRuns.length]);

  // Use React Flow state hooks for measured node dimensions.
  // The onNodesChange handler captures dimension updates when nodes are rendered
  const [nodes, setNodes, onNodesChange] = useNodesState<Node>([]);
  const [edges, setEdges] = useEdgesState<Edge>([]);

  // Update nodes/edges when computed values change. Computed nodes carry no
  // size, and React Flow hides a node it has no size for until it has measured
  // it again: without the known size, every status or progress update would
  // blink the graph and let a click on a node fall through to the canvas. A
  // node whose size really changes is still re-measured by its ResizeObserver.
  useEffect(() => {
    setNodes((current) => {
      const measuredById = new Map(current.map((node) => [node.id, node.measured]));
      return computedNodes.map((node) => {
        const measured = measuredById.get(node.id);
        return measured ? { ...node, measured } : node;
      });
    });
    setEdges(computedEdges);
  }, [computedNodes, computedEdges, setNodes, setEdges]);

  // Hide graph until first measurement completes (initial load only).
  // canReveal gates on nodes being loaded; no resetKey = never re-hides on SSE updates.
  const graphReady = useGraphReady(setEdges, { canReveal: nodes.length > 0 });

  // ── Projected trigger overlay ─────────────────────────────────────────
  // Triggers applicable to the run's executed version, dimmed, with the one
  // that actually started this run highlighted. Render-time-only: appended
  // downstream of state so status overlays and reveal gating are untouched.
  const [selectedTriggerId, setSelectedTriggerId] = useState<string | null>(null);
  const [showTriggers, setShowTriggers] = useLocalStorage('flowGraphEditor.showTriggers', true);
  const triggersEnabled = !!triggerContext && showTriggers;
  const { schedules, webhooks } = useFlowTriggers(
    triggerContext?.flowId ?? undefined,
    triggersEnabled,
  );
  // Unpinned triggers follow "latest committed"; the run payload doesn't carry
  // the flow's current committed version, so fetch just this flow rather than
  // pulling (and polling) the whole flow list for one field.
  const { data: flow } = useFlow(
    triggersEnabled ? (triggerContext?.flowId ?? undefined) : undefined,
  );
  const committedVersion = flow?.committed_version ?? null;

  const startNode = nodes.find(
    (node) => (node.data as { type?: string } | undefined)?.type === 'start',
  );
  const startNodeId = startNode?.id ?? null;
  const startNodeX = startNode?.position.x ?? 0;
  const startNodeY = startNode?.position.y ?? 0;
  const triggerProjection = useMemo(() => {
    if (!triggersEnabled || !triggerContext || !startNodeId) return EMPTY_TRIGGER_PROJECTION;
    return buildRunTriggerProjection({
      run: triggerContext,
      schedules,
      webhooks,
      committedVersion,
      startPosition: { x: startNodeX, y: startNodeY },
      startNodeId,
      selectedTriggerId,
    });
  }, [
    triggersEnabled,
    triggerContext,
    schedules,
    webhooks,
    committedVersion,
    startNodeId,
    startNodeX,
    startNodeY,
    selectedTriggerId,
  ]);

  const selectedTriggerData = useMemo(() => {
    if (!selectedTriggerId) return null;
    const node = triggerProjection.nodes.find((n) => n.id === selectedTriggerId);
    return node ? (node.data as TriggerNodeData) : null;
  }, [selectedTriggerId, triggerProjection]);

  useEffect(() => {
    if (!selectedTriggerId) return;
    if (!triggerProjection.nodes.some((node) => node.id === selectedTriggerId)) {
      setSelectedTriggerId(null);
    }
  }, [selectedTriggerId, triggerProjection]);

  const { nodes: displayNodes, edges: displayEdges } = useMemo(
    () =>
      layerFlowGraph(
        [...nodes, ...triggerProjection.nodes],
        [...edges, ...triggerProjection.edges],
      ),
    [nodes, edges, triggerProjection.nodes, triggerProjection.edges],
  );

  // Handle node click to show detail panel
  const onNodeClick: NodeMouseHandler = useCallback((_event, node) => {
    if (isProjectedTriggerId(node.id)) {
      setSelectedTriggerId(node.id);
      setSelectedNodeId(null);
      setSelectedNodeName(null);
      return;
    }
    // Notes have no details to show.
    if (isAnnotationNode(node)) return;
    setSelectedTriggerId(null);
    const nodeData = node.data as Record<string, unknown>;
    const nodeType = nodeData.type as string;

    setSelectedNodeId(node.id);
    // Only set name for step/approval/decision/pause/wait_window (used by StepDetailPanel)
    if (
      nodeType === 'step' ||
      nodeType === 'approval' ||
      nodeType === 'decision' ||
      nodeType === 'pause' ||
      nodeType === 'wait_window'
    ) {
      setSelectedNodeName(nodeData.name as string);
    } else {
      setSelectedNodeName(null);
    }
  }, []);

  // Handle click on background to close panel
  const onPaneClick = useCallback(() => {
    setSelectedNodeId(null);
    setSelectedNodeName(null);
    setSelectedTriggerId(null);
  }, []);

  // Get selected step run(s) for detail panel
  const selectedStepRun = selectedNodeId ? stepRunByNodeId.get(selectedNodeId) || null : null;
  const selectedAllStepRuns = selectedNodeId ? allStepRunsByNodeId.get(selectedNodeId) || [] : [];
  // Live pull progress for the selected step while it is pulling its image
  const selectedPullProgress = useMemo(() => {
    if (!selectedStepRun || selectedStepRun.status !== 'RUNNING') return undefined;
    const pull =
      pullProgress?.get(selectedStepRun.id) ?? pullProgress?.get(selectedStepRun.step_id);
    return pull && !pull.done ? pull : undefined;
  }, [pullProgress, selectedStepRun]);
  const selectedNestedRuns = useMemo(() => {
    if (!selectedNodeId) return [];
    return selectedAllStepRuns.flatMap((sr) => nestedRunsByStepRunId.get(sr.id) || []);
  }, [nestedRunsByStepRunId, selectedAllStepRuns, selectedNodeId]);

  // Build node data for definition detail panel
  const selectedNodeData = useMemo(() => {
    if (!selectedNodeId) return null;
    const node = nodes.find((n) => n.id === selectedNodeId);
    return node ? (node.data as FlowGraphNodeData) : null;
  }, [selectedNodeId, nodes]);

  // The node panel is the flow editor's, in read-only mode. It wants the same
  // context the editor gives it, read here off the run's graph snapshot so the
  // panel describes the definition that actually ran.
  const allNodesSummary = useMemo(
    () =>
      nodes.map((node) => {
        const nodeData = node.data as FlowGraphNodeData;
        return {
          id: node.id,
          name: nodeData.name,
          type: nodeData.type,
          ...(nodeData.type === 'step'
            ? {
                handler: nodeData.handler,
                params: nodeData.params,
                target_selectors: nodeData.target_selectors,
              }
            : {}),
        };
      }),
    [nodes],
  );
  const runDefinitionOverride = useMemo(
    () => (graph ? { graph: graph as unknown as Record<string, unknown> } : undefined),
    [graph],
  );
  const runNodePanelProps = {
    allNodes: allNodesSummary,
    flowId,
    flowExecutionAffinity,
    flowStepTimeoutSeconds,
    flowTargetRoles: [],
    definitionOverride: runDefinitionOverride,
    widthStorageKey: 'runGraph.sidePanelWidth',
  };

  // Fit view on load
  useEffect(() => {
    if (nodes.length > 0) {
      const timeoutId = setTimeout(() => fitView({ padding: 0.16 }), 100);
      return () => clearTimeout(timeoutId);
    }
  }, [nodes.length, fitView]);

  if (!graph) {
    return (
      <div className="flex items-center justify-center h-64 text-muted-foreground">
        <div className="text-center">
          <p className="text-lg font-medium">No Graph Available</p>
          <p className="text-sm">This run uses v1 (steps-based) flow definition.</p>
        </div>
      </div>
    );
  }

  return (
    <div
      className="h-[calc(100vh-180px)] min-h-[500px] bg-background relative"
      style={{ visibility: graphReady ? 'visible' : 'hidden' }}
    >
      <ReactFlow
        zIndexMode="manual"
        nodes={displayNodes}
        edges={displayEdges}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        onNodesChange={onNodesChange}
        onNodeClick={onNodeClick}
        onPaneClick={onPaneClick}
        fitView
        fitViewOptions={{ padding: 0.16 }}
        zoomOnScroll
        minZoom={FLOW_MIN_ZOOM}
        maxZoom={1.5}
        proOptions={{ hideAttribution: true }}
        // Disable editing in run view - read-only visualization
        nodesDraggable={false}
        nodesConnectable={false}
        elementsSelectable={false}
        connectOnClick={false}
      >
        <Controls showInteractive={false} position="top-left" />
        <Background variant={BackgroundVariant.Dots} gap={12} size={1} />
        {triggerContext && (
          <Panel position="top-right" className="p-2">
            <Button
              type="button"
              variant={showTriggers ? 'secondary' : 'outline'}
              size="sm"
              aria-pressed={showTriggers}
              onClick={() => setShowTriggers((value) => !value)}
            >
              <Zap className="w-4 h-4 mr-1" />
              Triggers
            </Button>
          </Panel>
        )}
      </ReactFlow>

      {/* Side panels, at most one at a time: a projected trigger wins, then the
          executed step's run detail, then the node's definition. Panels built
          on ResizableSidePanel size themselves against their parent (the flow
          editor hands them a flex row), so host them in a full-height flex box
          that still lets canvas clicks through outside the panel itself —
          dropped straight into this relative root they render below the canvas
          and get clipped. */}
      {selectedTriggerId && selectedTriggerData ? (
        <div className="pointer-events-none absolute inset-0 z-10 flex justify-end [&>*]:pointer-events-auto">
          <TriggerPanel
            selection={parseTriggerId(selectedTriggerId) ?? { kind: selectedTriggerData.kind }}
            trigger={selectedTriggerData}
            overflow={selectedTriggerData.overflow}
            flowId={triggerContext?.flowId ?? undefined}
            committedVersion={committedVersion}
            hiddenPinnedCount={triggerProjection.hiddenPinnedCount}
            schedules={schedules}
            webhooks={webhooks}
            onClose={() => setSelectedTriggerId(null)}
          />
        </div>
      ) : selectedStepRun ? (
        <div className="pointer-events-none absolute inset-0 z-10 flex justify-end [&>*]:pointer-events-auto">
          <StepDetailPanel
            stepRun={selectedStepRun}
            allStepRuns={selectedAllStepRuns}
            nestedRuns={selectedNestedRuns}
            nodeId={selectedNodeId}
            nodeName={selectedNodeName}
            nodeData={selectedNodeData}
            nodePanelProps={runNodePanelProps}
            onClose={() => {
              setSelectedNodeId(null);
              setSelectedNodeName(null);
            }}
            terminalLines={terminalLines.filter((l) =>
              l.stepRunId
                ? l.stepRunId === selectedStepRun.id
                : l.stepId === selectedStepRun.step_id,
            )}
            terminalConnected={terminalConnected}
            terminalCompleted={terminalCompleted}
            pullProgress={selectedPullProgress}
          />
        </div>
      ) : selectedNodeId && selectedNodeData ? (
        <div className="pointer-events-none absolute inset-0 z-10 flex justify-end [&>*]:pointer-events-auto">
          <NodeEditorPanel
            readOnly
            nodeId={selectedNodeId}
            nodeData={selectedNodeData}
            onClose={() => {
              setSelectedNodeId(null);
              setSelectedNodeName(null);
            }}
            {...runNodePanelProps}
          />
        </div>
      ) : null}
    </div>
  );
}

export function RunGraphTab(props: RunGraphTabProps) {
  return (
    <ReactFlowProvider>
      <RunGraphTabInner {...props} />
    </ReactFlowProvider>
  );
}
