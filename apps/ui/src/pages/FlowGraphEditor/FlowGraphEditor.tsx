// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FlowGraphEditor - React Flow based visual editor for v2 flow graphs
 */
import { useCallback, useMemo, useState, useEffect, useLayoutEffect, useRef } from 'react';
import {
  ReactFlow,
  ReactFlowProvider,
  Controls,
  Background,
  BackgroundVariant,
  useNodesState,
  useEdgesState,
  useReactFlow,
  type Connection,
  type OnConnect,
  type Node,
  type Edge,
  Panel,
  EdgeLabelRenderer,
  type EdgeProps,
} from '@xyflow/react';
import { toast } from 'sonner';

import { Button } from '@/components/ui/button';
import { findNearestSegmentIndex, type Pt } from './smartEdgeRouting';
import { useEdgeRoute } from './useEdgeRoute';
import { EdgeLabel } from './EdgeLabel';
import {
  defaultEdgeLabel,
  labelAfterCaseRename,
  namesByHandle,
  shownEdgeLabel,
  type LabelSource,
} from './edgeLabels';
import {
  absoluteDragDeltas,
  createWaypointDragSnapshot,
  sameWaypoints,
  waypointsAfterDrag,
  type WaypointDragSnapshot,
} from './dragWaypoints';
import { useGraphReady } from './useGraphReady';
import { layerFlowGraph } from './layers';
import { reparentToContainer } from './containers';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import {
  Plus,
  UserCheck,
  PauseCircle,
  CalendarClock,
  RouteOff,
  Target,
  Type,
  Pencil,
  Trash2,
  GitBranch,
  GitMerge,
  Layers,
  StickyNote,
  Maximize,
  Cog,
  Split,
  Signpost,
  Repeat,
  Variable,
  Zap,
} from 'lucide-react';

import { flowNodeTypes } from './nodeTypes';
import { NodeEditorPanel } from './NodeEditorPanel';
import { MultiSelectPanel, type PartialTag } from './MultiSelectPanel';
import type { ReservedTags } from './NodeEditorPanel/StepTagsField';
import { TriggerNode } from './triggers/TriggerNode';
import { ProjectedTriggerEdge } from './triggers/ProjectedTriggerEdge';
import { TriggerPanel } from './triggers/TriggerPanel';
import {
  buildTriggerProjection,
  countEffectiveTriggers,
  EMPTY_TRIGGER_PROJECTION,
  findFlowCallers,
  isProjectedTriggerId,
  parseTriggerId,
  type TriggerNodeData,
} from './triggers/projection';
import { useFlowTriggers } from './triggers/useFlowTriggers';
import { useFlows } from '@/lib/queries';
import { useLocalStorage } from '@/lib/hooks/useLocalStorage';
import { type LocalSubscription } from './types';
import { apiDefaults } from '../../api/contract';
import type { FlowNetworkPolicy, FlowRunLimits, NotificationDestination } from '../../api/contract';
import { listNotificationDestinations, listFlowSubscriptions } from '../../api/client';
import {
  apiToReactFlow,
  reactFlowToApi,
  extractGraphSettings,
  buildEdgeVisuals,
  START_NODE_ID,
  TERMINAL_SUCCESS_ID,
  TERMINAL_FAILURE_ID,
  createStepNode,
  createApprovalNode,
  createDecisionNode,
  createBranchNode,
  createLoopWithEnd,
  createLoopEndNode,
  createSetVarsNode,
  createPauseNode,
  createWaitWindowNode,
  createTerminalNode,
  createForkNode,
  createJoinNode,
  createGroupNode,
  createAnnotationNode,
  edgeKey,
  createStartNode,
  getBlockingOutgoingEdgeForConnection,
  loopEndDockPosition,
  LOOP_DEFAULT_WIDTH,
  LOOP_DEFAULT_HEIGHT,
} from './mapping';
import { renameNodeIdInEdgeKey, renameNodeIdInEdges, renameNodeIdInNodes } from './nodeIds';
import { decisionHandleChanges } from './decisionOptions';
import { EditorPaneContext, useEditorPaneRef } from './editorPane';
import { usePrefetchHandlerTypeCatalog } from './handlerTypes';
import type {
  EdgeWaypoint,
  FlowGraphEditorProps,
  FlowGraphDefinition,
  FlowGraphSettings,
  FlowGraphNodeData,
  FlowGraphNode,
  FlowGraphEdge,
  FlowGraphEdgeData,
  Outcome,
  TargetRoleHint,
  FlowSavePayload,
  ExecutionAffinity,
  NotificationTemplateOverride,
  PortAnchor,
  PortAnchors,
} from './types';
import { FLOW_MIN_ZOOM } from '@/lib/flowZoom';

// Node types the palette / canvas drop can create (start is fixed; loop_end
// arrives paired with its loop). Single source of truth for addNode and the
// drag-drop cast.
type AddableNodeType =
  | 'step'
  | 'approval'
  | 'decision'
  | 'branch'
  | 'loop'
  | 'set_vars'
  | 'pause'
  | 'wait_window'
  | 'terminal'
  | 'fork'
  | 'join'
  | 'group'
  | 'annotation';

// Register custom node types
/** All limits off — the shape the settings panel edits before anything is set.
 *  Taken from the generated API defaults so it can't drift from the schema. */
const DEFAULT_RUN_LIMITS: FlowRunLimits = apiDefaults.FlowRunLimits;

/** No restrictions — the shape the settings panel edits before anything is set.
 *  The backend drops an all-defaults policy from definition_json entirely. */
const DEFAULT_NETWORK_POLICY: FlowNetworkPolicy = {
  egress: { ...apiDefaults.FlowEgressPolicy, allow: [], deny: [] },
};

const nodeTypes = {
  ...flowNodeTypes,
  triggerNode: TriggerNode,
};

// Register custom edge types - static to avoid remounts
// Selection state and callbacks are passed through edge.data
const edgeTypes = {
  default: DeletableEdge,
  termination: DeletableEdge,
  projected: ProjectedTriggerEdge,
};

// Canvas snap grid, shared by node dragging (snapGrid) and waypoint editing.
const GRID_SIZE = 15;

/** Keeps fitted graphs clear of the floating canvas panels (Add Node / Fit
 *  View / Triggers sit over the top-left corner, where a fitted graph's
 *  leftmost nodes — trigger cards included — would otherwise land). */
const FIT_VIEW_OPTIONS = { padding: 0.16 };

/** Snap a canvas coordinate to the editor grid. */
function snapToGridValue(v: number): number {
  return Math.round(v / GRID_SIZE) * GRID_SIZE;
}

/** Maximum manual routing points per edge (mirrors the API schema bound). */
const MAX_WAYPOINTS = 20;

function cloneMountedFiles<T>(mountedFiles: T): T {
  if (!Array.isArray(mountedFiles)) return mountedFiles;
  return mountedFiles.map((entry) =>
    entry && typeof entry === 'object' ? { ...(entry as Record<string, unknown>) } : entry,
  ) as T;
}

/** The node's tag map, `{}` for untagged nodes and node types without tags. */
function tagsOfNode(node: FlowGraphNode): Record<string, string> {
  const data = node.data as FlowGraphNodeData;
  return (data.type === 'step' && data.tags) || {};
}

/** Same pairs in the same order — key order reaches the saved definition. */
function sameTagEntries(a: Record<string, string>, b: Record<string, string>): boolean {
  const left = Object.entries(a);
  const right = Object.entries(b);
  return (
    left.length === right.length &&
    left.every(([key, value], index) => right[index][0] === key && right[index][1] === value)
  );
}

/**
 * Build a copy of `sourceNode` offset by +50/+50, named "<name> (copy)", with
 * no edges. Positions are parent-relative, so the copy keeps the source's
 * container (if any) and the offset moves it within that container; a
 * container copy keeps the source's frame size so its body fits. Loop heads
 * come back with a fresh docked end port in `companionNodes`. Returns null
 * for nodes that cannot be duplicated (start, loop_end). Pure: the caller
 * appends the result to the graph, so a batch can clone many nodes against
 * one growing `existingNodeIds` list.
 */
function cloneGraphNode(
  sourceNode: FlowGraphNode,
  existingNodeIds: string[],
): { newNode: FlowGraphNode; companionNodes: FlowGraphNode[] } | null {
  // Don't allow duplicating start nodes
  if (sourceNode.data.type === 'start') return null;

  const offsetPosition = {
    x: sourceNode.position.x + 50,
    y: sourceNode.position.y + 50,
  };

  let newNode: FlowGraphNode;
  // Companion nodes duplicated together with newNode (loop → docked end).
  let companionNodes: FlowGraphNode[] = [];
  const data = sourceNode.data;

  switch (data.type) {
    case 'step':
      newNode = createStepNode(offsetPosition, existingNodeIds, {
        tags: data.tags,
        name: `${data.name} (copy)`,
      });
      // Copy all data properties after creation
      newNode.data = {
        ...newNode.data,
        handler: data.handler,
        params: data.params ? { ...data.params } : {},
        config: data.config ? { ...data.config } : undefined,
        policy: data.policy ? { ...data.policy } : undefined,
        target_selectors: data.target_selectors
          ? (data.target_selectors as unknown[]).map((s) => ({
              ...(s as object),
            }))
          : undefined,
        outcomes: data.outcomes
          ? (data.outcomes as unknown[]).map((o) => ({ ...(o as object) }))
          : undefined,
        trigger_limit: data.trigger_limit,
        mounted_files: cloneMountedFiles(data.mounted_files),
        transport: data.transport,
      };
      break;
    case 'approval':
      newNode = createApprovalNode(offsetPosition, existingNodeIds, {
        name: `${data.name} (copy)`,
      });
      newNode.data = {
        ...newNode.data,
        handler: data.handler,
        config: data.config ? { ...data.config } : undefined,
        params: data.params ? { ...data.params } : undefined,
        policy: data.policy ? { ...data.policy } : undefined,
      };
      break;
    case 'decision':
      newNode = createDecisionNode(offsetPosition, existingNodeIds, {
        name: `${data.name} (copy)`,
      });
      newNode.data = {
        ...newNode.data,
        handler: data.handler,
        config: data.config ? { ...data.config } : undefined,
        params: data.params ? { ...data.params } : undefined,
        policy: data.policy ? { ...data.policy } : undefined,
        options: data.options ? data.options.map((o) => ({ ...o })) : [],
      };
      break;
    case 'pause':
      newNode = createPauseNode(offsetPosition, existingNodeIds, {
        name: `${data.name} (copy)`,
      });
      newNode.data = {
        ...newNode.data,
        handler: data.handler,
        config: data.config ? { ...data.config } : undefined,
        params: data.params ? { ...data.params } : undefined,
        policy: data.policy ? { ...data.policy } : undefined,
      };
      break;
    case 'wait_window':
      newNode = createWaitWindowNode(offsetPosition, existingNodeIds, {
        name: `${data.name} (copy)`,
      });
      newNode.data = {
        ...newNode.data,
        handler: data.handler,
        config: data.config ? { ...data.config } : undefined,
        params: data.params ? { ...data.params } : undefined,
        policy: data.policy ? { ...data.policy } : undefined,
      };
      break;
    case 'terminal':
      newNode = createTerminalNode(
        offsetPosition,
        (data.terminal_status as 'success' | 'failure') || 'success',
        existingNodeIds,
        { name: `${data.name} (copy)` },
      );
      break;
    case 'fork':
      newNode = createForkNode(offsetPosition, existingNodeIds, {
        name: `${data.name} (copy)`,
      });
      break;
    case 'join':
      newNode = createJoinNode(offsetPosition, data.join_mode || 'all', existingNodeIds, {
        name: `${data.name} (copy)`,
      });
      newNode.data = {
        ...newNode.data,
        failure_policy: data.failure_policy,
        cancel_policy: data.cancel_policy,
      };
      break;
    case 'annotation':
      newNode = createAnnotationNode(offsetPosition, existingNodeIds);
      newNode.data = { ...newNode.data, text: data.text, color: data.color };
      if (sourceNode.width != null) newNode.width = sourceNode.width;
      if (sourceNode.height != null) newNode.height = sourceNode.height;
      break;
    case 'group':
      newNode = createGroupNode(offsetPosition);
      newNode.data = {
        ...newNode.data,
        name: `${data.name} (copy)`,
      };
      break;
    case 'branch':
      newNode = createBranchNode(offsetPosition, existingNodeIds, {
        name: `${data.name} (copy)`,
      });
      newNode.data = {
        ...newNode.data,
        branch_mode: data.branch_mode,
        cases: data.cases ? data.cases.map((c) => ({ ...c })) : [],
        value_expr: data.value_expr,
        trigger_limit: data.trigger_limit,
      };
      break;
    case 'loop': {
      // A loop copy gets its own fresh docked end (loop_end is 1:1 with
      // its head, so the original's end cannot be shared).
      const pair = createLoopWithEnd(offsetPosition, existingNodeIds, {
        name: `${data.name} (copy)`,
      });
      newNode = pair.loop;
      companionNodes = [pair.end];
      newNode.data = {
        ...newNode.data,
        loop_mode: data.loop_mode,
        condition: data.condition,
        count: data.count,
        items_expr: data.items_expr,
        max_iterations: data.max_iterations,
        iteration_delay_sec: data.iteration_delay_sec,
        collect: data.collect,
        ...(data.on_body_failure && { on_body_failure: data.on_body_failure }),
        ...(data.max_parallel_iterations != null && {
          max_parallel_iterations: data.max_parallel_iterations,
        }),
        ...(data.parallel_failure_policy && {
          parallel_failure_policy: data.parallel_failure_policy,
        }),
      };
      break;
    }
    case 'set_vars':
      newNode = createSetVarsNode(offsetPosition, existingNodeIds, {
        name: `${data.name} (copy)`,
      });
      newNode.data = {
        ...newNode.data,
        assignments: data.assignments ? data.assignments.map((a) => ({ ...a })) : [],
        trigger_limit: data.trigger_limit,
      };
      break;
    // No loop_end case: end ports are 1:1 with their loop head and are
    // only created via createLoopWithEnd / the loop frame's restore chip.
    default:
      return null;
  }

  // A copy keeps its moved ports, so it looks like the original.
  if (data.port_anchors) newNode.data = { ...newNode.data, port_anchors: { ...data.port_anchors } };
  if (sourceNode.parentId) newNode.parentId = sourceNode.parentId;
  if (data.type === 'group' || data.type === 'loop') {
    if (sourceNode.width != null) newNode.width = sourceNode.width;
    if (sourceNode.height != null) newNode.height = sourceNode.height;
    if (sourceNode.style) newNode.style = { ...newNode.style, ...sourceNode.style };
  }

  return { newNode, companionNodes };
}

/**
 * Edge projection for the dirty-state hashes. Edges have no ids — identity is
 * (source, handle, target, outcome) — and array order carries no meaning, so
 * the projection is sorted by identity to keep the hash order-insensitive.
 */
function hashableEdges(edges: FlowGraphEdge[]) {
  return edges
    .map((e) => ({
      // Full identity quadruple (matching edgeKey), so even a type-only
      // difference between execution and termination edges reads as a change
      edgeType:
        e.type === 'termination' || e.data?.type === 'termination' ? 'termination' : 'execution',
      src: e.source,
      srcHandle: e.sourceHandle ?? null,
      tgt: e.target,
      srcOutcome: e.data?.source_outcome ?? null,
      // Normalized to null when absent so loaded and freshly-drawn edges agree
      wp: e.data?.waypoints ?? null,
      // Label text and placement are saved, so editing them is a change
      label: typeof e.label === 'string' ? e.label : null,
      labelOffset: e.data?.label_offset ?? null,
    }))
    .sort((a, b) => {
      const ka = `${a.edgeType}|${a.src}|${a.srcHandle}|${a.tgt}`;
      const kb = `${b.edgeType}|${b.src}|${b.srcHandle}|${b.tgt}`;
      return ka < kb ? -1 : ka > kb ? 1 : 0;
    });
}

// Default graph for new flows: a start node plus the two terminal outcomes,
// deliberately unwired — the author connects them as the flow takes shape.
const defaultGraph: FlowGraphDefinition = {
  nodes: [
    {
      id: START_NODE_ID,
      type: 'start',
      name: 'Start',
      position_x: 100,
      position_y: 200,
    },
    {
      id: TERMINAL_SUCCESS_ID,
      type: 'terminal',
      name: 'Success',
      terminal_status: 'success',
      position_x: 640,
      position_y: 120,
    },
    {
      id: TERMINAL_FAILURE_ID,
      type: 'terminal',
      name: 'Failure',
      terminal_status: 'failure',
      position_x: 640,
      position_y: 280,
    },
  ],
  edges: [],
};

// Inner component that uses useReactFlow (must be inside ReactFlowProvider)
function FlowGraphEditorInner({
  flowId,
  initialName = '',
  initialDescription = '',
  initialTags,
  initialDefinition,
  targetRoles: initialTargetRoles = [],
  initialStepTimeoutSeconds,
  initialExecutionAffinity = 'distributed',
  initialExecutionWorker = '',
  initialOutputs = {},
  initialNotificationTemplates,
  initialRunLimits,
  initialNetworkPolicy,
  readOnly = false,
  versioningInfo,
  onSave,
  onSaveDraft,
  onCommit,
  onRevertDraft,
  onRestoreVersion,
  onLoadVersions,
  onCompareVersions,
  onRunVersion,
  onLoadVersionDefinition,
  onSettingsStateChange,
  onVersioningStateChange,
}: FlowGraphEditorProps) {
  const { fitView, setCenter, getViewport, getNodes, screenToFlowPosition } = useReactFlow();

  // Initialize from provided definition or default, ensuring start node exists
  const initialData = useMemo(() => {
    const definition = initialDefinition || defaultGraph;
    const data = apiToReactFlow(definition);

    // Ensure start node exists
    const hasStart = data.nodes.some((n) => (n.data as FlowGraphNodeData).type === 'start');
    if (!hasStart) {
      const startNode = createStartNode(
        { x: 100, y: 200 },
        data.nodes.map((node) => node.id),
      );
      data.nodes.unshift(startNode);
      console.warn('FlowGraphEditor: No start node found, created default start node.');
    }

    // Remove duplicate start nodes (keep first)
    let foundStart = false;
    data.nodes = data.nodes.filter((n) => {
      if ((n.data as FlowGraphNodeData).type === 'start') {
        if (foundStart) {
          console.warn(`FlowGraphEditor: Removed duplicate start node "${n.id}".`);
          return false;
        }
        foundStart = true;
      }
      return true;
    });

    return data;
  }, [initialDefinition]);

  const [nodes, setNodes, onNodesChange] = useNodesState(initialData.nodes);
  const [edges, setEdges, onEdgesChange] = useEdgesState(initialData.edges);

  // Resync nodes/edges when initialDefinition prop changes externally (e.g., version switch)
  useEffect(() => {
    setNodes(initialData.nodes);
    setEdges(initialData.edges);
  }, [initialData, setNodes, setEdges]);

  // Hide graph until ReactFlow measures nodes and edges recalculate with obstacle avoidance.
  // Re-hides on definition change (e.g. version switch) to avoid stale-layout flash.
  const graphReady = useGraphReady(setEdges, { resetKey: initialDefinition });

  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [selectedEdgeId, setSelectedEdgeId] = useState<string | null>(null);
  const [editingNodeId, setEditingNodeId] = useState<string | null>(null);
  // Projected trigger overlay: selection is self-managed (projected nodes are
  // never in React Flow state, so RF's selection lifecycle cannot track them).
  const [selectedTriggerId, setSelectedTriggerId] = useState<string | null>(null);
  const [showTriggers, setShowTriggers] = useLocalStorage('flowGraphEditor.showTriggers', true);
  const containerRef = useRef<HTMLDivElement>(null);
  // Publish the editor's root to dialogs that centre on it (handler browser).
  const editorPaneRef = useEditorPaneRef();
  useLayoutEffect(() => {
    if (editorPaneRef) editorPaneRef.current = containerRef.current;
  });

  // Flow metadata
  const [flowName, setFlowName] = useState(initialName);
  const [flowDescription, setFlowDescription] = useState(initialDescription);
  const [flowTags, setFlowTags] = useState<Record<string, string>>(initialTags ?? {});
  const [stepTimeoutSeconds, setStepTimeoutSeconds] = useState<number | undefined>(
    initialStepTimeoutSeconds,
  );
  const [executionAffinity, setExecutionAffinity] =
    useState<ExecutionAffinity>(initialExecutionAffinity);
  const [executionWorker, setExecutionWorker] = useState(initialExecutionWorker);
  const [flowOutputs, setFlowOutputs] = useState(initialOutputs);
  const [notificationTemplates, setNotificationTemplates] = useState<NotificationTemplateOverride>(
    initialNotificationTemplates ?? {},
  );
  const [runLimits, setRunLimits] = useState<FlowRunLimits>(initialRunLimits ?? DEFAULT_RUN_LIMITS);
  // Graph-level engine settings live on the definition, not on the canvas, so
  // they are held here and written back on save (see reactFlowToApi).
  const initialGraphSettings = useMemo(
    () => (initialDefinition ? extractGraphSettings(initialDefinition) : {}),
    [initialDefinition],
  );
  const [graphSettings, setGraphSettings] = useState<FlowGraphSettings>(initialGraphSettings);
  const [networkPolicy, setNetworkPolicy] = useState<FlowNetworkPolicy>(
    initialNetworkPolicy ?? DEFAULT_NETWORK_POLICY,
  );
  // Controlled "Add Node" palette. A Popover (not a menu) keeps the drag source
  // mounted while dragging, so nodes can be dropped onto the empty canvas.
  const [addNodeMenuOpen, setAddNodeMenuOpen] = useState(false);

  // Track local changes for dirty detection
  // Start with initial hash to detect if editor has made changes
  const initialStateHash = useMemo(() => {
    return JSON.stringify({
      nodes: initialData.nodes.map((n) => ({
        id: n.id,
        data: n.data,
        pos: n.position,
        width: n.width,
        height: n.height,
      })),
      // No id in the projection and sorted by identity: edge identity is
      // (src, handle, tgt, outcome) and array order carries no meaning, so
      // delete + redraw of an identical edge is correctly not a change.
      edges: hashableEdges(initialData.edges),
      name: initialName,
      desc: initialDescription,
      tags: initialTags ?? {},
      targetRoles: initialTargetRoles,
      stepTimeout: initialStepTimeoutSeconds ?? null,
      affinity: initialExecutionAffinity,
      worker: initialExecutionWorker,
      outputs: initialOutputs,
      notifTemplates: initialNotificationTemplates ?? {},
      runLimits: initialRunLimits ?? DEFAULT_RUN_LIMITS,
      networkPolicy: initialNetworkPolicy ?? DEFAULT_NETWORK_POLICY,
      graphSettings: initialGraphSettings,
    });
  }, [
    initialData,
    initialName,
    initialDescription,
    initialTags,
    initialTargetRoles,
    initialStepTimeoutSeconds,
    initialExecutionAffinity,
    initialExecutionWorker,
    initialOutputs,
    initialNotificationTemplates,
    initialRunLimits,
    initialNetworkPolicy,
  ]);

  const [lastSavedHash, setLastSavedHash] = useState(initialStateHash);
  // Each node's data as last saved, for the step panel's edited marks.
  const savedNodeDataById = useMemo(() => {
    const byId = new Map<string, FlowGraphNodeData>();
    try {
      const saved = JSON.parse(lastSavedHash) as {
        nodes?: Array<{ id: string; data: FlowGraphNodeData }>;
      };
      for (const node of saved.nodes ?? []) byId.set(node.id, node.data);
    } catch {
      // The hash is always JSON; an unreadable one only drops the marks.
    }
    return byId;
  }, [lastSavedHash]);
  // Nodes renamed since the last save: current ID -> the ID it was saved under.
  // A save makes the current IDs the saved ones, so it starts the map afresh.
  const [renamedSinceSave, setRenamedSinceSave] = useState<Record<string, string>>({});
  const [renamesSavedHash, setRenamesSavedHash] = useState(lastSavedHash);
  if (renamesSavedHash !== lastSavedHash) {
    setRenamesSavedHash(lastSavedHash);
    setRenamedSinceSave({});
  }
  // Counts the resyncs below. A save reads it to tell whether the page's
  // reload of the flow already moved the saved baseline while it was in flight.
  const resyncCountRef = useRef(0);

  // Resync metadata when parent passes new props (e.g., version restore)
  useEffect(() => {
    // Skip if nothing actually changed (avoids re-render loops from unstable object refs)
    if (initialStateHash === lastSavedHash) return;
    resyncCountRef.current += 1;
    setFlowName(initialName);
    setFlowDescription(initialDescription);
    setFlowTags(initialTags ?? {});
    setFlowTargetRoles(initialTargetRoles);
    setStepTimeoutSeconds(initialStepTimeoutSeconds);
    setExecutionAffinity(initialExecutionAffinity);
    setExecutionWorker(initialExecutionWorker);
    setFlowOutputs(initialOutputs);
    setNotificationTemplates(initialNotificationTemplates ?? {});
    setRunLimits(initialRunLimits ?? DEFAULT_RUN_LIMITS);
    setNetworkPolicy(initialNetworkPolicy ?? DEFAULT_NETWORK_POLICY);
    setGraphSettings(initialGraphSettings);
    setLastSavedHash(initialStateHash);
  }, [initialStateHash]); // hash captures all initial* fields

  // Flow-level settings derived from the Form graph.
  const [flowTargetRoles, setFlowTargetRoles] = useState<TargetRoleHint[]>(initialTargetRoles);

  // Compute current state hash for dirty detection
  const currentStateHash = useMemo(() => {
    return JSON.stringify({
      nodes: nodes.map((n) => ({
        id: n.id,
        data: n.data,
        pos: n.position,
        width: n.width,
        height: n.height,
      })),
      edges: hashableEdges(edges),
      name: flowName,
      desc: flowDescription,
      tags: flowTags,
      targetRoles: flowTargetRoles,
      stepTimeout: stepTimeoutSeconds ?? null,
      affinity: executionAffinity,
      worker: executionWorker,
      outputs: flowOutputs,
      notifTemplates: notificationTemplates,
      runLimits,
      networkPolicy,
      graphSettings,
    });
  }, [
    nodes,
    edges,
    flowName,
    flowDescription,
    flowTags,
    flowTargetRoles,
    stepTimeoutSeconds,
    executionAffinity,
    executionWorker,
    flowOutputs,
    notificationTemplates,
    runLimits,
    networkPolicy,
    graphSettings,
  ]);

  // Local unsaved changes are distinct from a persisted draft that still differs
  // from the last commit. The UI needs both signals.
  const hasUnsavedChanges = currentStateHash !== lastSavedHash;
  const hasPersistedDraftChanges =
    flowId != null &&
    ((versioningInfo?.isDirty ?? false) || versioningInfo?.committedVersion === null);
  const hasDraftChanges = hasUnsavedChanges || hasPersistedDraftChanges;

  // Notification subscriptions (local state - synced via FlowSettingsPanel for existing flows)
  const [flowSubscriptions, setFlowSubscriptions] = useState<LocalSubscription[]>([]);
  const [availableDestinations, setAvailableDestinations] = useState<NotificationDestination[]>([]);

  // Load available notification destinations and existing subscriptions on mount
  useEffect(() => {
    if (readOnly) return;

    // Load destinations
    listNotificationDestinations()
      .then(setAvailableDestinations)
      .catch(() => {
        // Non-blocking if destinations fail to load
      });

    // Load existing subscriptions if editing an existing flow
    if (flowId) {
      listFlowSubscriptions(flowId)
        .then((subs) => {
          const localSubs: LocalSubscription[] = subs.map((s) => ({
            id: s.id,
            destination_id: s.destination_id,
            destination_name: s.destination_name || 'Unknown',
            event: s.event,
          }));
          setFlowSubscriptions(localSubs);
        })
        .catch(() => {
          // Non-blocking if subscriptions fail to load
        });
    }
  }, [readOnly, flowId]);

  // Push settings state to parent for external Settings tab rendering
  useEffect(() => {
    if (!onSettingsStateChange) return;
    onSettingsStateChange({
      flowId,
      flowName,
      flowDescription,
      flowTags,
      targetRoles: flowTargetRoles,
      stepTimeoutSeconds,
      executionAffinity,
      executionWorker,
      outputs: flowOutputs,
      notificationTemplates,
      runLimits,
      networkPolicy,
      graphSettings,
      subscriptions: flowSubscriptions,
      availableDestinations,
      isDirty: hasUnsavedChanges,
      committedVersion: versioningInfo?.committedVersion ?? null,
      hasDraftChanges,
      setFlowName,
      setFlowDescription,
      setFlowTags,
      setTargetRoles: setFlowTargetRoles,
      setStepTimeoutSeconds,
      setExecutionAffinity,
      setExecutionWorker,
      setOutputs: setFlowOutputs,
      setNotificationTemplates,
      setRunLimits,
      setNetworkPolicy,
      setGraphSettings,
      setSubscriptions: setFlowSubscriptions,
    });

    // Clearing on unmount is this editor's job, not the page's: the page's own
    // effects run after its children's, so a reset there would wipe the state
    // this effect just pushed.
    return () => onSettingsStateChange(null);
  }, [
    onSettingsStateChange,
    flowId,
    flowName,
    flowDescription,
    flowTags,
    flowTargetRoles,
    stepTimeoutSeconds,
    executionAffinity,
    executionWorker,
    flowOutputs,
    notificationTemplates,
    runLimits,
    networkPolicy,
    graphSettings,
    flowSubscriptions,
    availableDestinations,
    hasUnsavedChanges,
    versioningInfo?.committedVersion,
    hasDraftChanges,
  ]);

  // Delete confirmation dialog state. One dialog serves both the single-node
  // path (toolbar / editor panel / keyboard) and the multi-selection panel:
  // `nodeIds` holds the whole set, `nodeName` names it when it is one node.
  const [deleteConfirm, setDeleteConfirm] = useState<{
    open: boolean;
    nodeIds: string[];
    nodeName: string;
    connectionCount: number;
  }>({ open: false, nodeIds: [], nodeName: '', connectionCount: 0 });

  // Get selected node data for editor panel
  const editingNodeData = useMemo(() => {
    if (!editingNodeId) return null;
    const node = nodes.find((n) => n.id === editingNodeId);
    return node ? (node.data as FlowGraphNodeData) : null;
  }, [editingNodeId, nodes]);

  // Get selected node data for read-only detail panel
  const selectedNodeData = useMemo(() => {
    if (!selectedNodeId) return null;
    const node = nodes.find((n) => n.id === selectedNodeId);
    return node ? (node.data as FlowGraphNodeData) : null;
  }, [selectedNodeId, nodes]);

  // Get all nodes summary for editor selectors and node-id de-duplication
  const allNodesSummary = useMemo(() => {
    return nodes.map((n) => {
      const data = n.data as FlowGraphNodeData;
      return {
        id: n.id,
        name: data.name,
        type: data.type,
        ...(data.type === 'step'
          ? {
              handler: data.handler,
              params: data.params,
              target_selectors: data.target_selectors,
            }
          : {}),
      };
    });
  }, [nodes]);

  // Handle node edit
  const handleNodeEdit = useCallback((nodeId: string) => {
    setEditingNodeId(nodeId);
  }, []);

  // Request deletion of a set of nodes - shows the confirmation dialog.
  // Start nodes and projected trigger nodes are never deletable and drop out
  // of the set silently; an empty set is a no-op.
  const requestNodesDelete = useCallback(
    (nodeIds: string[]) => {
      const byId = new Map(nodes.map((n) => [n.id, n]));
      const deletable = nodeIds.filter((id) => {
        // Projected trigger nodes are not graph state and can never be deleted here
        if (isProjectedTriggerId(id)) return false;
        // Don't delete start node
        const node = byId.get(id);
        return !(node && (node.data as FlowGraphNodeData).type === 'start');
      });
      if (deletable.length === 0) return;

      // Count connected edges (each edge once, even when both ends go)
      const removed = new Set(deletable);
      const connectedEdges = edges.filter((e) => removed.has(e.source) || removed.has(e.target));
      const first = byId.get(deletable[0]);
      const nodeName = first ? (first.data as FlowGraphNodeData).name : deletable[0];

      // Show confirmation dialog
      setDeleteConfirm({
        open: true,
        nodeIds: deletable,
        nodeName,
        connectionCount: connectedEdges.length,
      });
    },
    [nodes, edges],
  );

  // Request node deletion - shows confirmation dialog if needed
  const requestNodeDelete = useCallback(
    (nodeId: string) => requestNodesDelete([nodeId]),
    [requestNodesDelete],
  );

  // Actually delete the nodes (called after confirmation)
  const executeNodesDelete = useCallback(
    (nodeIds: string[]) => {
      // Remove the nodes; re-home any children one level up (a deleted
      // container must not leave orphans pointing at a missing parentId).
      // Promoting to the deleted node's OWN parent keeps the position math
      // valid for nested containers: child position + deleted's position is
      // exactly the child's position relative to the grandparent (or absolute
      // when the deleted container was top-level). When several nested
      // containers go at once the child walks up until it reaches a survivor.
      // Deleting a loop head also deletes its paired Loop End port(s)
      // (loop_ref points at the head; an end without its loop is meaningless).
      // Compute the removal set from the current nodes BEFORE the state
      // updates: both updaters below must stay pure (a set mutated inside
      // setNodes and read by setEdges only works while React processes the
      // queues in that order).
      const removedIds = new Set<string>(nodeIds);
      const loopHeads = new Set(
        nodes
          .filter(
            (n) =>
              removedIds.has(n.id) && (n.data as FlowGraphNodeData | undefined)?.type === 'loop',
          )
          .map((n) => n.id),
      );
      if (loopHeads.size > 0) {
        for (const n of nodes) {
          const d = n.data as FlowGraphNodeData;
          if (d.type === 'loop_end' && d.loop_ref && loopHeads.has(d.loop_ref)) {
            removedIds.add(n.id);
          }
        }
      }
      setNodes((nds) => {
        const byId = new Map(nds.map((n) => [n.id, n]));
        return nds
          .filter((n) => !removedIds.has(n.id))
          .map((n) => {
            if (!n.parentId || !removedIds.has(n.parentId)) return n;
            // Walk up through every removed ancestor, accumulating offsets.
            let parentId: string | undefined = n.parentId;
            let x = n.position.x;
            let y = n.position.y;
            const seen = new Set<string>();
            while (parentId && removedIds.has(parentId) && !seen.has(parentId)) {
              seen.add(parentId);
              const parent = byId.get(parentId);
              x += parent?.position.x ?? 0;
              y += parent?.position.y ?? 0;
              parentId = parent?.parentId;
            }
            return { ...n, parentId, extent: undefined, position: { x, y } };
          }) as FlowGraphNode[];
      });
      // Remove all edges connected to any removed node
      setEdges(
        (eds) =>
          eds.filter(
            (e) => !removedIds.has(e.source) && !removedIds.has(e.target),
          ) as FlowGraphEdge[],
      );
      // Close editor panel if editing one of these nodes
      if (editingNodeId && removedIds.has(editingNodeId)) {
        setEditingNodeId(null);
      }
      // Clear selection
      setSelectedNodeId(null);
      // Close dialog
      setDeleteConfirm((prev) => ({ ...prev, open: false }));
    },
    [nodes, editingNodeId, setNodes, setEdges],
  );

  // Update node data from editor panel
  const handleNodeUpdate = useCallback(
    (nodeId: string, updates: Partial<FlowGraphNodeData>) => {
      // Cascade: removing a branch case must also remove the edge wired to its
      // `case:<id>` handle — a dangling edge would silently reference an
      // outcome that no longer exists.
      // Decision options: same cascade, plus an option whose id changed moves
      // the edge on its old `case:<id>` handle to the new one.
      if ('options' in updates && Array.isArray(updates.options)) {
        const nextOptions = updates.options;
        const current = getNodes().find((n) => n.id === nodeId)?.data as
          | FlowGraphNodeData
          | undefined;
        const previousOptions = current?.type === 'decision' ? (current.options ?? []) : [];
        const handleChanges = decisionHandleChanges(previousOptions, nextOptions);
        const labelByHandle = namesByHandle(nextOptions);
        const oldLabelByHandle = namesByHandle(previousOptions);
        setEdges(
          (eds) =>
            eds
              .filter((e) => {
                if (e.source !== nodeId || !e.sourceHandle?.startsWith('case:')) return true;
                return handleChanges.get(e.sourceHandle) !== null;
              })
              .map((e) => {
                if (e.source !== nodeId || !e.sourceHandle?.startsWith('case:')) return e;
                const handle = handleChanges.get(e.sourceHandle) ?? e.sourceHandle;
                // A label typed by hand survives renaming the option; a stored
                // copy of the old name is dropped so the default shows.
                const label = labelAfterCaseRename(
                  typeof e.label === 'string' ? e.label : undefined,
                  oldLabelByHandle.get(e.sourceHandle),
                  labelByHandle.get(handle),
                );
                if (handle === e.sourceHandle) return { ...e, label };
                const edgeData = e.data as FlowGraphEdgeData | undefined;
                return {
                  ...e,
                  id: edgeKey({
                    source: e.source,
                    source_outcome: handle,
                    target: e.target,
                    type: edgeData?.type ?? 'execution',
                  }),
                  sourceHandle: handle,
                  data: { ...edgeData, source_outcome: handle as Outcome },
                  label,
                };
              }) as FlowGraphEdge[],
        );
      }
      if ('cases' in updates && Array.isArray(updates.cases)) {
        // Default labels follow a rename by themselves. Older flows stored the
        // case name as the label; drop that copy on rename so the new name
        // shows. A label the user typed by hand is kept.
        const labelByHandle = namesByHandle(updates.cases);
        const current = getNodes().find((n) => n.id === nodeId)?.data as
          | FlowGraphNodeData
          | undefined;
        const oldLabelByHandle = namesByHandle(
          current?.type === 'branch' ? current.cases : undefined,
        );
        setEdges(
          (eds) =>
            eds
              .filter(
                (e) =>
                  e.source !== nodeId ||
                  !e.sourceHandle?.startsWith('case:') ||
                  labelByHandle.has(e.sourceHandle),
              )
              .map((e) =>
                e.source === nodeId && e.sourceHandle?.startsWith('case:')
                  ? {
                      ...e,
                      label: labelAfterCaseRename(
                        typeof e.label === 'string' ? e.label : undefined,
                        oldLabelByHandle.get(e.sourceHandle),
                        labelByHandle.get(e.sourceHandle),
                      ),
                    }
                  : e,
              ) as FlowGraphEdge[],
        );
      }
      setNodes(
        (nds) =>
          nds.map((n) => {
            if (n.id !== nodeId) return n;
            return {
              ...n,
              data: { ...n.data, ...updates },
            };
          }) as FlowGraphNode[],
      );
    },
    [getNodes, setNodes, setEdges],
  );

  const handleNodeRename = useCallback(
    (nodeId: string, newNodeId: string, updates?: Partial<FlowGraphNodeData>) => {
      if (!newNodeId || newNodeId === nodeId) {
        if (updates) {
          handleNodeUpdate(nodeId, updates);
        }
        return;
      }

      setNodes((currentNodes) => {
        const renamedNodes = renameNodeIdInNodes(
          currentNodes as FlowGraphNode[],
          nodeId,
          newNodeId,
        );
        if (!updates) return renamedNodes;

        return renamedNodes.map((node) =>
          node.id === newNodeId ? { ...node, data: { ...node.data, ...updates } } : node,
        ) as FlowGraphNode[];
      });
      setEdges((currentEdges) =>
        renameNodeIdInEdges(currentEdges as FlowGraphEdge[], nodeId, newNodeId),
      );
      // Derived edge keys embed node ids — keep edge selection on the renamed edge.
      setSelectedEdgeId((current) => renameNodeIdInEdgeKey(current, nodeId, newNodeId));
      setSelectedNodeId((currentNodeId) => (currentNodeId === nodeId ? newNodeId : currentNodeId));
      setEditingNodeId((currentNodeId) => (currentNodeId === nodeId ? newNodeId : currentNodeId));
      // Remember the ID the node was saved under, so its panel still finds
      // the saved values to mark edits against.
      setRenamedSinceSave((current) => {
        const next = { ...current };
        delete next[nodeId];
        next[newNodeId] = current[nodeId] ?? nodeId;
        return next;
      });
      setDeleteConfirm((current) =>
        current.nodeIds.includes(nodeId)
          ? {
              ...current,
              nodeIds: current.nodeIds.map((id) => (id === nodeId ? newNodeId : id)),
            }
          : current,
      );
    },
    [handleNodeUpdate, setEdges, setNodes],
  );

  // Duplicate a node - creates a copy with offset position
  const handleNodeDuplicate = useCallback(
    (nodeId: string) => {
      const sourceNode = nodes.find((n) => n.id === nodeId);
      if (!sourceNode) return;
      const clone = cloneGraphNode(
        sourceNode,
        nodes.map((node) => node.id),
      );
      if (!clone) return;

      setNodes((nds) => [...nds, clone.newNode, ...clone.companionNodes] as FlowGraphNode[]);

      // Select the new node
      setSelectedNodeId(clone.newNode.id);
    },
    [nodes, setNodes],
  );

  // Multi-selection. React Flow's per-node `selected` flag is the source of
  // truth (ctrl/meta-click and drag-select maintain it); `selectedNodeId` only
  // remembers the last click. Start nodes and loop-end ports never take part:
  // neither can be cloned and only loop heads decide an end port's fate.
  const selectedNodes = useMemo(
    () =>
      nodes.filter((n) => {
        if (!n.selected || isProjectedTriggerId(n.id)) return false;
        const type = (n.data as FlowGraphNodeData | undefined)?.type;
        return type !== 'start' && type !== 'loop_end';
      }),
    [nodes],
  );
  const showMultiSelectPanel = !readOnly && selectedNodes.length >= 2;

  // Only step nodes carry tags in the editor (the approval editor has no tags
  // field and the save mapping drops them for other node types).
  const taggableNodes = useMemo(
    () => selectedNodes.filter((n) => (n.data as FlowGraphNodeData).type === 'step'),
    [selectedNodes],
  );

  // Tags every taggable selected node carries with the same value.
  const sharedTags = useMemo((): Record<string, string> => {
    const [first, ...rest] = taggableNodes;
    if (!first) return {};
    const shared: Record<string, string> = {};
    for (const [key, value] of Object.entries(tagsOfNode(first))) {
      if (rest.every((n) => tagsOfNode(n)[key] === value)) shared[key] = value;
    }
    return shared;
  }, [taggableNodes]);

  // Pairs present on some taggable selected nodes only (or with values that
  // differ between them), with how many nodes carry each exact pair.
  const partialTags = useMemo((): PartialTag[] => {
    const counts = new Map<string, PartialTag>();
    for (const n of taggableNodes) {
      for (const [key, value] of Object.entries(tagsOfNode(n))) {
        if (sharedTags[key] === value) continue;
        const id = `${key}=${value}`;
        const entry = counts.get(id);
        if (entry) entry.onCount += 1;
        else counts.set(id, { key, value, onCount: 1 });
      }
    }
    return [...counts.values()].sort(
      (a, b) => a.key.localeCompare(b.key) || a.value.localeCompare(b.value),
    );
  }, [taggableNodes, sharedTags]);

  // The popover shows the shared chips only, but a pair added there lands on
  // every taggable node, so the cap must count the busiest node's own tags
  // as well. Shared keys are a subset of every node's keys, so the difference
  // of the counts is exactly that node's non-shared tags.
  const reservedTags = useMemo((): ReservedTags | undefined => {
    const sharedCount = Object.keys(sharedTags).length;
    let busiest: ReservedTags | undefined;
    for (const n of taggableNodes) {
      const count = Object.keys(tagsOfNode(n)).length - sharedCount;
      if (count > 0 && (!busiest || count > busiest.count)) {
        busiest = { count, stepName: (n.data as FlowGraphNodeData).name };
      }
    }
    return busiest;
  }, [taggableNodes, sharedTags]);

  // Apply an edit of the shared tags to every taggable selected node: a key
  // dropped from the shared set goes away everywhere, an added or changed pair
  // lands everywhere, and each node's own non-shared tags stay untouched.
  // Each node keeps its key order and is written only when its map actually
  // changes: the dirty check and the saved definition both see key order, so
  // an add undone by a remove must leave the graph exactly as it was.
  const handleSharedTagsChange = useCallback(
    (next: Record<string, string>) => {
      const nextEntries = Object.entries(next);
      const nextByKey = new Map(nextEntries);
      const wasShared = new Set(Object.keys(sharedTags));
      for (const n of taggableNodes) {
        const current = tagsOfNode(n);
        const merged: Record<string, string> = {};
        const placed = new Set<string>();
        for (const [key, value] of Object.entries(current)) {
          const edited = nextByKey.get(key);
          if (edited !== undefined) merged[key] = edited;
          else if (!wasShared.has(key)) merged[key] = value;
          // A shared key missing from `next` was removed; it goes away here too.
          else continue;
          placed.add(key);
        }
        for (const [key, value] of nextEntries) {
          if (!placed.has(key)) merged[key] = value;
        }
        if (sameTagEntries(current, merged)) continue;
        // An empty map is stored as no `tags` at all, the shape the graph
        // loads with, so emptying a node's tags does not read as a change.
        handleNodeUpdate(n.id, {
          tags: Object.keys(merged).length > 0 ? merged : undefined,
        });
      }
    },
    [taggableNodes, sharedTags, handleNodeUpdate],
  );

  // Clone every selected node in one state update, then move the selection
  // onto the clones so a second Clone / Delete acts on them. Containers go
  // first (React Flow wants a parent ahead of its children, and a child needs
  // its parent's clone id): a child whose container is cloned too joins the
  // container's copy at its original relative position — the copy already
  // carries the offset — while any other child stays in its own container
  // and takes the offset itself.
  const handleSelectionClone = useCallback(() => {
    const existingNodeIds = nodes.map((node) => node.id);
    const byId = new Map(nodes.map((n) => [n.id, n]));
    const depthOf = (node: FlowGraphNode): number => {
      let depth = 0;
      const seen = new Set<string>([node.id]);
      let parentId = node.parentId;
      while (parentId && !seen.has(parentId)) {
        seen.add(parentId);
        depth += 1;
        parentId = byId.get(parentId)?.parentId;
      }
      return depth;
    };
    const cloneIdBySource = new Map<string, string>();
    const clones: FlowGraphNode[] = [];
    for (const sourceNode of [...selectedNodes].sort((a, b) => depthOf(a) - depthOf(b))) {
      const clone = cloneGraphNode(sourceNode, existingNodeIds);
      if (!clone) continue;
      const clonedParentId = sourceNode.parentId && cloneIdBySource.get(sourceNode.parentId);
      if (clonedParentId) {
        clone.newNode.parentId = clonedParentId;
        clone.newNode.position = { ...sourceNode.position };
      }
      cloneIdBySource.set(sourceNode.id, clone.newNode.id);
      const added = [clone.newNode, ...clone.companionNodes];
      for (const n of added) existingNodeIds.push(n.id);
      clones.push(...added);
    }
    if (clones.length === 0) return;
    setNodes(
      (nds) =>
        [
          ...nds.map((n) => (n.selected ? { ...n, selected: false } : n)),
          ...clones.map((n) => ({ ...n, selected: true })),
        ] as FlowGraphNode[],
    );
    setSelectedNodeId(null);
    setSelectedEdgeId(null);
  }, [nodes, selectedNodes, setNodes]);

  const handleSelectionDelete = useCallback(() => {
    requestNodesDelete(selectedNodes.map((n) => n.id));
  }, [selectedNodes, requestNodesDelete]);

  // Close editor panel
  const handleCloseEditor = useCallback(() => {
    setEditingNodeId(null);
  }, []);

  // Delete selected edge
  const handleEdgeDelete = useCallback(
    (edgeId: string) => {
      setEdges((eds) => eds.filter((e) => e.id !== edgeId) as FlowGraphEdge[]);
      setSelectedEdgeId(null);
    },
    [setEdges],
  );

  // Replace an edge's manual routing points (undefined resets to automatic).
  // Mutating the base edge state means waypoints flow into reactFlowToApi
  // (save payload) and the dirty-state hash without further wiring.
  const handleEdgeWaypointsChange = useCallback(
    (edgeId: string, waypoints: EdgeWaypoint[] | undefined) => {
      setEdges(
        (eds) =>
          eds.map((e) =>
            e.id !== edgeId
              ? e
              : {
                  ...e,
                  data: {
                    ...e.data,
                    waypoints: waypoints?.length ? waypoints : undefined,
                  },
                },
          ) as FlowGraphEdge[],
      );
    },
    [setEdges],
  );

  // Set or clear an edge's label text and/or its offset from the midpoint.
  const handleEdgeLabelChange = useCallback(
    (
      edgeId: string,
      change: {
        label?: string | undefined;
        label_offset?: EdgeWaypoint | undefined;
      },
    ) => {
      setEdges(
        (eds) =>
          eds.map((e) => {
            if (e.id !== edgeId) return e;
            const next = { ...e, data: { ...e.data } } as FlowGraphEdge;
            // The edge drops label_offset itself when its label disappears
            // (a default label still shows, so its place is kept).
            if ('label' in change) next.label = change.label;
            if ('label_offset' in change) {
              if (change.label_offset) next.data!.label_offset = change.label_offset;
              else delete next.data!.label_offset;
            }
            return next;
          }) as FlowGraphEdge[],
      );
    },
    [setEdges],
  );

  // Move one of a node's ports to a compass point (undefined puts it back).
  // Mutating the base node state means the move flows into reactFlowToApi
  // (save payload) and the dirty-state hash without further wiring.
  const handlePortAnchorChange = useCallback(
    (nodeId: string, port: string, anchor: PortAnchor | undefined) => {
      setNodes(
        (nds) =>
          nds.map((n) => {
            if (n.id !== nodeId) return n;
            const { port_anchors: current, ...data } = n.data as FlowGraphNodeData;
            const next: PortAnchors = {
              ...(current as PortAnchors | undefined),
            };
            if (anchor) next[port] = anchor;
            else delete next[port];
            // Absent, never empty: no moved ports means none listed.
            return {
              ...n,
              data: Object.keys(next).length > 0 ? { ...data, port_anchors: next } : data,
            };
          }) as FlowGraphNode[],
      );
    },
    [setNodes],
  );

  // Keyboard delete handler
  useEffect(() => {
    if (readOnly) return;

    const handleKeyDown = (event: KeyboardEvent) => {
      // Check if Delete or Backspace key
      if (event.key !== 'Delete' && event.key !== 'Backspace') return;

      // Don't handle if focus is in an input, textarea, or contentEditable
      const target = event.target as HTMLElement;
      if (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable) {
        return;
      }

      // Delete selected edge
      if (selectedEdgeId) {
        event.preventDefault();
        handleEdgeDelete(selectedEdgeId);
        return;
      }

      // Delete the whole multi-selection (with confirmation)
      if (selectedNodes.length >= 2) {
        event.preventDefault();
        requestNodesDelete(selectedNodes.map((n) => n.id));
        return;
      }

      // Delete selected node (with confirmation)
      if (selectedNodeId) {
        const node = nodes.find((n) => n.id === selectedNodeId);
        if (node && (node.data as FlowGraphNodeData).type === 'start') return;
        event.preventDefault();
        requestNodeDelete(selectedNodeId);
      }
    };

    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [
    readOnly,
    selectedNodeId,
    selectedEdgeId,
    selectedNodes,
    nodes,
    requestNodeDelete,
    requestNodesDelete,
    handleEdgeDelete,
  ]);

  // Recreate a loop's docked end port (after an accidental delete, or for an
  // imported graph whose loop has no end). Placed at the frame's inner
  // bottom-right, loop_ref pre-paired.
  const restoreLoopEnd = useCallback(
    (loopId: string) => {
      setNodes((nds) => {
        const loop = nds.find((n) => n.id === loopId);
        if (!loop) return nds;
        const w = loop.measured?.width ?? loop.width ?? LOOP_DEFAULT_WIDTH;
        const h = loop.measured?.height ?? loop.height ?? LOOP_DEFAULT_HEIGHT;
        const end = createLoopEndNode(
          // Same formula the re-dock effect below uses, so the restored port
          // does not visibly jump on the next render.
          loopEndDockPosition(w, h),
          nds.map((n) => n.id),
          { loopRef: loopId },
        );
        end.parentId = loopId;
        end.draggable = false;
        return [...nds, end] as FlowGraphNode[];
      });
    },
    [setNodes],
  );

  // Keep each end port docked at its loop frame's inner bottom-right — the
  // mirror of the start port pinned at the top-left. Runs after any node
  // change (resize included); returns the same array when nothing moved, so
  // it settles without looping.
  useEffect(() => {
    setNodes((nds) => {
      const loopsById = new Map(
        nds.filter((n) => (n.data as FlowGraphNodeData).type === 'loop').map((n) => [n.id, n]),
      );
      let changed = false;
      const next = nds.map((n) => {
        const d = n.data as FlowGraphNodeData;
        if (d.type !== 'loop_end' || !n.parentId) return n;
        const loop = loopsById.get(n.parentId);
        if (!loop) return n;
        const w = loop.measured?.width ?? loop.width ?? LOOP_DEFAULT_WIDTH;
        const h = loop.measured?.height ?? loop.height ?? LOOP_DEFAULT_HEIGHT;
        const { x, y } = loopEndDockPosition(w, h, n.measured?.width, n.measured?.height);
        if (Math.abs(n.position.x - x) < 1 && Math.abs(n.position.y - y) < 1) return n;
        changed = true;
        return { ...n, position: { x, y } };
      });
      return changed ? (next as FlowGraphNode[]) : nds;
    });
  }, [nodes, setNodes]);

  // Inject callbacks into nodes. Loop frames additionally learn whether their
  // docked end port exists so they can offer the restore chip when it doesn't.
  const nodesWithCallbacks = useMemo(() => {
    if (readOnly) return nodes;
    const loopIdsWithEnd = new Set(
      nodes
        .map((n) => n.data as FlowGraphNodeData)
        .filter((d) => d.type === 'loop_end' && d.loop_ref)
        .map((d) => d.loop_ref as string),
    );
    return nodes.map((node) => {
      const data = node.data as FlowGraphNodeData;
      return {
        ...node,
        data: {
          ...data,
          // End ports have nothing to edit (auto-paired with their loop) —
          // they get only Delete, recoverable via the loop's restore chip.
          ...(data.type === 'loop_end' ? {} : { onEdit: handleNodeEdit }),
          onDuplicate: handleNodeDuplicate,
          onDelete: requestNodeDelete,
          onPortAnchorChange: handlePortAnchorChange,
          ...(data.type === 'loop' && {
            hasEnd: loopIdsWithEnd.has(node.id),
            onRestoreEnd: restoreLoopEnd,
          }),
        },
      };
    });
  }, [
    nodes,
    readOnly,
    handleNodeEdit,
    handleNodeDuplicate,
    requestNodeDelete,
    restoreLoopEnd,
    handlePortAnchorChange,
  ]);

  // Validate connections to enforce fan-in/fan-out rules:
  // - Only Fork nodes can have multiple outgoing edges from the same handle (fan-out to multiple targets)
  // - Steps can have multiple incoming edges (e.g., success AND failure from same source for "continue on error")
  // - Join nodes are designed for fan-in (multiple branches converging)
  // - Prevent duplicate edges (same source + sourceHandle + target combination)
  const validateConnection = useCallback(
    (
      connection: Edge | Connection,
    ): { valid: boolean; reason?: string; isTermination?: boolean } => {
      const source = connection.source;
      const target = connection.target;
      const sourceHandle = connection.sourceHandle;
      if (!source || !target || !sourceHandle)
        return { valid: false, reason: 'Missing source, target, or handle.' };

      const sourceNode = nodes.find((n) => n.id === source);
      const targetNode = nodes.find((n) => n.id === target);
      if (!sourceNode || !targetNode)
        return { valid: false, reason: 'Source or target node not found.' };

      // Get semantic node type from data.type (not ReactFlow's node.type which is 'forkNode', 'joinNode', etc.)
      const sourceType = (sourceNode.data as FlowGraphNodeData)?.type;
      const targetType = (targetNode.data as FlowGraphNodeData)?.type;
      const isTerminationSource = sourceHandle === 'termination';
      const targetHandle = connection.targetHandle;
      const blockingOutgoingEdge = getBlockingOutgoingEdgeForConnection(edges, {
        source,
        sourceHandle,
      });

      // Prevent duplicate edges FIRST: redrawing the exact same edge must
      // report "already exists", not trip the fan-out rule below.
      const duplicateEdge = edges.find(
        (e) => e.source === source && e.sourceHandle === sourceHandle && e.target === target,
      );
      if (duplicateEdge) {
        return {
          valid: false,
          reason: 'This exact connection already exists.',
        };
      }

      // Check fan-out: if source is NOT a fork, only one edge per sourceHandle allowed
      // (Fork can split to multiple targets from same handle).
      // Termination edges are also allowed to fan out from a Join to multiple
      // until_join monitors because they do not carry execution tokens.
      if (sourceType !== 'fork' && !isTerminationSource) {
        if (blockingOutgoingEdge) {
          return {
            valid: false,
            reason: 'Only Fork nodes can have multiple outgoing edges from the same handle.',
          };
        }
      }

      // Note: We allow multiple incoming edges to step nodes (fan-in) to support
      // "continue on error" patterns where both success and failure edges go to the same next step.
      // Join and Terminal nodes are explicitly designed for fan-in (multiple branches converging).

      // Termination edges are rendered as Join -> monitor in the UI.
      // They must start from the Join termination handle and end at the
      // until_join monitor termination target handle.
      if (isTerminationSource) {
        if (sourceType !== 'join' || targetType !== 'step' || targetHandle !== 'termination') {
          return {
            valid: false,
            reason:
              'Termination edges must start from a Join node and end on the termination handle of an Until Join monitor.',
          };
        }
      } else {
        // Non-termination edges should NOT go to 'termination' handle
        if (targetHandle === 'termination') {
          return {
            valid: false,
            reason: 'Only termination edges from Join nodes can connect to the termination handle.',
          };
        }
      }

      return { valid: true, isTermination: isTerminationSource };
    },
    [nodes, edges],
  );

  const isValidConnection = useCallback(
    (connection: Edge | Connection): boolean => validateConnection(connection).valid,
    [validateConnection],
  );

  // Handle new connections
  const onConnect: OnConnect = useCallback(
    (connection: Connection) => {
      if (!connection.source || !connection.target || !connection.sourceHandle) return;

      const result = validateConnection(connection);
      if (!result.valid) {
        toast.error('Invalid connection', { description: result.reason });
        return;
      }

      const isTerminationEdge = result.isTermination ?? false;
      const edgeType: 'execution' | 'termination' = isTerminationEdge ? 'termination' : 'execution';
      const outcome = isTerminationEdge ? 'joined' : (connection.sourceHandle as Outcome);
      const visuals = buildEdgeVisuals(edgeType, outcome);

      // No label is stored: branch and decision edges show their default
      // label (edgesWithData), exactly like edges loaded from a saved flow.

      // Client key from the API-form quadruple (termination edges are stored
      // swapped relative to their display direction), matching apiToReactFlow.
      // The duplicate guard in validateConnection makes collisions impossible.
      const apiSource = isTerminationEdge ? connection.target : connection.source;
      const apiTarget = isTerminationEdge ? connection.source : connection.target;

      const newEdge: Edge = {
        id: edgeKey({
          source: apiSource,
          source_outcome: outcome,
          target: apiTarget,
          type: edgeType,
        }),
        source: connection.source,
        target: connection.target,
        sourceHandle: connection.sourceHandle,
        targetHandle: connection.targetHandle || undefined,
        type: visuals.type,
        data: {
          source_outcome: outcome,
          type: edgeType,
        },
        animated: true,
        markerEnd: visuals.markerEnd,
        style: visuals.style,
      };

      if (isTerminationEdge) {
        toast.success('Termination edge created', {
          description: 'The Until Join monitor will stop when this Join completes.',
        });
      }

      setEdges((eds) => [...eds, newEdge as FlowGraphEdge]);
    },
    [setEdges, validateConnection],
  );

  // Add new node and center view on it
  const addNode = useCallback(
    (type: AddableNodeType, dropPosition?: { x: number; y: number }) => {
      // Get current viewport center for better placement
      const viewport = getViewport();
      let centerX = dropPosition ? dropPosition.x : -viewport.x / viewport.zoom + 400;
      let centerY = dropPosition ? dropPosition.y : -viewport.y / viewport.zoom + 300;
      // Menu-placed nodes land at a viewport-derived point that can sit right
      // on top of an existing node (e.g. a fresh flow's default terminals),
      // hiding it and stealing its clicks. Nudge diagonally until the spot
      // clears every top-level node's footprint. Drops stay where dropped.
      if (!dropPosition) {
        const FOOTPRINT_W = 340;
        const FOOTPRINT_H = 150;
        let guard = 0;
        const overlaps = () =>
          nodes.some(
            (n) =>
              !n.parentId &&
              Math.abs(n.position.x - centerX) < FOOTPRINT_W &&
              Math.abs(n.position.y - centerY) < FOOTPRINT_H,
          );
        while (overlaps() && guard < 20) {
          centerX += 60;
          centerY += 60;
          guard += 1;
        }
      }
      const existingNodeIds = nodes.map((node) => node.id);

      let newNode: FlowGraphNode;
      // Companion nodes inserted together with newNode (loop → docked end).
      let companionNodes: FlowGraphNode[] = [];
      switch (type) {
        case 'step':
          newNode = createStepNode({ x: centerX, y: centerY }, existingNodeIds);
          break;
        case 'approval':
          newNode = createApprovalNode({ x: centerX, y: centerY }, existingNodeIds);
          break;
        case 'decision':
          newNode = createDecisionNode({ x: centerX, y: centerY }, existingNodeIds);
          break;
        case 'branch':
          newNode = createBranchNode({ x: centerX, y: centerY }, existingNodeIds);
          break;
        case 'loop': {
          const pair = createLoopWithEnd({ x: centerX, y: centerY }, existingNodeIds);
          newNode = pair.loop;
          companionNodes = [pair.end];
          break;
        }
        case 'set_vars':
          newNode = createSetVarsNode({ x: centerX, y: centerY }, existingNodeIds);
          break;
        case 'pause':
          newNode = createPauseNode({ x: centerX, y: centerY }, existingNodeIds);
          break;
        case 'wait_window':
          newNode = createWaitWindowNode({ x: centerX, y: centerY }, existingNodeIds);
          break;
        case 'terminal':
          // Offsets only declutter menu-placed nodes (viewport center); an
          // explicit drop should land exactly where the user dropped it.
          newNode = createTerminalNode(
            { x: dropPosition ? centerX : centerX + 150, y: centerY },
            'success',
            existingNodeIds,
          );
          break;
        case 'fork':
          newNode = createForkNode({ x: centerX, y: centerY }, existingNodeIds);
          break;
        case 'join':
          newNode = createJoinNode(
            { x: dropPosition ? centerX : centerX + 100, y: centerY },
            'all',
            existingNodeIds,
          );
          break;
        case 'group':
          newNode = createGroupNode(
            dropPosition ? { x: centerX, y: centerY } : { x: centerX - 50, y: centerY - 50 },
          );
          break;
        case 'annotation':
          newNode = createAnnotationNode({ x: centerX, y: centerY }, existingNodeIds);
          break;
        default:
          return;
      }

      setNodes(
        (nds) =>
          [
            ...nds,
            dropPosition ? reparentToContainer(newNode, nds, dropPosition) : newNode,
            ...companionNodes,
          ] as FlowGraphNode[],
      );

      // A new step does nothing until it has a handler: open its editor, which
      // starts in the handler browser.
      if (type === 'step') {
        // A selected trigger's panel would otherwise stand in for the editor.
        setSelectedTriggerId(null);
        setSelectedEdgeId(null);
        setSelectedNodeId(newNode.id);
        setEditingNodeId(newNode.id);
      }

      // Center view on the new node after a brief delay for render — only for
      // menu-click adds. Drag-drop adds are already placed under the cursor.
      if (!dropPosition) {
        setTimeout(() => {
          setCenter(newNode.position.x + 50, newNode.position.y + 30, {
            zoom: viewport.zoom,
            duration: 300,
          });
        }, 50);
      }
    },
    [nodes, setNodes, getViewport, setCenter],
  );

  // Drag-and-drop from the Add Node menu onto the canvas.
  const onCanvasDragOver = useCallback((e: React.DragEvent) => {
    // Always allow the drop so nodes can be dropped anywhere on the canvas
    // (not just over existing nodes). onCanvasDrop guards by the payload type.
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
  }, []);

  const onCanvasDrop = useCallback(
    (e: React.DragEvent) => {
      // Suppress the browser's default drop (e.g. navigating to a dropped file)
      // for every drop on the canvas, not just our own node payloads.
      e.preventDefault();
      const type = e.dataTransfer.getData('application/x-hegemony-node');
      if (!type) return;
      const position = screenToFlowPosition({ x: e.clientX, y: e.clientY });
      addNode(type as AddableNodeType, position);
      setAddNodeMenuOpen(false);
    },
    [screenToFlowPosition, addNode],
  );

  // Make an Add-menu item draggable onto the canvas.
  const makeNodeDragStart = useCallback(
    (type: string) => (e: React.DragEvent) => {
      e.dataTransfer.setData('application/x-hegemony-node', type);
      e.dataTransfer.effectAllowed = 'copy';
    },
    [],
  );

  // Handle save - includes graph + flow-level settings
  const handleSave = useCallback(() => {
    if (!onSave) return;

    const graphDefinition = reactFlowToApi(nodes, edges, graphSettings);
    const payload: FlowSavePayload = {
      name: flowName,
      description: flowDescription,
      tags: flowTags,
      graph: graphDefinition,
      targetRoles: flowTargetRoles,
      outputs: flowOutputs,
      stepTimeoutSeconds,
      executionAffinity,
      executionWorker,
      notificationTemplates,
      runLimits,
      networkPolicy,
    };
    // Fire-and-forget by contract (nothing here keys off it), so absorb the
    // rejection onSave now propagates; the page reports it in its banner.
    void Promise.resolve(onSave(payload)).catch(() => {});
  }, [
    nodes,
    edges,
    onSave,
    flowName,
    flowDescription,
    flowTags,
    flowTargetRoles,
    flowOutputs,
    stepTimeoutSeconds,
    executionAffinity,
    executionWorker,
    notificationTemplates,
    runLimits,
    networkPolicy,
    graphSettings,
  ]);

  // Build current payload helper for versioning toolbar
  const buildPayload = useCallback((): FlowSavePayload => {
    const graphDefinition = reactFlowToApi(nodes, edges, graphSettings);
    return {
      name: flowName,
      description: flowDescription,
      tags: flowTags,
      graph: graphDefinition,
      targetRoles: flowTargetRoles,
      outputs: flowOutputs,
      stepTimeoutSeconds,
      executionAffinity,
      executionWorker,
      notificationTemplates,
      runLimits,
      networkPolicy,
    };
  }, [
    nodes,
    edges,
    flowName,
    flowDescription,
    flowTags,
    flowTargetRoles,
    flowOutputs,
    stepTimeoutSeconds,
    executionAffinity,
    executionWorker,
    notificationTemplates,
    runLimits,
    networkPolicy,
    graphSettings,
  ]);

  // In-memory flow definition for VariablePicker; lets the picker resolve step
  // outputs against the unsaved graph instead of the DB copy.
  const editingDefinitionOverride = useMemo(
    () => ({
      graph: reactFlowToApi(nodes, edges, graphSettings) as unknown as Record<string, unknown>,
    }),
    [nodes, edges, graphSettings],
  );

  // Versioning toolbar handlers

  // Mark what was just sent as saved — unless a resync moved the baseline
  // meanwhile. The page reloads the flow after a save, and the server's copy
  // can differ from what was sent (it fills in node defaults such as
  // `config: {}` and reorders keys). The resync effect has then already made
  // that copy the saved baseline, and it is what the canvas now shows;
  // overwriting it with the sent hash would leave the editor dirty right
  // after a successful save, so Save Draft needed a second click.
  const markSentStateSaved = useCallback((sentHash: string, resyncCountBefore: number) => {
    if (resyncCountRef.current === resyncCountBefore) {
      setLastSavedHash(sentHash);
    }
  }, []);

  const handleVersioningSaveDraft = useCallback(
    async (overrides?: Partial<FlowSavePayload>) => {
      if (!onSaveDraft) return;
      // Overrides carry values the caller set in this same tick (the header's
      // name field), which the buildPayload closure cannot see yet.
      const payload = { ...buildPayload(), ...overrides };
      const resyncCountBefore = resyncCountRef.current;
      await onSaveDraft(payload);
      markSentStateSaved(currentStateHash, resyncCountBefore);
    },
    [onSaveDraft, buildPayload, currentStateHash, markSentStateSaved],
  );

  const handleVersioningCommit = useCallback(
    async (message: string) => {
      if (!onCommit) return;
      const payload = buildPayload();
      const resyncCountBefore = resyncCountRef.current;
      await onCommit(payload, message);
      markSentStateSaved(currentStateHash, resyncCountBefore);
    },
    [onCommit, buildPayload, currentStateHash, markSentStateSaved],
  );

  const handleVersioningRevert = useCallback(async () => {
    if (!onRevertDraft) return;
    await onRevertDraft();
  }, [onRevertDraft]);

  const handleVersioningRestore = useCallback(
    async (version: number) => {
      if (!onRestoreVersion) return;
      await onRestoreVersion(version);
    },
    [onRestoreVersion],
  );

  const handleVersioningLoadVersions = useCallback(async () => {
    if (!onLoadVersions) return [];
    return onLoadVersions();
  }, [onLoadVersions]);

  useEffect(() => {
    if (!onVersioningStateChange) return;

    if (readOnly || !onSaveDraft) {
      onVersioningStateChange(null);
      return;
    }

    onVersioningStateChange({
      hasUnsavedChanges,
      hasDraftChanges,
      saveDraft: handleVersioningSaveDraft,
      commit: handleVersioningCommit,
      revertDraft: handleVersioningRevert,
      restoreVersion: handleVersioningRestore,
      loadVersions: handleVersioningLoadVersions,
      compareVersions: onCompareVersions,
      runVersion: onRunVersion,
      loadVersionDefinition: onLoadVersionDefinition,
    });

    return () => onVersioningStateChange(null);
  }, [
    handleVersioningCommit,
    handleVersioningLoadVersions,
    handleVersioningRestore,
    handleVersioningRevert,
    handleVersioningSaveDraft,
    hasDraftChanges,
    hasUnsavedChanges,
    onCompareVersions,
    onLoadVersionDefinition,
    onRunVersion,
    onSaveDraft,
    onVersioningStateChange,
    readOnly,
  ]);

  // Node selection. Projected trigger nodes route to the trigger panel and
  // never become the editor's selected node — the keyboard-delete path keys
  // off selectedNodeId, and trigger nodes must stay out of its reach.
  const onNodeClick = useCallback((_event: React.MouseEvent, node: Node) => {
    if (isProjectedTriggerId(node.id)) {
      setSelectedTriggerId(node.id);
      setSelectedNodeId(null);
      setSelectedEdgeId(null);
      setEditingNodeId(null);
      return;
    }
    setSelectedTriggerId(null);
    setSelectedNodeId(node.id);
    setSelectedEdgeId(null);
  }, []);

  // Double-click node to open editor
  const onNodeDoubleClick = useCallback(
    (_event: React.MouseEvent, node: Node) => {
      if (readOnly) return;
      // Trigger nodes open their own panel from single click.
      if (isProjectedTriggerId(node.id)) return;
      // End ports have no editor panel (auto-paired with their loop).
      if ((node.data as FlowGraphNodeData | undefined)?.type === 'loop_end') return;
      setEditingNodeId(node.id);
    },
    [readOnly],
  );

  // Edge selection
  const onEdgeClick = useCallback((_event: React.MouseEvent, edge: Edge) => {
    setSelectedEdgeId(edge.id);
    setSelectedNodeId(null);
    setSelectedTriggerId(null);
  }, []);

  // Click on canvas background - close editor panel and clear selection
  const onPaneClick = useCallback(() => {
    setSelectedNodeId(null);
    setSelectedEdgeId(null);
    setEditingNodeId(null); // Close editor panel
    setSelectedTriggerId(null);
  }, []);

  // Waypoints follow nodes that move together (a group or loop with its
  // contents, or a multi-node selection): snapshot at drag start, then shift
  // the routes of edges whose both ends moved by the same amount.
  const waypointDragRef = useRef<WaypointDragSnapshot | null>(null);

  const applyDragToWaypoints = useCallback(
    (dragged: FlowGraphNode[]) => {
      const snapshot = waypointDragRef.current;
      if (!snapshot || snapshot.edges.size === 0) return;
      const next = waypointsAfterDrag(snapshot, absoluteDragDeltas(snapshot, dragged));
      setEdges((eds) => {
        let changed = false;
        const updated = eds.map((e) => {
          const waypoints = next.get(e.id);
          if (!waypoints || sameWaypoints(waypoints, e.data?.waypoints)) return e;
          changed = true;
          return { ...e, data: { ...e.data, waypoints } } as FlowGraphEdge;
        });
        return changed ? updated : eds;
      });
    },
    [setEdges],
  );

  const onNodeDragStart = useCallback(
    (_event: React.MouseEvent, _node: FlowGraphNode, dragged: FlowGraphNode[]) => {
      waypointDragRef.current = createWaypointDragSnapshot(nodes, edges, dragged);
    },
    [nodes, edges],
  );

  const onNodeDrag = useCallback(
    (_event: React.MouseEvent, _node: FlowGraphNode, dragged: FlowGraphNode[]) => {
      applyDragToWaypoints(dragged);
    },
    [applyDragToWaypoints],
  );

  // Handle node drag stop - check if dropped into a container (group or loop)
  const onNodeDragStop = useCallback(
    (_event: React.MouseEvent, draggedNode: FlowGraphNode, dragged: FlowGraphNode[]) => {
      if (readOnly) return;

      // Settle waypoints on the final positions, before any re-parenting below
      // rewrites positions (it keeps the absolute position, so no delta).
      applyDragToWaypoints(dragged);
      waypointDragRef.current = null;

      setNodes((nds) => {
        const reparented = reparentToContainer(draggedNode, nds);
        if (reparented === draggedNode) return nds;
        return nds.map((n) =>
          n.id === draggedNode.id
            ? {
                ...n,
                parentId: reparented.parentId,
                position: reparented.position,
                extent: undefined,
              }
            : n,
        );
      });
    },
    [readOnly, setNodes, applyDragToWaypoints],
  );

  // Branch/decision names that decide default edge labels. Keyed by a string
  // of just those names, so dragging nodes does not rebuild every edge.
  const labelSourcesKey = useMemo(
    () =>
      JSON.stringify(
        nodes.flatMap((n) => {
          const d = n.data as FlowGraphNodeData | undefined;
          if (d?.type === 'branch') return [[n.id, d.type, d.cases ?? []]];
          if (d?.type === 'decision') return [[n.id, d.type, d.options ?? []]];
          return [];
        }),
      ),
    [nodes],
  );
  const labelSources = useMemo(() => {
    const entries = JSON.parse(labelSourcesKey) as Array<
      [string, string, Array<{ id: string; label: string }>]
    >;
    return new Map<string, LabelSource>(
      entries.map(([id, type, named]) => [id, { type, cases: named, options: named }]),
    );
  }, [labelSourcesKey]);

  // Enrich edges with selection state and callbacks via data prop
  // This avoids recreating edge components when selection/callbacks change
  const edgesWithData = useMemo(
    () =>
      edges.map((edge) => {
        return {
          ...edge,
          data: {
            ...edge.data,
            // Worked out from the live node, so a renamed case shows at once
            default_label:
              edge.data?.type === 'termination'
                ? undefined
                : defaultEdgeLabel(
                    labelSources.get(edge.source),
                    edge.data?.source_outcome ?? edge.sourceHandle,
                  ),
            selectedEdgeId,
            onSelect: (edgeId: string) => {
              setSelectedNodeId(null);
              setSelectedEdgeId(edgeId);
              setSelectedTriggerId(null);
            },
            onDelete: handleEdgeDelete,
            onWaypointsChange: handleEdgeWaypointsChange,
            onLabelChange: handleEdgeLabelChange,
            readOnly,
          },
        };
      }) as FlowGraphEdge[],
    [
      edges,
      labelSources,
      selectedEdgeId,
      handleEdgeDelete,
      handleEdgeWaypointsChange,
      handleEdgeLabelChange,
      readOnly,
    ],
  );

  // ── Projected trigger overlay ─────────────────────────────────────────
  // Live schedules/webhooks for this flow, rendered as render-time-only nodes
  // attached to the start node. Appended downstream of nodesWithCallbacks /
  // edgesWithData so they can never enter React Flow state, save payloads,
  // dirty hashes, or validation.
  const { schedules, webhooks } = useFlowTriggers(flowId, showTriggers);

  // Value-memoized on primitives: `nodes` gets new array/object identities on
  // every change, and an unstable startNodeInfo would rebuild the projection
  // (fresh node objects) each render.
  const startNode = nodes.find((n) => (n.data as FlowGraphNodeData).type === 'start');
  const startNodeId = startNode?.id ?? null;
  const startNodeX = startNode?.position.x ?? 0;
  const startNodeY = startNode?.position.y ?? 0;
  const startNodeInfo = useMemo(
    () => (startNodeId ? { id: startNodeId, position: { x: startNodeX, y: startNodeY } } : null),
    [startNodeId, startNodeX, startNodeY],
  );

  // The editor and flow detail render "the flow now": triggers that apply to
  // the current committed version (unpinned ones follow it). Triggers pinned
  // to other versions are hidden here and surface on that version's preview.
  const committedVersion = versioningInfo?.committedVersion ?? null;

  // Parent flows whose flow.run step starts this one. The flow list already
  // carries every flow's definition, so the reverse lookup is a scan of data
  // the app has cached rather than a request of its own.
  const { data: allFlows } = useFlows();
  const flowCallers = useMemo(
    () => (showTriggers ? findFlowCallers(allFlows ?? [], flowId, flowName) : []),
    [showTriggers, allFlows, flowId, flowName],
  );

  // Read off the flow list the callers lookup already needs, rather than
  // fetching the flow again: the switch is live state, not part of the
  // definition, so it must not travel through the editor's initial* props or
  // the save payload. True until the list arrives, which is what an unsaved
  // flow is anyway.
  const manualRunsEnabled = useMemo(
    () => allFlows?.find((candidate) => candidate.id === flowId)?.manual_runs_enabled ?? true,
    [allFlows, flowId],
  );

  const triggerProjection = useMemo(() => {
    if (!showTriggers || !startNodeInfo) return EMPTY_TRIGGER_PROJECTION;
    return buildTriggerProjection({
      flowId,
      schedules,
      webhooks,
      committedVersion,
      viewVersion: committedVersion,
      callers: flowCallers,
      manualRunsEnabled,
      startPosition: startNodeInfo.position,
      startNodeId: startNodeInfo.id,
      selectedTriggerId,
    });
  }, [
    showTriggers,
    startNodeInfo,
    flowId,
    schedules,
    webhooks,
    committedVersion,
    flowCallers,
    manualRunsEnabled,
    selectedTriggerId,
  ]);

  // Counted off the projection rather than re-filtered here: it already decided
  // which schedules, webhooks and callers apply to this version. The rule for
  // what "could start this flow" means lives with the entry semantics, in
  // projection.ts - a paused schedule is projected but starts nothing.
  const otherTriggerCount = useMemo(
    () => countEffectiveTriggers(triggerProjection.nodes),
    [triggerProjection.nodes],
  );

  // Clear a trigger selection whose node left the projection (entity deleted
  // elsewhere, overlay toggled off, flow switched).
  useEffect(() => {
    if (!selectedTriggerId) return;
    if (!triggerProjection.nodes.some((node) => node.id === selectedTriggerId)) {
      setSelectedTriggerId(null);
    }
  }, [selectedTriggerId, triggerProjection]);

  const selectedTriggerData = useMemo(() => {
    if (!selectedTriggerId) return null;
    const node = triggerProjection.nodes.find((n) => n.id === selectedTriggerId);
    return node ? (node.data as TriggerNodeData) : null;
  }, [selectedTriggerId, triggerProjection]);

  // Rendering-only ordering and layers preserve stored coordinates and hashes.
  const { nodes: displayNodes, edges: displayEdges } = useMemo(
    () =>
      layerFlowGraph(
        [...nodesWithCallbacks, ...(triggerProjection.nodes as unknown as FlowGraphNode[])],
        [...edgesWithData, ...(triggerProjection.edges as unknown as FlowGraphEdge[])],
      ),
    [nodesWithCallbacks, edgesWithData, triggerProjection.nodes, triggerProjection.edges],
  );

  return (
    <div className="w-full h-full flex" style={{ minHeight: '500px' }} ref={containerRef}>
      <div
        className="flex-1 relative"
        style={{ visibility: graphReady ? 'visible' : 'hidden' }}
        onDrop={readOnly ? undefined : onCanvasDrop}
        onDragOver={readOnly ? undefined : onCanvasDragOver}
      >
        <ReactFlow
          zIndexMode="manual"
          nodes={displayNodes}
          edges={displayEdges}
          onNodesChange={onNodesChange}
          onEdgesChange={readOnly ? undefined : onEdgesChange}
          onConnect={readOnly ? undefined : onConnect}
          isValidConnection={readOnly ? undefined : isValidConnection}
          onNodeClick={onNodeClick}
          onNodeDoubleClick={onNodeDoubleClick}
          onEdgeClick={onEdgeClick}
          onPaneClick={onPaneClick}
          onNodeDragStart={readOnly ? undefined : onNodeDragStart}
          onNodeDrag={readOnly ? undefined : onNodeDrag}
          onNodeDragStop={readOnly ? undefined : onNodeDragStop}
          nodeTypes={nodeTypes}
          edgeTypes={edgeTypes}
          fitView
          fitViewOptions={FIT_VIEW_OPTIONS}
          minZoom={FLOW_MIN_ZOOM}
          nodesDraggable={!readOnly}
          nodesConnectable={!readOnly}
          elementsSelectable={true}
          snapToGrid
          snapGrid={[GRID_SIZE, GRID_SIZE]}
          proOptions={{ hideAttribution: true }}
        >
          <Background id="flow-graph-bg" variant={BackgroundVariant.Dots} gap={20} size={1} />
          {readOnly ? (
            <Controls showInteractive={false} position="top-left" />
          ) : (
            <Controls showFitView={false} showInteractive={false} />
          )}

          {/* Toolbar Panel */}
          {!readOnly && (
            <Panel
              position="top-left"
              className="flex gap-2 p-2 bg-background border rounded-lg shadow-sm"
            >
              <Popover open={addNodeMenuOpen} onOpenChange={setAddNodeMenuOpen}>
                <PopoverTrigger asChild>
                  <Button type="button" variant="outline" size="sm">
                    <Plus className="w-4 h-4 mr-1" />
                    Add Node
                  </Button>
                </PopoverTrigger>
                <PopoverContent align="start" className="w-48 p-1.5">
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('step')}
                    onClick={() => {
                      addNode('step');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <Cog className="w-4 h-4 mr-2 text-primary" />
                    Step
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('approval')}
                    onClick={() => {
                      addNode('approval');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <UserCheck className="w-4 h-4 mr-2 text-warning" />
                    Approval
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('decision')}
                    onClick={() => {
                      addNode('decision');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <Signpost className="w-4 h-4 mr-2 text-info" />
                    Decision
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('pause')}
                    onClick={() => {
                      addNode('pause');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <PauseCircle className="w-4 h-4 mr-2 text-info" />
                    Pause
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('wait_window')}
                    onClick={() => {
                      addNode('wait_window');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <CalendarClock className="w-4 h-4 mr-2 text-info" />
                    Wait for window
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('terminal')}
                    onClick={() => {
                      addNode('terminal');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <Target className="w-4 h-4 mr-2 text-success" />
                    Terminal
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('branch')}
                    onClick={() => {
                      addNode('branch');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <Split className="w-4 h-4 mr-2 text-warning" />
                    Branch
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('loop')}
                    onClick={() => {
                      addNode('loop');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <Repeat className="w-4 h-4 mr-2 text-info" />
                    Loop
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('set_vars')}
                    onClick={() => {
                      addNode('set_vars');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <Variable className="w-4 h-4 mr-2 text-success" />
                    Set Variables
                  </button>
                  <div className="my-1 border-t" />
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('fork')}
                    onClick={() => {
                      addNode('fork');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <GitBranch className="w-4 h-4 mr-2 text-info" />
                    Fork
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('join')}
                    onClick={() => {
                      addNode('join');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <GitMerge className="w-4 h-4 mr-2 text-primary" />
                    Join
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('group')}
                    onClick={() => {
                      addNode('group');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <Layers className="w-4 h-4 mr-2 text-muted-foreground" />
                    Group
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    draggable
                    onDragStart={makeNodeDragStart('annotation')}
                    onClick={() => {
                      addNode('annotation');
                      setAddNodeMenuOpen(false);
                    }}
                    className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                  >
                    <StickyNote className="w-4 h-4 mr-2 text-muted-foreground" />
                    Note
                  </button>
                </PopoverContent>
              </Popover>

              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => fitView({ ...FIT_VIEW_OPTIONS, duration: 300 })}
              >
                <Maximize className="w-4 h-4 mr-1" />
                Fit View
              </Button>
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
              {showMultiSelectPanel && (
                <MultiSelectPanel
                  count={selectedNodes.length}
                  onClone={handleSelectionClone}
                  onDelete={handleSelectionDelete}
                  sharedTags={sharedTags}
                  partialTags={partialTags}
                  taggableCount={taggableNodes.length}
                  reservedTags={reservedTags}
                  onTagsChange={handleSharedTagsChange}
                />
              )}
            </Panel>
          )}

          {/* Trigger overlay toggle for read-only views (editor toolbar is hidden) */}
          {readOnly && (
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

          {/* Fallback Save Button (legacy mode without versioning) */}
          {!readOnly && onSave && !onSaveDraft && (
            <Panel position="top-right" className="p-2">
              <Button type="button" onClick={handleSave}>
                Save
              </Button>
            </Panel>
          )}
        </ReactFlow>
      </div>

      {/* Trigger Panel — identical in both modes (triggers are standalone
          entities; everything inside is capability-gated calls + links) */}
      {selectedTriggerId && selectedTriggerData && (
        <TriggerPanel
          selection={
            parseTriggerId(selectedTriggerId) ?? {
              kind: selectedTriggerData.kind,
            }
          }
          trigger={selectedTriggerData}
          overflow={selectedTriggerData.overflow}
          flowId={flowId}
          committedVersion={committedVersion}
          hiddenPinnedCount={triggerProjection.hiddenPinnedCount}
          manualRunsEnabled={manualRunsEnabled}
          canEditManualRuns
          otherTriggerCount={otherTriggerCount}
          schedules={schedules}
          webhooks={webhooks}
          flows={allFlows}
          onClose={() => setSelectedTriggerId(null)}
        />
      )}

      {/* Node Editor Panel */}
      {!readOnly && !selectedTriggerId && editingNodeId && editingNodeData && (
        <NodeEditorPanel
          nodeId={editingNodeId}
          nodeData={editingNodeData}
          allNodes={allNodesSummary}
          flowId={flowId}
          flowExecutionAffinity={executionAffinity}
          flowStepTimeoutSeconds={stepTimeoutSeconds}
          flowTargetRoles={flowTargetRoles}
          definitionOverride={editingDefinitionOverride}
          savedNodeData={savedNodeDataById.get(renamedSinceSave[editingNodeId] ?? editingNodeId)}
          onUpdate={handleNodeUpdate}
          onRenameNode={handleNodeRename}
          onClose={handleCloseEditor}
          onDelete={requestNodeDelete}
        />
      )}

      {/* The same panel, read-only: one component, so a view-only flow never
        shows less than the editor does. */}
      {readOnly && !selectedTriggerId && selectedNodeId && selectedNodeData && (
        <NodeEditorPanel
          readOnly
          nodeId={selectedNodeId}
          nodeData={selectedNodeData}
          allNodes={allNodesSummary}
          flowId={flowId}
          flowExecutionAffinity={executionAffinity}
          flowStepTimeoutSeconds={stepTimeoutSeconds}
          flowTargetRoles={flowTargetRoles}
          definitionOverride={editingDefinitionOverride}
          onClose={() => setSelectedNodeId(null)}
        />
      )}

      {/* Delete Confirmation Dialog */}
      <ConfirmDialog
        open={deleteConfirm.open}
        onOpenChange={(open) => setDeleteConfirm((prev) => ({ ...prev, open }))}
        title={
          deleteConfirm.nodeIds.length > 1
            ? `Delete ${deleteConfirm.nodeIds.length} nodes`
            : 'Delete Node'
        }
        description={
          deleteConfirm.nodeIds.length > 1
            ? deleteConfirm.connectionCount > 0
              ? `Are you sure you want to delete these ${deleteConfirm.nodeIds.length} nodes and their ${deleteConfirm.connectionCount} connection(s)? This action cannot be undone.`
              : `Are you sure you want to delete these ${deleteConfirm.nodeIds.length} nodes? This action cannot be undone.`
            : deleteConfirm.connectionCount > 0
              ? `Are you sure you want to delete "${deleteConfirm.nodeName}" and its ${deleteConfirm.connectionCount} connection(s)? This action cannot be undone.`
              : `Are you sure you want to delete "${deleteConfirm.nodeName}"? This action cannot be undone.`
        }
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={() => executeNodesDelete(deleteConfirm.nodeIds)}
      />
    </div>
  );
}

// Wrapper component that provides ReactFlowProvider
export function FlowGraphEditor(props: FlowGraphEditorProps) {
  const editorPaneRef = useRef<HTMLElement | null>(null);
  usePrefetchHandlerTypeCatalog();
  return (
    <ReactFlowProvider>
      <EditorPaneContext.Provider value={editorPaneRef}>
        <FlowGraphEditorInner {...props} />
      </EditorPaneContext.Provider>
    </ReactFlowProvider>
  );
}

// Custom deletable edge component with larger hit area
// Reads selection state and callbacks from edge.data to avoid closure-based remounts
function DeletableEdge({
  id,
  source,
  target,
  sourceHandleId,
  targetHandleId,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  style,
  markerEnd,
  data,
  label,
  interactionWidth = 20,
}: EdgeProps & { interactionWidth?: number }) {
  const { screenToFlowPosition } = useReactFlow();
  const [editingLabel, setEditingLabel] = useState(false);
  const edgeData = data as
    | {
        selectedEdgeId?: string | null;
        onSelect?: (id: string) => void;
        onDelete?: (id: string) => void;
        onWaypointsChange?: (id: string, waypoints: EdgeWaypoint[] | undefined) => void;
        onLabelChange?: (
          id: string,
          change: {
            label?: string | undefined;
            label_offset?: EdgeWaypoint | undefined;
          },
        ) => void;
        waypoints?: EdgeWaypoint[];
        label_offset?: EdgeWaypoint;
        default_label?: string;
        readOnly?: boolean;
      }
    | undefined;
  const onLabelChange = edgeData?.onLabelChange;
  const storedLabel = typeof label === 'string' ? label : undefined;
  const defaultLabel = edgeData?.default_label;
  const labelText = shownEdgeLabel(storedLabel, defaultLabel) || undefined;
  const labelOffset = edgeData?.label_offset;
  const isSelected = id === edgeData?.selectedEdgeId;
  const onSelect = edgeData?.onSelect;
  const onDelete = edgeData?.onDelete;
  const onWaypointsChange = edgeData?.onWaypointsChange;
  const waypoints = edgeData?.waypoints ?? [];
  const readOnly = edgeData?.readOnly ?? false;
  const canEditRoute = isSelected && !readOnly && !!onWaypointsChange;

  const { edgePath, labelX, labelY, sourceEnd, targetEnd } = useEdgeRoute({
    source,
    target,
    sourceHandleId,
    targetHandleId,
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
    waypoints,
  });

  // Live drag state. Waypoints are kept in the ref during a gesture because
  // pointermove can outpace React re-renders — the prop may lag one frame.
  const dragRef = useRef<{
    pointerId: number;
    mode: 'create' | 'move';
    index: number;
    started: boolean;
    startClientX: number;
    startClientY: number;
    points: EdgeWaypoint[];
  } | null>(null);

  const handleSelect = useCallback(
    (event: React.MouseEvent<SVGPathElement>) => {
      event.stopPropagation();
      onSelect?.(id);
    },
    [id, onSelect],
  );

  const snapPoint = (clientX: number, clientY: number): EdgeWaypoint => {
    const p = screenToFlowPosition({ x: clientX, y: clientY });
    return { x: snapToGridValue(p.x), y: snapToGridValue(p.y) };
  };

  // Drag on the edge body creates a waypoint at the grabbed segment.
  const handlePathPointerDown = (e: React.PointerEvent<SVGPathElement>) => {
    if (!canEditRoute || e.button !== 0 || waypoints.length >= MAX_WAYPOINTS) return;
    e.stopPropagation();
    const p = screenToFlowPosition({ x: e.clientX, y: e.clientY });
    const polyline: Pt[] = [
      [sourceEnd.x, sourceEnd.y],
      ...waypoints.map((w): Pt => [w.x, w.y]),
      [targetEnd.x, targetEnd.y],
    ];
    dragRef.current = {
      pointerId: e.pointerId,
      mode: 'create',
      index: findNearestSegmentIndex(polyline, [p.x, p.y]),
      started: false,
      startClientX: e.clientX,
      startClientY: e.clientY,
      points: waypoints,
    };
    e.currentTarget.setPointerCapture(e.pointerId);
  };

  const handleWaypointPointerDown =
    (index: number) => (e: React.PointerEvent<SVGCircleElement>) => {
      if (readOnly || !onWaypointsChange || e.button !== 0) return;
      e.stopPropagation();
      dragRef.current = {
        pointerId: e.pointerId,
        mode: 'move',
        index,
        started: true,
        startClientX: e.clientX,
        startClientY: e.clientY,
        points: waypoints,
      };
      e.currentTarget.setPointerCapture(e.pointerId);
    };

  const handlePointerMove = (e: React.PointerEvent<SVGElement>) => {
    const drag = dragRef.current;
    if (!drag || e.pointerId !== drag.pointerId || !onWaypointsChange) return;
    // A drag exists only while the primary button is held. If it isn't (the
    // pointerup landed elsewhere, capture was lost, etc.), the gesture is
    // over — clear it so a stale drag can never follow a hovering mouse.
    if (e.buttons === 0) {
      dragRef.current = null;
      return;
    }
    if (!drag.started) {
      // 4px screen-space threshold: a plain click only selects, never routes.
      const dx = e.clientX - drag.startClientX;
      const dy = e.clientY - drag.startClientY;
      if (dx * dx + dy * dy < 16) return;
      drag.started = true;
      drag.points = [...drag.points];
      drag.points.splice(drag.index, 0, snapPoint(e.clientX, e.clientY));
      onWaypointsChange(id, drag.points);
      return;
    }
    const snapped = snapPoint(e.clientX, e.clientY);
    const current = drag.points[drag.index];
    if (current && current.x === snapped.x && current.y === snapped.y) return;
    drag.points = drag.points.map((w, i) => (i === drag.index ? snapped : w));
    onWaypointsChange(id, drag.points);
  };

  const handlePointerEnd = (e: React.PointerEvent<SVGElement>) => {
    const drag = dragRef.current;
    if (!drag || e.pointerId !== drag.pointerId) return;
    dragRef.current = null;
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
  };

  const handleWaypointDoubleClick = (index: number) => (e: React.MouseEvent<SVGCircleElement>) => {
    if (readOnly || !onWaypointsChange) return;
    e.stopPropagation();
    onWaypointsChange(
      id,
      waypoints.filter((_, i) => i !== index),
    );
  };

  return (
    <>
      {/* Invisible wider path for easier clicking - uses interactionWidth */}
      <path
        d={edgePath}
        fill="none"
        stroke="transparent"
        strokeWidth={interactionWidth}
        className="react-flow__edge-interaction"
        style={canEditRoute ? { cursor: 'crosshair' } : undefined}
        onClick={handleSelect}
        onPointerDown={handlePathPointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerEnd}
        onPointerCancel={handlePointerEnd}
        onLostPointerCapture={handlePointerEnd}
      />
      {/* Visible path with selection highlight. Paints above the interaction
          path, so it carries the same routing handlers for grabs that land
          exactly on the line. */}
      <path
        id={id}
        data-testid={`${id}-edge-path`}
        style={{
          ...style,
          strokeWidth: isSelected ? 3 : (style?.strokeWidth ?? 2),
          ...(canEditRoute && { cursor: 'crosshair' }),
        }}
        className="react-flow__edge-path"
        d={edgePath}
        markerEnd={markerEnd}
        onClick={handleSelect}
        onPointerDown={handlePathPointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerEnd}
        onPointerCancel={handlePointerEnd}
        onLostPointerCapture={handlePointerEnd}
      />
      {/* Waypoint handles: drag to move, double-click to remove.
          Keyed by index ONLY: a coordinate-based key would remount the hit
          circle on every drag update, destroying its pointer capture and
          leaving the drag orphaned (waypoint glued to a hovering mouse). */}
      {canEditRoute &&
        waypoints.map((w, i) => (
          <g key={i}>
            <circle
              cx={w.x}
              cy={w.y}
              r={4.5}
              className="stroke-primary fill-background"
              strokeWidth={2}
              data-testid={`${id}-waypoint-${i}`}
              pointerEvents="none"
            />
            <circle
              cx={w.x}
              cy={w.y}
              r={10}
              fill="transparent"
              style={{ cursor: 'grab', pointerEvents: 'all' }}
              onPointerDown={handleWaypointPointerDown(i)}
              onPointerMove={handlePointerMove}
              onPointerUp={handlePointerEnd}
              onPointerCancel={handlePointerEnd}
              onLostPointerCapture={handlePointerEnd}
              onDoubleClick={handleWaypointDoubleClick(i)}
            >
              <title>Drag to move, double-click to remove</title>
            </circle>
          </g>
        ))}
      <EdgeLabelRenderer>
        <EdgeLabel
          edgeId={id}
          text={labelText}
          fallback={defaultLabel}
          x={labelX}
          y={labelY}
          offset={labelOffset}
          zIndex={style?.zIndex}
          selected={isSelected}
          editing={editingLabel && !readOnly}
          onEditingChange={setEditingLabel}
          onSelect={() => onSelect?.(id)}
          onTextChange={
            !readOnly && onLabelChange
              ? (text) =>
                  onLabelChange(
                    id,
                    // Nothing left to show: forget where the label was placed.
                    shownEdgeLabel(text, defaultLabel)
                      ? { label: text }
                      : { label: text, label_offset: undefined },
                  )
              : undefined
          }
          onOffsetChange={
            !readOnly && onLabelChange
              ? (offset) => onLabelChange(id, { label_offset: offset })
              : undefined
          }
          toolbar={
            isSelected && !readOnly && onDelete && !editingLabel ? (
              <>
                {onLabelChange && (
                  <button
                    type="button"
                    data-testid={`${id}-edge-edit-label`}
                    onClick={(e) => {
                      e.stopPropagation();
                      setEditingLabel(true);
                    }}
                    className="p-1.5 bg-secondary text-secondary-foreground rounded-full hover:bg-secondary/80 shadow-md transition-colors"
                    title={labelText ? 'Edit label' : 'Add label'}
                  >
                    {labelText ? <Pencil className="w-3 h-3" /> : <Type className="w-3 h-3" />}
                  </button>
                )}
                {labelOffset && onLabelChange && (
                  <button
                    type="button"
                    data-testid={`${id}-edge-reset-label`}
                    onClick={(e) => {
                      e.stopPropagation();
                      onLabelChange(id, { label_offset: undefined });
                    }}
                    className="p-1.5 bg-secondary text-secondary-foreground rounded-full hover:bg-secondary/80 shadow-md transition-colors"
                    title="Move label back to the middle of the edge"
                  >
                    <Target className="w-3 h-3" />
                  </button>
                )}
                {waypoints.length > 0 && onWaypointsChange && (
                  <button
                    type="button"
                    data-testid={`${id}-edge-reset-route`}
                    onClick={(e) => {
                      e.stopPropagation();
                      onWaypointsChange(id, undefined);
                    }}
                    className="p-1.5 bg-secondary text-secondary-foreground rounded-full hover:bg-secondary/80 shadow-md transition-colors"
                    title="Reset to automatic routing"
                  >
                    <RouteOff className="w-3 h-3" />
                  </button>
                )}
                <button
                  type="button"
                  data-testid={`${id}-edge-delete`}
                  onClick={(e) => {
                    e.stopPropagation();
                    onDelete(id);
                  }}
                  className="p-1.5 bg-destructive text-destructive-foreground rounded-full hover:bg-destructive/90 shadow-md transition-colors"
                  title="Delete edge"
                >
                  <Trash2 className="w-3 h-3" />
                </button>
              </>
            ) : undefined
          }
        />
      </EdgeLabelRenderer>
    </>
  );
}
