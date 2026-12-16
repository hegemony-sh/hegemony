// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Types for the Flow Graph Editor
 *
 * This file defines React Flow-specific types that extend the generated API types.
 * API types are imported from contract.ts (single source of truth).
 */
import type { Node, Edge, NodeProps as RFNodeProps } from '@xyflow/react';
import type {
  StepPolicy,
  FlowGraphNodeType,
  PortAnchor,
  EdgeWaypoint,
  FlowAnnotation,
  FlowAnnotationColor,
  ExecutionAffinity,
  FlowNotificationTemplateOverride,
  NotificationDestination,
  NotificationEvent,
  FlowOutputDefinition,
  FlowRunLimits,
  FlowNetworkPolicy,
  BranchCase,
  BranchMode,
  DecisionOption,
  LoopMode,
  LoopBodyFailurePolicy,
  ParallelIterationFailurePolicy,
  SetVarAssignment,
} from '../../api/contract';
import type { NodeStatus } from './nodeStatus';

// Re-export FlowGraphNodeType from contract (now includes fork/join/group)
export type { FlowGraphNodeType };
export type { ExecutionAffinity };
// Waypoint and port anchor shapes come from the API contract — the single source of truth.
export type { PortAnchor, EdgeWaypoint };
// Canvas notes (graph.annotations) come from the API contract too.
export type { FlowAnnotation, FlowAnnotationColor };

// Re-export status types
export type { NodeStatus, NodeExecutionStatus, MonitorInfo } from './nodeStatus';

// Re-export API types for convenience
export type { StepPolicy };

// Re-export from contract for consumers
export type { FlowGraphDefinition as ApiFlowGraphDefinition } from '../../api/contract';

// ============================================================
// Editor-friendly UI types (optional fields for convenience)
// ============================================================

// Local subscription type for graph editor (before flow is saved)
export interface LocalSubscription {
  id: string; // temp ID for UI
  destination_id: string;
  destination_name: string;
  event: NotificationEvent;
}

export interface TargetRoleHint {
  role: string;
  description?: string | null;
  required: boolean;
  multiple: boolean;
}

// ============================================================
// React Flow Node Data Types
// ============================================================
// These extend API types with index signatures required by React Flow

// Terminal status for terminal nodes
export type TerminalStatus = 'success' | 'failure';

/**
 * Moved ports of one node, by port: 'in' for the input, 'termination' for a
 * monitor's termination input, the outcome name for an output.
 */
export type PortAnchors = Record<string, PortAnchor>;

/**
 * Base data for all node types.
 * The index signature [key: string]: unknown is required by React Flow
 * to allow arbitrary properties to be passed through to custom node components.
 */
export interface FlowGraphNodeBaseData {
  name: string;
  type: FlowGraphNodeType;
  /** Ports moved on the node's outline; absent or unlisted = usual place. */
  port_anchors?: PortAnchors;
  // Editor callbacks (passed from FlowGraphEditor via useReactFlow)
  onEdit?: (nodeId: string) => void;
  onDuplicate?: (nodeId: string) => void;
  onDelete?: (nodeId: string) => void;
  /** Move a port to a compass point; undefined puts it back in its usual place. */
  onPortAnchorChange?: (nodeId: string, port: string, anchor: PortAnchor | undefined) => void;
  // Execution status (for run visualization - undefined in design mode)
  status?: NodeStatus;
  // Runtime visualization props (set during run execution)
  usedOutcome?: string;
  isReached?: boolean;
  // Join node visualization: has termination edge
  hasTerminationEdge?: boolean;
  /** Index signature required by React Flow for custom node data */
  [key: string]: unknown;
}

// Start node data
export interface StartNodeData extends FlowGraphNodeBaseData {
  type: 'start';
}

// Step node data (executable step)
export interface StepNodeData extends FlowGraphNodeBaseData {
  type: 'step';
  /** Free-form key=value tags; `phase` and `kind` are ordinary keys here. */
  tags?: Record<string, string>;
  handler?: string;
  config?: Record<string, unknown>;
  params?: Record<string, unknown>;
  policy?: StepPolicy;
  target_selectors?: Array<Record<string, unknown>>;
  /** File attachment selection: null=all, []=none, entries=selective */
  mounted_files?: string[] | null;
  /** Trigger limit: max times node fires. Default 1, 0 = unlimited */
  trigger_limit?: number;
  /** Device-transport override for this step. Absent = each device's own transport. */
  transport?: string | null;
  /** Per-step worker-placement override. Absent = inherit flow default. */
  execution_affinity?: ExecutionAffinity | null;
  /** Worker id to pin this step to when execution_affinity is 'explicit'. */
  execution_worker?: string | null;
  // Note: background/wait_for removed - monitors auto-detected, parallelism via fork/join
}

// Approval node data
export interface ApprovalNodeData extends FlowGraphNodeBaseData {
  type: 'approval';
  handler?: string;
  config?: Record<string, unknown>;
  params?: Record<string, unknown>;
  policy?: StepPolicy;
}

// Decision node data: a human gate where the person picks one of the named
// options; each option is an outcome handle `case:<option id>`.
export interface DecisionNodeData extends FlowGraphNodeBaseData {
  type: 'decision';
  handler?: string;
  config?: Record<string, unknown>;
  params?: Record<string, unknown>;
  policy?: StepPolicy;
  options?: DecisionOption[];
}

// Pause node data (waits for manual resume)
export interface PauseNodeData extends FlowGraphNodeBaseData {
  type: 'pause';
  handler?: string;
  config?: Record<string, unknown>;
  params?: Record<string, unknown>;
  policy?: StepPolicy;
}

// Wait-for-window node data (holds the run until its maintenance window opens).
// params.window_input names the form's maintenance-window field.
export interface WaitWindowNodeData extends FlowGraphNodeBaseData {
  type: 'wait_window';
  handler?: string;
  config?: Record<string, unknown>;
  params?: Record<string, unknown>;
  policy?: StepPolicy;
}

// Terminal node data
export interface TerminalNodeData extends FlowGraphNodeBaseData {
  type: 'terminal';
  terminal_status?: TerminalStatus;
}

// Fork node data (for parallelism - splits execution into branches)
export interface ForkNodeData extends FlowGraphNodeBaseData {
  type: 'fork';
  // Optional label for the fork
  label?: string;
}

// Join mode types
export type JoinMode = 'all' | 'any';
export type JoinFailurePolicy = 'propagate' | 'fail_fast' | 'ignore_failures';
export type JoinCancelPolicy = 'cancel_others' | 'wait';

// Join node data (for parallelism - waits for branches to complete)
export interface JoinNodeData extends FlowGraphNodeBaseData {
  type: 'join';
  join_mode?: JoinMode;
  failure_policy?: JoinFailurePolicy;
  cancel_policy?: JoinCancelPolicy;
}

// Group node data (visual container for grouping nodes)
export interface GroupNodeData extends FlowGraphNodeBaseData {
  type: 'group';
  collapsed?: boolean;
}

// Re-export branch/loop/set-vars API types for editor consumers
export type {
  BranchCase,
  BranchMode,
  DecisionOption,
  LoopMode,
  LoopBodyFailurePolicy,
  ParallelIterationFailurePolicy,
  SetVarAssignment,
};

// Branch node data (conditional routing: if/elif/else and value switch)
export interface BranchNodeData extends FlowGraphNodeBaseData {
  type: 'branch';
  branch_mode?: BranchMode;
  cases?: BranchCase[];
  value_expr?: string;
  /** Trigger limit: max times node fires. Default 1, 0 = unlimited (loop patterns) */
  trigger_limit?: number;
}

// Loop head node data (while/until/count/for_each)
export interface LoopNodeData extends FlowGraphNodeBaseData {
  type: 'loop';
  loop_mode?: LoopMode;
  condition?: string;
  count?: number;
  items_expr?: string;
  max_iterations?: number;
  iteration_delay_sec?: number;
  collect?: string;
  /** Body-failure policy (v1 supports only 'fail'; preserved for round-trip) */
  on_body_failure?: LoopBodyFailurePolicy;
  /** Concurrent iterations (count/for_each only). Absent or 1 = sequential */
  max_parallel_iterations?: number;
  /** What a parallel loop does when one iteration fails (needs concurrency) */
  parallel_failure_policy?: ParallelIterationFailurePolicy;
  /** Whether a loop_end port referencing this loop exists (editor-injected) */
  hasEnd?: boolean;
  /** Recreate the docked end port (editor-injected; shown when hasEnd=false) */
  onRestoreEnd?: (nodeId: string) => void;
}

// Loop end node data (tail: routes back to its loop head)
export interface LoopEndNodeData extends FlowGraphNodeBaseData {
  type: 'loop_end';
  loop_ref?: string;
}

// Set-variables node data (run-scoped variable assignments)
export interface SetVarsNodeData extends FlowGraphNodeBaseData {
  type: 'set_vars';
  assignments?: SetVarAssignment[];
  /** Trigger limit: max times node fires. Default 1, 0 = unlimited (loop patterns) */
  trigger_limit?: number;
}

/**
 * Canvas note data (graph.annotations). Notes are not graph nodes: they live
 * in React Flow state as `annotationNode` nodes so they can be dragged,
 * resized and edited, and `reactFlowToApi` splits them back out on save.
 * `name` is fixed so panel headers that read it keep working.
 */
export interface AnnotationNodeData {
  type: 'annotation';
  name: string;
  text: string;
  color: FlowAnnotationColor;
  onEdit?: (nodeId: string) => void;
  onDuplicate?: (nodeId: string) => void;
  onDelete?: (nodeId: string) => void;
  /** Index signature required by React Flow for custom node data */
  [key: string]: unknown;
}

// Union of all node data types
export type FlowGraphNodeData =
  | StartNodeData
  | StepNodeData
  | ApprovalNodeData
  | DecisionNodeData
  | PauseNodeData
  | WaitWindowNodeData
  | TerminalNodeData
  | ForkNodeData
  | JoinNodeData
  | GroupNodeData
  | BranchNodeData
  | LoopNodeData
  | LoopEndNodeData
  | SetVarsNodeData
  | AnnotationNodeData;

// React Flow node with our custom data
export type FlowGraphNode = Node<FlowGraphNodeData>;

// Node props for custom node components
export type NodeProps<T extends FlowGraphNodeBaseData | AnnotationNodeData = FlowGraphNodeData> =
  RFNodeProps<Node<T>>;

// ============================================================
// React Flow Edge Types
// ============================================================

// Outcome types for edges (source handles)
export type StepOutcome = 'success' | 'failure';
export type ApprovalOutcome = 'approved' | 'rejected' | 'expired';
export type StartOutcome = 'start';
export type ForkOutcome = 'fork';
export type JoinOutcome = 'joined' | 'join_failed';
// Branch outcomes: one 'case:<id>' handle per case plus fixed else/error
export type BranchOutcome = 'else' | 'error' | `case:${string}`;
// Decision outcomes: one 'case:<id>' handle per option plus expired
export type DecisionOutcome = 'expired' | `case:${string}`;
export type LoopOutcome = 'iterate' | 'done' | 'max_iterations';
export type SetVarsOutcome = 'success' | 'error';
export type Outcome =
  | StartOutcome
  | StepOutcome
  | ApprovalOutcome
  | ForkOutcome
  | JoinOutcome
  | BranchOutcome
  | DecisionOutcome
  | LoopOutcome
  | SetVarsOutcome;

/** Build the outcome/handle id for a branch case id. */
export function caseOutcome(caseId: string): BranchOutcome {
  return `case:${caseId}`;
}

// Edge data for React Flow
export interface FlowGraphEdgeData {
  source_outcome: Outcome;
  type?: 'execution' | 'termination';
  /** Manual routing points; absent = automatic routing. Never empty. */
  waypoints?: EdgeWaypoint[];
  /** Label moved away from the path midpoint by this offset; absent = midpoint. */
  label_offset?: EdgeWaypoint;
  /** Label shown when none is stored (branch/decision edges). Never saved. */
  default_label?: string;
  [key: string]: unknown;
}

/**
 * Client-side identity key for an edge, derived from its API-form quadruple
 * (type, source, source_outcome, target). Edges carry no persisted id — this
 * key exists only for React Flow (which requires a unique edge id), selection
 * state, and test ids. encodeURIComponent escapes '|', so joining with '|'
 * cannot collide even for node ids or outcomes containing exotic characters.
 */
export function edgeKey(edge: {
  source: string;
  source_outcome: string;
  target: string;
  type?: string | null;
}): string {
  const marker = edge.type === 'termination' ? 't' : 'x';
  return [marker, edge.source, edge.source_outcome, edge.target].map(encodeURIComponent).join('|');
}

// React Flow edge with our custom data
export type FlowGraphEdge = Edge<FlowGraphEdgeData>;

// ============================================================
// Editor-specific Graph Definition
// ============================================================
// This mirrors the API FlowGraphDefinition but uses editor-friendly types

/**
 * Graph-level engine settings (siblings of nodes/edges in the API graph).
 *
 * They are carried through the editor untouched so a save from the UI cannot
 * silently drop a value set via YAML or the API. Absent = engine default.
 */
export interface FlowGraphSettings {
  /** Step activities one run may keep in flight (default 20, ceiling 100) */
  max_parallelism?: number;
  /** Per-run node-execution budget (default 750, ceiling 2000) */
  max_total_node_executions?: number;
}

export interface FlowGraphDefinition extends FlowGraphSettings {
  nodes: Array<{
    id: string;
    type: FlowGraphNodeType;
    name: string;
    tags?: Record<string, string>;
    handler?: string;
    config?: Record<string, unknown>;
    params?: Record<string, unknown>;
    policy?: StepPolicy;
    target_selectors?: Array<Record<string, unknown>>;
    terminal_status?: TerminalStatus;
    // Join node fields
    join_mode?: JoinMode;
    failure_policy?: JoinFailurePolicy;
    cancel_policy?: JoinCancelPolicy;
    // Branch node fields
    branch_mode?: BranchMode;
    cases?: BranchCase[];
    value_expr?: string;
    // Decision node field
    options?: DecisionOption[];
    // Loop node fields
    loop_mode?: LoopMode;
    condition?: string;
    count?: number;
    items_expr?: string;
    max_iterations?: number;
    iteration_delay_sec?: number;
    collect?: string;
    on_body_failure?: LoopBodyFailurePolicy;
    max_parallel_iterations?: number;
    parallel_failure_policy?: ParallelIterationFailurePolicy;
    // Loop end node field
    loop_ref?: string;
    // Set-vars node field
    assignments?: SetVarAssignment[];
    // Group membership
    scope_id?: string;
    // Container handler: mounted flow-attachment paths
    mounted_files?: string[] | null;
    // Step trigger limit (not valid on approval nodes)
    trigger_limit?: number;
    // Per-step device-transport override
    transport?: string | null;
    // Per-step execution placement override
    execution_affinity?: ExecutionAffinity | null;
    execution_worker?: string | null;
    // Canvas position
    position_x: number;
    position_y: number;
    // Editor-only sizing hints (stripped from YAML exports)
    width?: number | null;
    height?: number | null;
    // Moved ports by port name (null/absent = every port in its usual place)
    port_anchors?: Record<string, PortAnchor> | null;
  }>;
  // Edges carry no id: identity is the (source, source_outcome, target, type)
  // quadruple. React Flow keys are derived client-side via edgeKey().
  edges: Array<{
    source: string;
    source_outcome: Outcome;
    target: string;
    type?: 'execution' | 'termination';
    label?: string | null;
    // Manual routing points in rendered order (null/absent = automatic)
    waypoints?: EdgeWaypoint[] | null;
    // Label offset from the path midpoint (null/absent = at the midpoint)
    label_offset?: EdgeWaypoint | null;
  }>;
  // Canvas notes: purely visual, never sent to the run engine
  annotations?: FlowAnnotation[];
}

// ============================================================
// Editor State Types
// ============================================================

// Selected element in the editor
export type SelectedElement = { type: 'node'; id: string } | { type: 'edge'; id: string } | null;

// Versioning info from API
export interface FlowVersioningInfo {
  committedVersion: number | null;
  draftHash: string | null;
  committedHash: string | null;
  draftUpdatedAt: string | null;
  isDirty: boolean;
}

export interface FlowEditorVersioningState {
  hasUnsavedChanges: boolean;
  hasDraftChanges: boolean;
  /**
   * Persist the draft. `overrides` patches the payload built from editor state
   * for callers that must save a value they just set: a React state update is
   * not visible to this closure in the same tick, so the header's name field
   * would otherwise create the flow under the previous name.
   */
  saveDraft: (overrides?: Partial<FlowSavePayload>) => Promise<void>;
  commit: (message: string) => Promise<void>;
  revertDraft: () => Promise<void>;
  restoreVersion: (version: number) => Promise<void>;
  loadVersions: () => Promise<FlowVersionSummary[]>;
  compareVersions?: (fromVersion: number, toVersion: number) => Promise<FlowVersionComparison>;
  runVersion?: (version: number) => void;
  loadVersionDefinition?: (
    version: number,
  ) => Promise<{ definition_json: Record<string, unknown> }>;
}

// Version summary for history list
export interface FlowVersionSummary {
  version: number;
  message: string | null;
  createdAt: string;
  createdBy: string | null;
}

/** Per-flow override of the default notification message templates. */
export type NotificationTemplateOverride = FlowNotificationTemplateOverride;

// Save payload includes graph + flow-level settings
export interface FlowSavePayload {
  name: string;
  description: string;
  /** Flow tags (key=value), replaced wholesale on save. */
  tags: Record<string, string>;
  graph: FlowGraphDefinition;
  targetRoles: TargetRoleHint[];
  outputs: Record<string, FlowOutputDefinition>;
  stepTimeoutSeconds?: number;
  executionAffinity: ExecutionAffinity;
  executionWorker: string;
  notificationTemplates?: NotificationTemplateOverride;
  runLimits?: FlowRunLimits;
  networkPolicy?: FlowNetworkPolicy;
  graphSettings?: FlowGraphSettings;
}

// Editor props
export interface FlowVersionComparison {
  from_version: number;
  to_version: number;
  from_definition: Record<string, unknown>;
  to_definition: Record<string, unknown>;
  added_nodes: string[];
  removed_nodes: string[];
  modified_nodes: string[];
  added_edges: string[];
  removed_edges: string[];
}

/** State exposed by the editor for external settings rendering */
export interface FlowEditorSettingsState {
  flowId?: string;
  flowName: string;
  flowDescription: string;
  flowTags: Record<string, string>;
  targetRoles: TargetRoleHint[];
  stepTimeoutSeconds?: number;
  executionAffinity: ExecutionAffinity;
  executionWorker: string;
  outputs: Record<string, FlowOutputDefinition>;
  notificationTemplates: NotificationTemplateOverride;
  runLimits: FlowRunLimits;
  networkPolicy: FlowNetworkPolicy;
  graphSettings: FlowGraphSettings;
  subscriptions: {
    id: string;
    destination_id: string;
    destination_name: string;
    event: NotificationEvent;
  }[];
  availableDestinations: NotificationDestination[];
  isDirty: boolean;
  /** Committed flow version, or null when the flow has never been committed. */
  committedVersion: number | null;
  /** Whether the draft (incl. unsaved edits) differs from the committed version. */
  hasDraftChanges: boolean;
  setFlowName: (name: string) => void;
  setFlowDescription: (desc: string) => void;
  setFlowTags: (tags: Record<string, string>) => void;
  setTargetRoles: (roles: TargetRoleHint[]) => void;
  setStepTimeoutSeconds: (seconds: number | undefined) => void;
  setExecutionAffinity: (affinity: ExecutionAffinity) => void;
  setExecutionWorker: (worker: string) => void;
  setOutputs: (outputs: Record<string, FlowOutputDefinition>) => void;
  setNotificationTemplates: (templates: NotificationTemplateOverride) => void;
  setRunLimits: (limits: FlowRunLimits) => void;
  setNetworkPolicy: (policy: FlowNetworkPolicy) => void;
  setGraphSettings: (settings: FlowGraphSettings) => void;
  setSubscriptions: (
    subs: {
      id: string;
      destination_id: string;
      destination_name: string;
      event: NotificationEvent;
    }[],
  ) => void;
}

export interface FlowGraphEditorProps {
  flowId?: string;
  initialName?: string;
  initialDescription?: string;
  initialTags?: Record<string, string>;
  initialDefinition?: FlowGraphDefinition;
  targetRoles?: TargetRoleHint[];
  initialStepTimeoutSeconds?: number;
  initialExecutionAffinity?: ExecutionAffinity;
  initialExecutionWorker?: string;
  initialOutputs?: Record<string, FlowOutputDefinition>;
  initialNotificationTemplates?: NotificationTemplateOverride;
  initialRunLimits?: FlowRunLimits;
  initialNetworkPolicy?: FlowNetworkPolicy;
  readOnly?: boolean;
  // Versioning props
  versioningInfo?: FlowVersioningInfo;
  onSave?: (payload: FlowSavePayload) => void;
  onSaveDraft?: (payload: FlowSavePayload) => Promise<void>;
  onCommit?: (payload: FlowSavePayload, message: string) => Promise<void>;
  onRevertDraft?: () => Promise<void>;
  onRestoreVersion?: (version: number) => Promise<void>;
  onLoadVersions?: () => Promise<FlowVersionSummary[]>;
  onCompareVersions?: (fromVersion: number, toVersion: number) => Promise<FlowVersionComparison>;
  onRunVersion?: (version: number) => void;
  onLoadVersionDefinition?: (
    version: number,
  ) => Promise<{ definition_json: Record<string, unknown> }>;
  /** Render prop for externalizing settings state (used by FlowEditorShell) */
  onSettingsStateChange?: (state: FlowEditorSettingsState | null) => void;
  /** Expose versioning actions/state so the shell can render global controls */
  onVersioningStateChange?: (state: FlowEditorVersioningState | null) => void;
}

// ============================================================
// Mapping Functions
// ============================================================

// Get outcomes available for a node type.
// Branch and decision outcomes are dynamic (per-case / per-option) — pass the
// node data to enumerate them.
export function getNodeOutcomes(
  nodeType: FlowGraphNodeType,
  data?: Pick<BranchNodeData, 'cases'> & Pick<DecisionNodeData, 'options'>,
): Outcome[] {
  switch (nodeType) {
    case 'start':
      return ['start'];
    case 'step':
      return ['success', 'failure'];
    case 'approval':
      return ['approved', 'rejected', 'expired'];
    case 'decision':
      return [...(data?.options ?? []).map((o) => caseOutcome(o.id)), 'expired'];
    case 'pause':
    case 'wait_window':
      return ['success', 'failure'];
    case 'fork':
      return ['fork'];
    case 'join':
      return ['joined', 'join_failed'];
    case 'branch':
      return [...(data?.cases ?? []).map((c) => caseOutcome(c.id)), 'else', 'error'];
    case 'loop':
      return ['iterate', 'done', 'max_iterations'];
    case 'set_vars':
      return ['success', 'error'];
    case 'loop_end':
    case 'terminal':
    case 'group':
      return [];
    default:
      return [];
  }
}

// Get label for an outcome. Pass the branch's cases (or the decision's
// options) to resolve `case:<id>` outcomes to their human labels (falls back
// to the raw id).
export function getOutcomeLabel(
  outcome: Outcome,
  cases?: ReadonlyArray<{ id: string; label: string }>,
): string {
  if (outcome.startsWith('case:')) {
    const id = outcome.slice('case:'.length);
    return cases?.find((c) => c.id === id)?.label || id;
  }
  const labels: Record<string, string> = {
    start: 'Start',
    success: 'Success',
    failure: 'Failure',
    approved: 'Approved',
    rejected: 'Rejected',
    expired: 'Expired',
    fork: 'Fork',
    joined: 'Joined',
    join_failed: 'Join Failed',
    else: 'Else',
    error: 'Error',
    iterate: 'Iterate',
    done: 'Done',
    max_iterations: 'Max Iterations',
  };
  return labels[outcome] || outcome;
}

/** Stroke color for termination edges (orange-500). */
export const TERMINATION_STROKE = '#f97316';

// Get color for an outcome (for edge styling)
export function getOutcomeColor(outcome: string): string {
  if (outcome.startsWith('case:')) {
    return '#f59e0b'; // Amber - branch case edges
  }
  const colors: Record<string, string> = {
    start: '#6366f1', // Indigo
    success: '#22c55e', // Green
    failure: '#ef4444', // Red
    cancelled: '#f59e0b', // Amber
    approved: '#22c55e', // Green
    rejected: '#ef4444', // Red
    expired: '#f59e0b', // Amber
    fork: '#8b5cf6', // Purple
    joined: '#22c55e', // Green
    join_failed: '#ef4444', // Red
    else: '#64748b', // Slate - branch else edge
    error: '#ef4444', // Red - branch/set_vars error edge
    iterate: '#6366f1', // Indigo - loop body
    done: '#22c55e', // Green - loop finished
    max_iterations: '#f59e0b', // Amber - loop safety cap
    termination: TERMINATION_STROKE,
  };
  return colors[outcome] || '#94a3b8';
}
