// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Mapping functions between API format and React Flow format
 */
import { MarkerType, type Edge, type Node } from '@xyflow/react';
import type {
  AnnotationNodeData,
  FlowAnnotation,
  FlowAnnotationColor,
  FlowGraphDefinition,
  FlowGraphSettings,
  FlowGraphNode,
  FlowGraphEdge,
  FlowGraphNodeData,
  FlowGraphEdgeData,
  FlowGraphNodeType,
  Outcome,
  JoinMode,
  BranchNodeData,
  DecisionNodeData,
  LoopNodeData,
  LoopEndNodeData,
  SetVarsNodeData,
} from './types';
import { edgeKey, getOutcomeColor, TERMINATION_STROKE } from './types';
import { defaultEdgeLabel } from './edgeLabels';
import { nodeTags } from '@/lib/stepTags';
import { createAutoNodeIdForType, createAutoStepNodeId, makeUniqueNodeId } from './nodeIds';

export { edgeKey };

export const START_NODE_ID = 'start_1';
export const TERMINAL_SUCCESS_ID = 'terminal_success';
export const TERMINAL_FAILURE_ID = 'terminal_failure';

/** Default loop-frame size, shared by apiToReactFlow and the loop factories. */
export const LOOP_DEFAULT_WIDTH = 380;
export const LOOP_DEFAULT_HEIGHT = 240;
/** Default rendered size of the end-port pill (used until it is measured). */
const LOOP_END_DEFAULT_SIZE = { width: 80, height: 26 };

/**
 * Docked position of a loop's end port: inner bottom-right of the frame,
 * never above the 40px header strip. Single source of truth for the create
 * path, restoreLoopEnd, and the editor's re-dock effect — three hand-derived
 * formulas previously drifted and made restored ports visibly jump.
 */
export function loopEndDockPosition(
  frameWidth: number,
  frameHeight: number,
  endWidth: number = LOOP_END_DEFAULT_SIZE.width,
  endHeight: number = LOOP_END_DEFAULT_SIZE.height,
): { x: number; y: number } {
  return {
    x: Math.max(8, frameWidth - endWidth - 8),
    y: Math.max(48, frameHeight - endHeight - 8),
  };
}

/**
 * Build visual properties (marker, style, React Flow type) for an edge.
 * Centralizes the termination-vs-execution styling that was previously
 * duplicated in apiToReactFlow() and onConnect().
 */
export function buildEdgeVisuals(
  edgeType: 'execution' | 'termination',
  outcome: string,
): {
  type: string | undefined;
  markerEnd: { type: MarkerType; width: number; height: number; color: string };
  style: { stroke: string; strokeDasharray?: string };
} {
  const isTermination = edgeType === 'termination';
  const strokeColor = isTermination ? TERMINATION_STROKE : getOutcomeColor(outcome);
  return {
    type: isTermination ? 'termination' : undefined,
    markerEnd: {
      type: MarkerType.ArrowClosed,
      width: 20,
      height: 20,
      color: strokeColor,
    },
    style: isTermination
      ? { stroke: strokeColor, strokeDasharray: '5,5' }
      : { stroke: strokeColor },
  };
}

export function getBlockingOutgoingEdgeForConnection<
  T extends Pick<Edge, 'id' | 'source' | 'target' | 'sourceHandle' | 'data'>,
>(
  edges: T[],
  connection: {
    source: string;
    sourceHandle?: string | null;
  },
): T | undefined {
  if (!connection.sourceHandle) {
    return undefined;
  }

  return edges.find(
    (edge) => edge.source === connection.source && edge.sourceHandle === connection.sourceHandle,
  );
}

/**
 * Container options stay under `config` when the rest moves: admission refuses
 * them there on save, and moving them would put them where it admits them.
 * The same list as the API's `CONTAINER_ADMISSION_FIELDS`.
 */
const CONTAINER_ADMISSION_FIELDS = new Set([
  'egress_mode',
  'egress_allow',
  'egress_deny',
  'network_mode',
  'attach_docker_socket',
  'privileged',
  'pid_mode',
  'extra_mounts',
]);

/**
 * A node's handler settings as the editor holds them: `params`, with any
 * settings left under the deprecated `config` key merged underneath.
 *
 * The worker runs a step with `{...config, ...params}` (`container.run` with
 * params alone), and the editor reads only `params`, so a flow imported or
 * written by hand with settings under `config` would open with its fields
 * empty. Merging here shows what the step runs, and the next save stores it
 * under `params`, as the API's `fold_step_config_into_params` does. Like it,
 * this leaves container options under `config`. Only `container.run` is
 * skipped by name: this mapping has no handler catalog, and other
 * container-backed steps cannot hold `config` (a save refuses it, an import
 * drops it).
 */
function stepSettingsFromApi(apiNode: {
  handler?: string | null;
  config?: Record<string, unknown> | null;
  params?: Record<string, unknown> | null;
}): { config?: Record<string, unknown>; params?: Record<string, unknown> } {
  const config = apiNode.config ?? undefined;
  const params = apiNode.params ?? undefined;
  const hasConfig = !!config && Object.keys(config).length > 0;
  if (!hasConfig || apiNode.handler === 'container.run') {
    return { ...(config && { config }), ...(params && { params }) };
  }
  // No prototype, so a key named `__proto__` is kept as a setting.
  const moved: Record<string, unknown> = Object.create(null);
  const kept: Record<string, unknown> = Object.create(null);
  for (const [key, value] of Object.entries(config)) {
    (CONTAINER_ADMISSION_FIELDS.has(key) ? kept : moved)[key] = value;
  }
  return {
    ...(Object.keys(kept).length > 0 && { config: kept }),
    params: { ...moved, ...params },
  };
}

/**
 * Convert API graph definition to React Flow nodes and edges
 */
export function apiToReactFlow(definition: FlowGraphDefinition): {
  nodes: FlowGraphNode[];
  edges: FlowGraphEdge[];
} {
  const nodes: FlowGraphNode[] = definition.nodes.map((apiNode) => {
    // The node's tags map, kept on the data only when it has at least one key.
    const tags = nodeTags(apiNode);
    // Build node data based on type
    const data: FlowGraphNodeData = {
      name: apiNode.name,
      type: apiNode.type,
      // Copy optional fields
      ...(Object.keys(tags).length > 0 && { tags }),
      ...(apiNode.handler && { handler: apiNode.handler }),
      ...stepSettingsFromApi(apiNode),
      ...(apiNode.policy && { policy: apiNode.policy }),
      ...(apiNode.target_selectors && {
        target_selectors: apiNode.target_selectors,
      }),
      // Mounted files selection (null = mount all, [] = mount none)
      ...('mounted_files' in apiNode && {
        mounted_files: apiNode.mounted_files,
      }),
      // Trigger limit for step nodes (0 = unlimited)
      ...('trigger_limit' in apiNode && {
        trigger_limit: apiNode.trigger_limit,
      }),
      // Per-step device-transport override (absent = each device's own)
      ...(apiNode.transport && { transport: apiNode.transport }),
      // Per-step worker-placement override (absent = inherit flow default)
      ...('execution_affinity' in apiNode &&
        apiNode.execution_affinity != null && {
          execution_affinity: apiNode.execution_affinity,
        }),
      ...('execution_worker' in apiNode &&
        apiNode.execution_worker != null && {
          execution_worker: apiNode.execution_worker,
        }),
      // Note: background/wait_for removed from v2 - monitors auto-detected, parallelism via fork/join
      ...(apiNode.terminal_status && {
        terminal_status: apiNode.terminal_status,
      }),
      // Join node fields
      ...(apiNode.join_mode && { join_mode: apiNode.join_mode }),
      ...(apiNode.failure_policy && { failure_policy: apiNode.failure_policy }),
      ...(apiNode.cancel_policy && { cancel_policy: apiNode.cancel_policy }),
      // Branch node fields
      ...(apiNode.branch_mode && { branch_mode: apiNode.branch_mode }),
      ...(apiNode.cases && { cases: apiNode.cases }),
      ...(apiNode.value_expr && { value_expr: apiNode.value_expr }),
      // Decision node fields
      ...(apiNode.options && {
        options: apiNode.options.map((o) => ({ ...o })),
      }),
      // Loop node fields
      ...(apiNode.loop_mode && { loop_mode: apiNode.loop_mode }),
      ...(apiNode.condition && { condition: apiNode.condition }),
      ...(apiNode.count != null && { count: apiNode.count }),
      ...(apiNode.items_expr && { items_expr: apiNode.items_expr }),
      ...(apiNode.max_iterations != null && {
        max_iterations: apiNode.max_iterations,
      }),
      ...(apiNode.iteration_delay_sec != null && {
        iteration_delay_sec: apiNode.iteration_delay_sec,
      }),
      ...(apiNode.collect && { collect: apiNode.collect }),
      ...(apiNode.on_body_failure && {
        on_body_failure: apiNode.on_body_failure,
      }),
      ...(apiNode.max_parallel_iterations != null && {
        max_parallel_iterations: apiNode.max_parallel_iterations,
      }),
      ...(apiNode.parallel_failure_policy && {
        parallel_failure_policy: apiNode.parallel_failure_policy,
      }),
      ...(apiNode.loop_ref && { loop_ref: apiNode.loop_ref }),
      // Set-vars node fields
      ...(apiNode.assignments && { assignments: apiNode.assignments }),
      // Group fields
      ...(apiNode.scope_id && { scope_id: apiNode.scope_id }),
      // Moved ports (absent = every port in its usual place)
      ...(apiNode.port_anchors &&
        Object.keys(apiNode.port_anchors).length > 0 && {
          port_anchors: { ...apiNode.port_anchors },
        }),
    } as FlowGraphNodeData;

    // Loops (like groups) are resizable containers rendered behind their
    // children; give them a size so the frame renders even before a resize.
    const isContainer = apiNode.type === 'group' || apiNode.type === 'loop';
    const containerStyle =
      apiNode.type === 'loop'
        ? {
            style: {
              width: apiNode.width ?? LOOP_DEFAULT_WIDTH,
              height: apiNode.height ?? LOOP_DEFAULT_HEIGHT,
            },
          }
        : {};

    return {
      id: apiNode.id,
      type: getReactFlowNodeType(apiNode.type),
      position: {
        x: apiNode.position_x,
        y: apiNode.position_y,
      },
      data,
      ...(apiNode.width && { width: apiNode.width }),
      ...(apiNode.height && { height: apiNode.height }),
      ...containerStyle,
      // React Flow grouping: scope_id becomes parentId (no extent to avoid constraining)
      ...(apiNode.scope_id && { parentId: apiNode.scope_id }),
      // Containers (group/loop) render behind their child nodes
      ...(isContainer && { zIndex: -1 }),
      // End ports are pinned to their loop frame's corner, never dragged
      ...(apiNode.type === 'loop_end' && { draggable: false }),
    };
  });

  // Legacy blobs may contain exact-duplicate edges (never creatable in the
  // editor). Suffix repeat keys so React Flow ids stay unique without
  // mutating the data — round-trip still emits every edge.
  const seenEdgeKeys = new Map<string, number>();
  const apiNodeById = new Map(definition.nodes.map((n) => [n.id, n]));

  const edges: FlowGraphEdge[] = definition.edges.map((apiEdge) => {
    const isTerminationEdge = apiEdge.type === 'termination';

    // Termination edges: join -> monitor (arrow points to monitor)
    // Regular edges: source -> target (based on outcome)
    const source = isTerminationEdge ? apiEdge.target : apiEdge.source;
    const target = isTerminationEdge ? apiEdge.source : apiEdge.target;
    const edgeType = isTerminationEdge ? 'termination' : 'execution';
    const visuals = buildEdgeVisuals(edgeType, apiEdge.source_outcome);

    // Key from the API-form quadruple (pre-swap), so the id is stable
    // regardless of the termination-edge visual direction swap above.
    const baseKey = edgeKey(apiEdge);
    const dupCount = seenEdgeKeys.get(baseKey) ?? 0;
    seenEdgeKeys.set(baseKey, dupCount + 1);

    return {
      id: dupCount === 0 ? baseKey : `${baseKey}#${dupCount + 1}`,
      source,
      target,
      sourceHandle: isTerminationEdge ? 'termination' : apiEdge.source_outcome,
      targetHandle: isTerminationEdge ? 'termination' : undefined,
      type: visuals.type,
      data: {
        source_outcome: apiEdge.source_outcome,
        type: apiEdge.type ?? edgeType,
        // Normalize null/[] to absent so dirty hashing and editor-created
        // edges agree; waypoints stay in rendered order (no swap needed).
        ...(apiEdge.waypoints?.length && {
          waypoints: apiEdge.waypoints.map((w) => ({ x: w.x, y: w.y })),
        }),
        ...(apiEdge.label_offset && {
          label_offset: {
            x: apiEdge.label_offset.x,
            y: apiEdge.label_offset.y,
          },
        }),
        // Shown when no label is stored; never written back (see edgeLabels.ts).
        // The editor recomputes it from the live node, so renames show at once.
        ...(!isTerminationEdge && {
          default_label: defaultEdgeLabel(apiNodeById.get(apiEdge.source), apiEdge.source_outcome),
        }),
      },
      // Only text the user wrote (or "" for a cleared default) is stored.
      label: apiEdge.label ?? undefined,
      animated: false, // Disable animation by default, will be set in run mode
      markerEnd: visuals.markerEnd,
      style: visuals.style,
    };
  });

  // Canvas notes ride along as React Flow nodes after the graph nodes (React
  // Flow wants parents before children). The API validates notes on every
  // write path, but drafts stored before that may not be clean, so read
  // defensively: skip anything that is not a note object with a string id,
  // and any id already on the canvas (React Flow ids must be unique). A note
  // whose container is gone stays top-level.
  const containerIds = new Set(
    definition.nodes.filter((n) => n.type === 'group' || n.type === 'loop').map((n) => n.id),
  );
  const canvasIds = new Set(definition.nodes.map((n) => n.id));
  const rawNotes: unknown = definition.annotations;
  const noteNodes = (Array.isArray(rawNotes) ? rawNotes : [])
    .filter((note): note is FlowAnnotation => {
      if (typeof note !== 'object' || note === null) return false;
      const id = (note as { id?: unknown }).id;
      if (typeof id !== 'string' || id === '' || canvasIds.has(id)) return false;
      canvasIds.add(id);
      return true;
    })
    .map((note) => annotationToReactFlow(note, containerIds));

  return { nodes: [...nodes, ...noteNodes], edges };
}

// ============================================================
// Canvas notes (graph.annotations)
// ============================================================

export const ANNOTATION_NODE_TYPE = 'annotationNode';
export const ANNOTATION_DEFAULT_WIDTH = 240;
export const ANNOTATION_DEFAULT_HEIGHT = 160;
export const ANNOTATION_MIN_WIDTH = 120;
export const ANNOTATION_MIN_HEIGHT = 60;
export const ANNOTATION_TEXT_MAX_LENGTH = 4000;
export const ANNOTATION_COLORS: FlowAnnotationColor[] = ['yellow', 'blue', 'green', 'red', 'gray'];

/** Whether a React Flow node is a canvas note rather than a graph node. */
export function isAnnotationNode(node: Pick<Node, 'type' | 'data'>): boolean {
  return (
    node.type === ANNOTATION_NODE_TYPE ||
    (node.data as { type?: unknown } | undefined)?.type === 'annotation'
  );
}

function annotationToReactFlow(note: FlowAnnotation, containerIds: Set<string>): FlowGraphNode {
  const parentId = note.scope_id && containerIds.has(note.scope_id) ? note.scope_id : undefined;
  const data: AnnotationNodeData = {
    type: 'annotation',
    name: 'Note',
    text: note.text ?? '',
    color: note.color ?? 'yellow',
  };
  return {
    id: note.id,
    type: ANNOTATION_NODE_TYPE,
    position: { x: note.position_x ?? 0, y: note.position_y ?? 0 },
    data,
    width: note.width ?? ANNOTATION_DEFAULT_WIDTH,
    height: note.height ?? ANNOTATION_DEFAULT_HEIGHT,
    ...(parentId && { parentId }),
  };
}

function annotationToApi(node: Node): FlowAnnotation {
  const data = node.data as AnnotationNodeData;
  // The API stores whole pixels; the resizer can report fractions.
  const width = Math.round(node.width ?? node.measured?.width ?? ANNOTATION_DEFAULT_WIDTH);
  const height = Math.round(node.height ?? node.measured?.height ?? ANNOTATION_DEFAULT_HEIGHT);
  return {
    id: node.id,
    kind: 'text',
    text: data.text ?? '',
    color: data.color ?? 'yellow',
    position_x: node.position.x,
    position_y: node.position.y,
    width: Math.max(width, ANNOTATION_MIN_WIDTH),
    height: Math.max(height, ANNOTATION_MIN_HEIGHT),
    ...(node.parentId && { scope_id: node.parentId }),
  };
}

/** Create a new canvas note, with an id unique among every id on the canvas. */
export function createAnnotationNode(
  position: { x: number; y: number },
  existingIds: Iterable<string>,
): FlowGraphNode {
  const data: AnnotationNodeData = {
    type: 'annotation',
    name: 'Note',
    text: '',
    color: 'yellow',
  };
  return {
    id: makeUniqueNodeId('note', existingIds),
    type: ANNOTATION_NODE_TYPE,
    position,
    data,
    width: ANNOTATION_DEFAULT_WIDTH,
    height: ANNOTATION_DEFAULT_HEIGHT,
  };
}

/**
 * Read the graph-level engine settings off an API graph definition.
 *
 * The editor holds these separately from nodes/edges so they survive a save
 * (reactFlowToApi rebuilds the graph from the canvas and would otherwise drop
 * anything that is not a node or an edge).
 */
export function extractGraphSettings(definition: FlowGraphDefinition): FlowGraphSettings {
  return {
    ...(definition.max_parallelism != null && {
      max_parallelism: definition.max_parallelism,
    }),
    ...(definition.max_total_node_executions != null && {
      max_total_node_executions: definition.max_total_node_executions,
    }),
  };
}

/**
 * Convert React Flow nodes and edges to API graph definition
 */
export function reactFlowToApi(
  nodes: Node[],
  edges: Edge[],
  settings: FlowGraphSettings = {},
): FlowGraphDefinition {
  // Canvas notes are not graph nodes: they go to `annotations`.
  const annotations = nodes.filter(isAnnotationNode).map(annotationToApi);
  const graphNodes = nodes.filter((node) => !isAnnotationNode(node));

  const apiNodes = graphNodes.map((node) => {
    const data = node.data as Exclude<FlowGraphNodeData, AnnotationNodeData>;
    return {
      id: node.id,
      type: data.type,
      name: data.name,
      // Copy optional fields based on type
      ...(isStepData(data) && {
        // Omitted when empty so an untagged step stays absent from the saved
        // definition rather than storing a bare {}.
        ...(data.tags && Object.keys(data.tags).length > 0 && { tags: data.tags }),
        handler: data.handler,
        config: data.config,
        params: data.params,
        policy: data.policy,
        target_selectors: data.target_selectors,
        mounted_files: data.mounted_files,
        ...('trigger_limit' in data && { trigger_limit: data.trigger_limit }),
        ...(data.transport && { transport: data.transport }),
        ...(data.execution_affinity != null && {
          execution_affinity: data.execution_affinity,
        }),
        ...(data.execution_worker != null &&
          data.execution_worker !== '' && {
            execution_worker: data.execution_worker,
          }),
        // Note: background/wait_for not used in graph schema
      }),
      ...(isApprovalData(data) && {
        handler: data.handler || 'control.approval',
        config: data.config,
        params: data.params,
        policy: data.policy,
      }),
      ...(isDecisionData(data) && {
        handler: data.handler || 'control.decision',
        config: data.config,
        params: data.params,
        policy: data.policy,
        options: data.options || [],
      }),
      ...(isPauseData(data) && {
        handler: data.handler || 'control.pause',
        config: data.config,
        params: data.params,
        policy: data.policy,
      }),
      ...(isWaitWindowData(data) && {
        handler: data.handler || 'control.wait_window',
        config: data.config,
        params: data.params,
        policy: data.policy,
      }),
      ...(isTerminalData(data) && {
        terminal_status: data.terminal_status,
      }),
      ...(isJoinData(data) && {
        join_mode: data.join_mode,
        failure_policy: data.failure_policy,
        cancel_policy: data.cancel_policy,
      }),
      ...(isBranchData(data) && {
        branch_mode: data.branch_mode || 'rules',
        cases: data.cases || [],
        ...(data.value_expr && { value_expr: data.value_expr }),
        ...('trigger_limit' in data && { trigger_limit: data.trigger_limit }),
      }),
      ...(isLoopData(data) && {
        loop_mode: data.loop_mode || 'while',
        ...(data.condition && { condition: data.condition }),
        ...(data.count != null && { count: data.count }),
        ...(data.items_expr && { items_expr: data.items_expr }),
        ...(data.max_iterations != null && {
          max_iterations: data.max_iterations,
        }),
        ...(data.iteration_delay_sec != null && {
          iteration_delay_sec: data.iteration_delay_sec,
        }),
        ...(data.collect && { collect: data.collect }),
        // Preserved for round-trip (v1 validation only accepts 'fail')
        ...(data.on_body_failure && { on_body_failure: data.on_body_failure }),
        ...(data.max_parallel_iterations != null && {
          max_parallel_iterations: data.max_parallel_iterations,
        }),
        ...(data.parallel_failure_policy && {
          parallel_failure_policy: data.parallel_failure_policy,
        }),
      }),
      ...(isLoopEndData(data) && data.loop_ref ? { loop_ref: data.loop_ref } : {}),
      ...(isSetVarsData(data) && {
        assignments: data.assignments || [],
        ...('trigger_limit' in data && { trigger_limit: data.trigger_limit }),
      }),
      // Export scope_id from React Flow's parentId for group membership round-trip
      ...(node.parentId && { scope_id: node.parentId }),
      position_x: node.position.x,
      position_y: node.position.y,
      width: node.width,
      height: node.height,
      // Emit only moved ports; none moved stays absent.
      ...(data.port_anchors &&
        Object.keys(data.port_anchors).length > 0 && {
          port_anchors: data.port_anchors,
        }),
    };
  });

  // Build node lookup for edge source_outcome derivation
  const nodeById = new Map(graphNodes.map((n) => [n.id, n]));

  const apiEdges = edges.map((edge) => {
    const data = edge.data as FlowGraphEdgeData | undefined;

    // Check if this is a termination edge
    // Primary: edge.type set by apiToReactFlow/onConnect. Fallback: data.type for robustness.
    const isTerminationEdge = edge.type === 'termination' || data?.type === 'termination';

    // For termination edges, apiToReactFlow swapped source/target for visual rendering
    // (join -> monitor arrow points to monitor). We need to swap back to restore API format.
    // API format: source = monitor (step being terminated), target = join (terminating node)
    const apiSource = isTerminationEdge ? edge.target : edge.source;
    const apiTarget = isTerminationEdge ? edge.source : edge.target;

    // Derive source_outcome: prefer explicit values, then fall back to node type defaults
    // Termination edges use the original source_outcome from data (usually 'joined' from join node)
    let sourceOutcome: string;
    if (isTerminationEdge) {
      // For termination edges, source_outcome should be from the join node's outcome
      sourceOutcome = data?.source_outcome || 'joined';
    } else {
      sourceOutcome = data?.source_outcome || edge.sourceHandle || '';
      if (!sourceOutcome) {
        const sourceNode = nodeById.get(edge.source);
        const sourceType = sourceNode
          ? (sourceNode.data as Exclude<FlowGraphNodeData, AnnotationNodeData>)?.type
          : undefined;
        sourceOutcome = getDefaultOutcomeForNodeType(sourceType);
      }
    }

    const waypoints = data?.waypoints;

    // No id: edges are identified by (source, source_outcome, target, type).
    return {
      source: apiSource,
      source_outcome: sourceOutcome as Outcome,
      target: apiTarget,
      type: (isTerminationEdge ? 'termination' : 'execution') as 'execution' | 'termination',
      label: typeof edge.label === 'string' ? edge.label : undefined,
      // Emit only real routing points; absent/empty stays absent.
      ...(waypoints && waypoints.length > 0 && { waypoints }),
      ...(data?.label_offset && { label_offset: data.label_offset }),
    };
  });

  return {
    nodes: apiNodes,
    edges: apiEdges,
    // Graph-level settings are not represented on the canvas; carry them
    // through so saving the graph never erases them.
    ...(settings.max_parallelism != null && {
      max_parallelism: settings.max_parallelism,
    }),
    ...(settings.max_total_node_executions != null && {
      max_total_node_executions: settings.max_total_node_executions,
    }),
    // Omitted when empty, so a flow without notes saves exactly as before.
    ...(annotations.length > 0 && { annotations }),
  };
}

/**
 * Get default outcome for a node type when not explicitly specified
 */
function getDefaultOutcomeForNodeType(nodeType: FlowGraphNodeType | undefined): string {
  switch (nodeType) {
    case 'start':
      return 'start';
    case 'fork':
      return 'fork';
    case 'join':
      return 'joined';
    case 'approval':
      return 'approved';
    case 'decision':
      return 'expired';
    case 'pause':
    case 'wait_window':
      return 'success';
    case 'branch':
      return 'else';
    case 'loop':
      return 'done';
    case 'set_vars':
      return 'success';
    case 'loop_end':
      return 'success'; // loop_end has no outgoing edges; fallback
    case 'terminal':
      return 'success'; // Terminals don't have outgoing edges, but fallback
    case 'group':
      return 'success'; // Groups are visual containers, no outgoing edges
    case 'step':
    default:
      return 'success';
  }
}
/**
 * Map our node type to React Flow custom node type name
 */
function getReactFlowNodeType(type: FlowGraphNodeType): string {
  switch (type) {
    case 'start':
      return 'startNode';
    case 'step':
      return 'stepNode';
    case 'approval':
      return 'approvalNode';
    case 'decision':
      return 'decisionNode';
    case 'pause':
      return 'pauseNode';
    case 'wait_window':
      return 'waitWindowNode';
    case 'terminal':
      return 'terminalNode';
    case 'fork':
      return 'forkNode';
    case 'join':
      return 'joinNode';
    case 'group':
      return 'groupNode';
    case 'branch':
      return 'branchNode';
    case 'loop':
      return 'loopNode';
    case 'loop_end':
      return 'loopEndNode';
    case 'set_vars':
      return 'setVarsNode';
    default:
      return 'stepNode';
  }
}

// Type guards
function isStepData(data: FlowGraphNodeData): data is FlowGraphNodeData & { type: 'step' } {
  return data.type === 'step';
}

function isApprovalData(data: FlowGraphNodeData): data is FlowGraphNodeData & { type: 'approval' } {
  return data.type === 'approval';
}

function isDecisionData(data: FlowGraphNodeData): data is DecisionNodeData {
  return data.type === 'decision';
}

function isPauseData(data: FlowGraphNodeData): data is FlowGraphNodeData & { type: 'pause' } {
  return data.type === 'pause';
}

function isWaitWindowData(
  data: FlowGraphNodeData,
): data is FlowGraphNodeData & { type: 'wait_window' } {
  return data.type === 'wait_window';
}

function isTerminalData(data: FlowGraphNodeData): data is FlowGraphNodeData & { type: 'terminal' } {
  return data.type === 'terminal';
}

function isJoinData(data: FlowGraphNodeData): data is FlowGraphNodeData & { type: 'join' } {
  return data.type === 'join';
}

function isBranchData(data: FlowGraphNodeData): data is BranchNodeData {
  return data.type === 'branch';
}

function isLoopData(data: FlowGraphNodeData): data is LoopNodeData {
  return data.type === 'loop';
}

function isLoopEndData(data: FlowGraphNodeData): data is LoopEndNodeData {
  return data.type === 'loop_end';
}

function isSetVarsData(data: FlowGraphNodeData): data is SetVarsNodeData {
  return data.type === 'set_vars';
}

/**
 * Generate a unique node ID
 */
export function generateNodeId(): string {
  return `node_${Date.now()}_${Math.random().toString(36).substring(2, 9)}`;
}

/**
 * Create a new start node
 */
export function createStartNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
): FlowGraphNode {
  return {
    id: createAutoNodeIdForType('start', 'Start', existingNodeIds),
    type: 'startNode',
    position,
    data: {
      name: 'Start',
      type: 'start',
    },
  };
}

/**
 * Create a new step node
 */
export function createStepNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string>,
  defaults?: { tags?: Record<string, string>; name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'New Step';

  return {
    id: createAutoStepNodeId(name, existingNodeIds),
    type: 'stepNode',
    position,
    data: {
      name,
      type: 'step',
      // Tags are optional display metadata: a new step carries none unless
      // the caller supplies them (duplicating a node copies its map).
      ...(defaults?.tags && Object.keys(defaults.tags).length > 0
        ? { tags: { ...defaults.tags } }
        : {}),
      handler: '',
      config: {},
      params: {},
    },
  };
}

/**
 * Create a new approval node
 */
export function createApprovalNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'Approval Gate';

  return {
    id: createAutoNodeIdForType('approval', name, existingNodeIds),
    type: 'approvalNode',
    position,
    data: {
      name,
      type: 'approval',
      handler: 'control.approval',
      params: {},
    },
  };
}

/** Options a new decision node starts with (the minimum of two). */
export const DEFAULT_DECISION_OPTIONS = [
  { id: 'a', label: 'Option A' },
  { id: 'b', label: 'Option B' },
] as const;

/**
 * Create a new decision node (a human picks one of the named options)
 */
export function createDecisionNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'Decision';

  return {
    id: createAutoNodeIdForType('decision', name, existingNodeIds),
    type: 'decisionNode',
    position,
    data: {
      name,
      type: 'decision',
      handler: 'control.decision',
      params: {},
      options: DEFAULT_DECISION_OPTIONS.map((o) => ({ ...o })),
    },
  };
}

/**
 * Create a new pause node
 */
export function createPauseNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'Pause';

  return {
    id: createAutoNodeIdForType('pause', name, existingNodeIds),
    type: 'pauseNode',
    position,
    data: {
      name,
      type: 'pause',
      handler: 'control.pause',
      config: {},
      params: {},
    },
  };
}

/**
 * Create a new wait-for-window node
 */
export function createWaitWindowNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'Wait for window';

  return {
    id: createAutoNodeIdForType('wait_window', name, existingNodeIds),
    type: 'waitWindowNode',
    position,
    data: {
      name,
      type: 'wait_window',
      handler: 'control.wait_window',
      config: {},
      params: {},
    },
  };
}

/**
 * Create a new terminal node
 */
export function createTerminalNode(
  position: { x: number; y: number },
  status: 'success' | 'failure' = 'success',
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const labels = {
    success: 'Success',
    failure: 'Failure',
  };
  const name = defaults?.name?.trim() || labels[status];

  return {
    id: createAutoNodeIdForType('terminal', name, existingNodeIds),
    type: 'terminalNode',
    position,
    data: {
      name,
      type: 'terminal',
      terminal_status: status,
    },
  };
}

/**
 * Create a new fork node
 */
export function createForkNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'Fork';

  return {
    id: createAutoNodeIdForType('fork', name, existingNodeIds),
    type: 'forkNode',
    position,
    data: {
      name,
      type: 'fork',
    },
  };
}

/**
 * Create a new join node
 */
export function createJoinNode(
  position: { x: number; y: number },
  mode: JoinMode = 'all',
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || (mode === 'all' ? 'Join All' : 'Join Any');

  return {
    id: createAutoNodeIdForType('join', name, existingNodeIds),
    type: 'joinNode',
    position,
    data: {
      name,
      type: 'join',
      join_mode: mode,
      failure_policy: 'propagate',
      cancel_policy: 'wait',
    },
  };
}

/**
 * Create a new branch node (conditional routing: if/elif/else)
 */
export function createBranchNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'Branch';

  return {
    id: createAutoNodeIdForType('branch', name, existingNodeIds),
    type: 'branchNode',
    position,
    data: {
      name,
      type: 'branch',
      branch_mode: 'rules',
      cases: [{ id: 'c1', label: 'Case 1', when: '' }],
    },
  };
}

/**
 * Create a new loop head node (defaults to a count loop)
 */
export function createLoopNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'Loop';
  return {
    id: createAutoNodeIdForType('loop', name, existingNodeIds),
    type: 'loopNode',
    position,
    data: {
      name,
      type: 'loop',
      loop_mode: 'count',
      count: 3,
      max_iterations: 100,
    },
    // A loop is a resizable container; body nodes become its children.
    // Render behind children so they sit inside the frame.
    style: { width: LOOP_DEFAULT_WIDTH, height: LOOP_DEFAULT_HEIGHT },
    zIndex: -1,
  };
}

/**
 * Create a loop container together with its docked Loop End port.
 *
 * The end is a CHILD of the frame (parentId → scope_id) placed at the
 * inner bottom-right, with loop_ref pre-paired — so a fresh loop reads
 * start → … → end without the user hunting for a separate Loop End node.
 */
export function createLoopWithEnd(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): { loop: FlowGraphNode; end: FlowGraphNode } {
  const loop = createLoopNode(position, existingNodeIds, defaults);
  const end = createLoopEndNode(
    // Relative to the frame: inner bottom-right corner (the editor re-docks
    // it there whenever the frame resizes).
    loopEndDockPosition(LOOP_DEFAULT_WIDTH, LOOP_DEFAULT_HEIGHT),
    [...existingNodeIds, loop.id],
    { loopRef: loop.id },
  );
  end.parentId = loop.id;
  // The end port is pinned to the frame corner, not freely draggable.
  end.draggable = false;
  return { loop, end };
}

/**
 * Create a new loop end node
 */
export function createLoopEndNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string; loopRef?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'Loop End';
  return {
    id: createAutoNodeIdForType('loop_end', name, existingNodeIds),
    type: 'loopEndNode',
    position,
    data: {
      name,
      type: 'loop_end',
      ...(defaults?.loopRef ? { loop_ref: defaults.loopRef } : {}),
    },
  };
}

/**
 * Create a new set-variables node
 */
export function createSetVarsNode(
  position: { x: number; y: number },
  existingNodeIds: Iterable<string> = [],
  defaults?: { name?: string },
): FlowGraphNode {
  const name = defaults?.name?.trim() || 'Set Variables';
  return {
    id: createAutoNodeIdForType('set_vars', name, existingNodeIds),
    type: 'setVarsNode',
    position,
    data: {
      name,
      type: 'set_vars',
      assignments: [{ name: 'counter', expr: '(run.vars.counter | default(0) | int) + 1' }],
    },
  };
}

/**
 * Create a new group node
 */
export function createGroupNode(position: { x: number; y: number }): FlowGraphNode {
  return {
    id: generateNodeId(),
    type: 'groupNode',
    position,
    data: {
      name: 'Group',
      type: 'group',
      collapsed: false,
    },
    style: { width: 300, height: 200 },
    // Group nodes should render behind other nodes
    zIndex: -1,
  };
}
