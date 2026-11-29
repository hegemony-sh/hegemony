// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Projected trigger nodes — a live, render-time-only overlay showing how a
 * flow gets started (manually, by schedules, by webhook endpoints).
 *
 * Projected nodes and edges are NEVER part of the editor's React Flow state:
 * they are appended to the arrays passed to <ReactFlow> after all state-derived
 * decoration, so they cannot reach save payloads, dirty-detection hashes,
 * validation, or version diffs. Schedules and webhooks stay standalone
 * entities; the graph is just the place to see and reach them.
 *
 * Visibility is version-scoped: a trigger appears only on the flow version it
 * would actually start. A pinned trigger applies to exactly its pinned
 * version; an unpinned trigger follows "latest committed" and therefore
 * applies to the current committed version. Manual start applies everywhere
 * (the run form can pick any version).
 */
import type { Edge, Node } from '@xyflow/react';
import type { Flow, ScheduleListItem, WebhookEndpointListItem } from '../../../api/contract';

/** Id namespace for projected nodes/edges; '__' is not valid in user node ids
 *  produced by the editor's id factories, and state-node ids are checked
 *  against the graph anyway before any destructive action. */
export const TRIGGER_NODE_PREFIX = '__trigger:';
const TRIGGER_EDGE_PREFIX = '__trigger-edge:';

export const MANUAL_TRIGGER_ID = `${TRIGGER_NODE_PREFIX}manual`;
const OVERFLOW_TRIGGER_ID = `${TRIGGER_NODE_PREFIX}overflow`;
const SUBFLOW_TRIGGER_ID = `${TRIGGER_NODE_PREFIX}subflow`;
const CALLER_TRIGGER_PREFIX = `${TRIGGER_NODE_PREFIX}caller:`;

/** Max projected trigger nodes rendered on the canvas (incl. Manual); the
 *  remainder collapses into one "+N more" overflow node. */
const MAX_VISIBLE_TRIGGERS = 8;

const TRIGGER_NODE_X_OFFSET = 400;
const TRIGGER_NODE_SPACING = 78;
const GRID = 15;

/** Fixed card size, mirrored by TriggerNode's Tailwind classes (w-64 h-16).
 *  Projected nodes are recreated on every projection rebuild, so React Flow
 *  can never persist measured dimensions onto them — pre-declaring the size
 *  keeps `useNodesInitialized` (and therefore the editor's reveal gate)
 *  settling instead of waiting forever for a measurement that cannot stick. */
export const TRIGGER_NODE_WIDTH = 256;
export const TRIGGER_NODE_HEIGHT = 64;

export type TriggerKind = 'manual' | 'schedule' | 'webhook' | 'subflow' | 'overflow';

export interface TriggerOverflowEntry {
  kind: 'schedule' | 'webhook' | 'subflow';
  /** Schedule or webhook id; the parent flow's id for a `subflow` entry. */
  id: string;
  name: string;
  active: boolean;
  /** Parent flow entry: names of its `flow.run` steps that start this flow. */
  steps?: string[];
  /** Parent flow entry: the parent has uncommitted changes to its graph. */
  parentHasDraftChanges?: boolean;
}

/** One `flow.run` step of a parent flow that starts this flow. */
export interface CallerStep {
  nodeId: string;
  name: string;
  /** Child version the step pins, or null when it follows latest committed. */
  versionPin: number | null;
}

/** Data payload of a projected trigger node. Deliberately NOT a
 *  FlowGraphNodeData — its `kind` values must never collide with the
 *  backend-owned FlowGraphNodeType enum. */
export interface TriggerNodeData extends Record<string, unknown> {
  kind: TriggerKind;
  label: string;
  sublabel?: string;
  active: boolean;
  shared: boolean;
  entityId?: string;
  /** Pinned-version chip, e.g. "v3"; absent for latest-following triggers. */
  versionLabel?: string;
  /** Run view: this trigger started the run being shown. */
  actual?: boolean;
  /** Run view: applicable to the run's version but not what started it. */
  dimmed?: boolean;
  /** Run view: the actual trigger's entity no longer exists. */
  missing?: boolean;
  /** Run view, subflow trigger: the parent run to link to. */
  parentRunId?: string;
  /** Run view, manual trigger: who started the run. */
  createdBy?: string;
  /**
   * Caller node: the parent flow's `flow.run` steps that start this flow. One
   * card stands for the whole parent flow, so a parent that calls this flow
   * from several steps adds one card, not one per step.
   */
  callerSteps?: CallerStep[];
  /** Caller node: the parent flow has uncommitted changes to its graph. */
  parentHasDraftChanges?: boolean;
  /** Run view: this card was recorded with the run, not read from live config. */
  fromSnapshot?: boolean;
  /**
   * Chip shown when the card is inactive. A schedule is "Paused" and that is
   * the default; the Manual card is "Off", because there is no cadence to
   * resume - the flow simply refuses hand-started runs.
   */
  inactiveLabel?: string;
  overflow?: TriggerOverflowEntry[];
}

export function scheduleTriggerId(scheduleId: string): string {
  return `${TRIGGER_NODE_PREFIX}schedule:${scheduleId}`;
}

export function webhookTriggerId(webhookId: string): string {
  return `${TRIGGER_NODE_PREFIX}webhook:${webhookId}`;
}

export function callerTriggerId(parentFlowId: string): string {
  return `${CALLER_TRIGGER_PREFIX}${parentFlowId}`;
}

export function isProjectedTriggerId(id: string): boolean {
  return id.startsWith(TRIGGER_NODE_PREFIX);
}

export interface TriggerSelection {
  kind: TriggerKind;
  entityId?: string;
}

/** Parse a projected node id back into its trigger selection. */
export function parseTriggerId(id: string): TriggerSelection | null {
  if (!isProjectedTriggerId(id)) return null;
  const rest = id.slice(TRIGGER_NODE_PREFIX.length);
  if (rest === 'manual') return { kind: 'manual' };
  if (rest === 'overflow') return { kind: 'overflow' };
  if (rest === 'subflow') return { kind: 'subflow' };
  if (rest.startsWith('caller:')) {
    // caller:<parentFlowId> — the panel reads the calling steps from the
    // node's data, so the selection only carries the parent flow.
    const parentFlowId = rest.slice('caller:'.length);
    return parentFlowId ? { kind: 'subflow', entityId: parentFlowId } : null;
  }
  const sep = rest.indexOf(':');
  if (sep <= 0) return null;
  const kind = rest.slice(0, sep);
  const entityId = rest.slice(sep + 1);
  if ((kind === 'schedule' || kind === 'webhook') && entityId) {
    return { kind, entityId };
  }
  return null;
}

function snap(v: number): number {
  return Math.round(v / GRID) * GRID;
}

/**
 * Does a trigger with this pin start the given flow version?
 *
 * - a pinned trigger applies to exactly its pinned version;
 * - an unpinned trigger resolves "latest committed" at fire time, so it
 *   applies to the current committed version (and to a flow that has no
 *   committed version yet, where it is merely configured-but-inert).
 */
export function triggerAppliesToVersion(
  pin: number | null | undefined,
  viewVersion: number | null,
  committedVersion: number | null,
): boolean {
  if (pin != null) return viewVersion != null && pin === viewVersion;
  if (viewVersion == null) return committedVersion == null;
  return viewVersion === committedVersion;
}

function scheduleSublabel(schedule: ScheduleListItem): string {
  if (schedule.schedule_type === 'one_time') return 'One-time';
  if (schedule.cron_expression) return `Cron (UTC): ${schedule.cron_expression}`;
  if (schedule.interval_seconds) return `Every ${schedule.interval_seconds}s`;
  return 'Recurring';
}

interface TriggerEntry {
  id: string;
  data: TriggerNodeData;
}

/** A `flow.run` step in another flow that starts this one. */
export interface FlowCallerRef {
  parentFlowId: string;
  parentFlowName: string;
  callerNodeId: string;
  callerNodeName: string;
  /** Child version the step pins, or null when it follows latest committed. */
  versionPin: number | null;
  parentHasDraftChanges: boolean;
}

const RUN_FLOW_HANDLER = 'flow.run';

/**
 * Find the `flow.run` steps that start this flow, from the flow list's
 * definitions. A step addresses its child by id or by name, and may pin a
 * child version — the same pin semantics schedules and webhooks use.
 *
 * The listed definitions are each parent's draft, so a caller found here is
 * how that parent is wired *now*; `parentHasDraftChanges` says when that may
 * differ from what the parent has committed.
 */
export function findFlowCallers(
  flows: Flow[],
  flowId: string | undefined,
  flowName: string | undefined,
): FlowCallerRef[] {
  if (!flowId) return [];
  const callers: FlowCallerRef[] = [];

  for (const flow of flows) {
    if (flow.id === flowId || flow.deleted_at) continue;
    const nodes = flow.definition_json?.graph?.nodes;
    if (!Array.isArray(nodes)) continue;

    for (const node of nodes as Array<Record<string, unknown>>) {
      if (node?.handler !== RUN_FLOW_HANDLER) continue;
      const config = (node.config ?? {}) as Record<string, unknown>;
      const params = (node.params ?? {}) as Record<string, unknown>;
      const settings = { ...config, ...params };

      const childId = typeof settings.flow_id === 'string' ? settings.flow_id.trim() : '';
      const childName = typeof settings.flow_name === 'string' ? settings.flow_name.trim() : '';
      const matches = childId ? childId === flowId : !!childName && childName === flowName;
      if (!matches) continue;

      const nodeId = typeof node.id === 'string' ? node.id : '';
      if (!nodeId) continue;
      callers.push({
        parentFlowId: flow.id,
        parentFlowName: flow.name,
        callerNodeId: nodeId,
        callerNodeName: typeof node.name === 'string' && node.name ? node.name : nodeId,
        versionPin: typeof settings.version === 'number' ? settings.version : null,
        parentHasDraftChanges: !!flow.has_draft_changes,
      });
    }
  }

  return callers.sort(
    (a, b) =>
      a.parentFlowName.localeCompare(b.parentFlowName) ||
      a.callerNodeName.localeCompare(b.callerNodeName),
  );
}

/**
 * One card per parent flow. A parent that calls this flow from several steps
 * (one per outcome, say) would otherwise fill the column with copies of the
 * same name and push every other trigger into the overflow node.
 */
function callerEntries(callers: FlowCallerRef[]): TriggerEntry[] {
  const byParent = new Map<string, FlowCallerRef[]>();
  for (const caller of callers) {
    const group = byParent.get(caller.parentFlowId);
    if (group) group.push(caller);
    else byParent.set(caller.parentFlowId, [caller]);
  }

  return [...byParent.values()].map((group) => {
    const [first] = group;
    const steps: CallerStep[] = group.map((caller) => ({
      nodeId: caller.callerNodeId,
      name: caller.callerNodeName,
      versionPin: caller.versionPin,
    }));
    // The chip claims a pin for the card as a whole, so it shows only when
    // every step pins the same version; the panel lists each step's own pin.
    const pin = first.versionPin;
    const samePin = pin != null && steps.every((step) => step.versionPin === pin);
    return {
      id: callerTriggerId(first.parentFlowId),
      data: {
        kind: 'subflow',
        label: first.parentFlowName,
        sublabel:
          steps.length === 1
            ? `flow.run · ${first.callerNodeName}`
            : `${steps.length} flow.run steps`,
        active: true,
        shared: false,
        entityId: first.parentFlowId,
        callerSteps: steps,
        parentHasDraftChanges: first.parentHasDraftChanges,
        ...(samePin ? { versionLabel: `v${pin}` } : {}),
      },
    };
  });
}

export interface BuildTriggerProjectionOptions {
  flowId?: string;
  schedules: ScheduleListItem[];
  webhooks: WebhookEndpointListItem[];
  /** The flow's current committed version (null when never committed). */
  committedVersion: number | null;
  /** The version being viewed; editor/flow-detail pass committedVersion. */
  viewVersion: number | null;
  /** `flow.run` steps in other flows that start this one (see findFlowCallers). */
  callers?: FlowCallerRef[];
  /**
   * Whether the flow allows runs started by hand. Optional and defaulting to
   * true so a caller that has not loaded the flow yet renders today's card.
   */
  manualRunsEnabled?: boolean;
  /** Absolute canvas position of the flow's start node. */
  startPosition: { x: number; y: number };
  /** The start node's actual id in state (not assumed to be a constant). */
  startNodeId: string;
  selectedTriggerId: string | null;
}

export interface TriggerProjection {
  nodes: Node[];
  edges: Edge[];
  /** Flow triggers hidden because they are pinned to other versions. */
  hiddenPinnedCount: number;
}

export const EMPTY_TRIGGER_PROJECTION: TriggerProjection = {
  nodes: [],
  edges: [],
  hiddenPinnedCount: 0,
};

function manualEntry(manualRunsEnabled = true): TriggerEntry {
  return {
    id: MANUAL_TRIGGER_ID,
    data: {
      kind: 'manual',
      label: 'Manual',
      sublabel: manualRunsEnabled ? 'UI / API start' : 'Turned off for this flow',
      // Reads the flow's own switch, so a flow that refuses hand-started runs
      // shows the card muted with a dashed muted edge - exactly how a paused
      // schedule reads, which is the point: Manual is the fourth trigger and
      // now has the same on/off state the other three always had.
      active: manualRunsEnabled,
      shared: false,
      inactiveLabel: 'Off',
    },
  };
}

function scheduleEntry(schedule: ScheduleListItem): TriggerEntry {
  return {
    id: scheduleTriggerId(schedule.id),
    data: {
      kind: 'schedule',
      label: schedule.name,
      sublabel: scheduleSublabel(schedule),
      active: schedule.status === 'active',
      shared: schedule.shared ?? false,
      entityId: schedule.id,
      ...(schedule.flow_definition_version != null
        ? { versionLabel: `v${schedule.flow_definition_version}` }
        : {}),
    },
  };
}

function webhookEntry(webhook: WebhookEndpointListItem): TriggerEntry {
  return {
    id: webhookTriggerId(webhook.id),
    data: {
      kind: 'webhook',
      label: webhook.name,
      sublabel:
        webhook.auth_mode === 'bearer'
          ? 'Webhook · Bearer'
          : webhook.auth_mode === 'hmac_sha512'
            ? 'Webhook · HMAC-SHA512'
            : 'Webhook · HMAC',
      active: webhook.enabled,
      shared: webhook.shared ?? false,
      entityId: webhook.id,
      ...(webhook.flow_version != null ? { versionLabel: `v${webhook.flow_version}` } : {}),
    },
  };
}

interface CollectedTriggers {
  entries: TriggerEntry[];
  hiddenPinnedCount: number;
}

/** Flow triggers applicable to the given version, plus the hidden-pin count. */
function collectApplicableEntries(
  options: Pick<
    BuildTriggerProjectionOptions,
    'flowId' | 'schedules' | 'webhooks' | 'committedVersion' | 'viewVersion' | 'callers'
  >,
): CollectedTriggers {
  const { flowId, schedules, webhooks, committedVersion, viewVersion, callers = [] } = options;
  const entries: TriggerEntry[] = [];
  let hiddenPinnedCount = 0;
  if (!flowId) return { entries, hiddenPinnedCount };

  const flowSchedules = schedules
    .filter((schedule) => schedule.flow_id === flowId && !schedule.deleted_at)
    .sort((a, b) => a.name.localeCompare(b.name));
  const flowWebhooks = webhooks
    .filter((webhook) => webhook.flow_id === flowId && !webhook.deleted_at)
    .sort((a, b) => a.name.localeCompare(b.name));

  for (const schedule of flowSchedules) {
    if (triggerAppliesToVersion(schedule.flow_definition_version, viewVersion, committedVersion)) {
      entries.push(scheduleEntry(schedule));
    } else {
      hiddenPinnedCount += 1;
    }
  }
  for (const webhook of flowWebhooks) {
    if (triggerAppliesToVersion(webhook.flow_version, viewVersion, committedVersion)) {
      entries.push(webhookEntry(webhook));
    } else {
      hiddenPinnedCount += 1;
    }
  }
  // Parent flows whose flow.run step starts this one. A step's optional child
  // version pin scopes it exactly like a schedule's or webhook's pin, so each
  // step is filtered on its own before the steps are grouped by parent.
  const applicableCallers: FlowCallerRef[] = [];
  for (const caller of callers) {
    if (triggerAppliesToVersion(caller.versionPin, viewVersion, committedVersion)) {
      applicableCallers.push(caller);
    } else {
      hiddenPinnedCount += 1;
    }
  }
  entries.push(...callerEntries(applicableCallers));
  return { entries, hiddenPinnedCount };
}

function overflowEntry(entry: TriggerEntry): TriggerOverflowEntry {
  const { data } = entry;
  if (data.kind === 'subflow') {
    return {
      kind: 'subflow',
      id: data.entityId ?? entry.id,
      name: data.label,
      active: data.active,
      steps: (data.callerSteps ?? []).map((step) => step.name),
      parentHasDraftChanges: !!data.parentHasDraftChanges,
    };
  }
  return {
    kind: data.kind === 'webhook' ? 'webhook' : 'schedule',
    id: data.entityId ?? entry.id,
    name: data.label,
    active: data.active,
  };
}

const OVERFLOW_KIND_NOUNS: Record<TriggerOverflowEntry['kind'], [string, string]> = {
  schedule: ['schedule', 'schedules'],
  webhook: ['webhook', 'webhooks'],
  subflow: ['parent flow', 'parent flows'],
};

/** "12 parent flows · 2 schedules": what the overflow node holds, by kind. */
function overflowSummary(hidden: TriggerOverflowEntry[]): string {
  const counts = new Map<TriggerOverflowEntry['kind'], number>();
  for (const entry of hidden) counts.set(entry.kind, (counts.get(entry.kind) ?? 0) + 1);
  return [...counts.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([kind, count]) => `${count} ${OVERFLOW_KIND_NOUNS[kind][count === 1 ? 0 : 1]}`)
    .join(' · ');
}

/** Collapse the tail into one "+N more" overflow node; `keepId` never folds. */
function applyOverflow(entries: TriggerEntry[], keepId?: string): TriggerEntry[] {
  if (entries.length <= MAX_VISIBLE_TRIGGERS) return entries;
  let shown = entries.slice(0, MAX_VISIBLE_TRIGGERS - 1);
  let hidden = entries.slice(MAX_VISIBLE_TRIGGERS - 1);
  if (keepId && hidden.some((entry) => entry.id === keepId)) {
    const kept = hidden.find((entry) => entry.id === keepId) as TriggerEntry;
    hidden = hidden.filter((entry) => entry.id !== keepId);
    hidden.unshift(shown[shown.length - 1]);
    shown = [...shown.slice(0, -1), kept];
  }
  const overflow = hidden.map(overflowEntry);
  return [
    ...shown,
    {
      id: OVERFLOW_TRIGGER_ID,
      data: {
        kind: 'overflow',
        label: `+${hidden.length} more`,
        sublabel: overflowSummary(overflow),
        active: true,
        shared: false,
        overflow,
      },
    },
  ];
}

function entriesToProjection(
  visible: TriggerEntry[],
  options: Pick<
    BuildTriggerProjectionOptions,
    'startPosition' | 'startNodeId' | 'selectedTriggerId'
  >,
  hiddenPinnedCount: number,
): TriggerProjection {
  const { startPosition, startNodeId, selectedTriggerId } = options;
  const x = snap(startPosition.x - TRIGGER_NODE_X_OFFSET);
  // The column grows downward from the start node's row rather than centering
  // on it: a centered stack raises the graph's top edge as triggers are added,
  // pushing the topmost card under the editor's floating toolbar once the
  // canvas is fitted.
  const yStart = startPosition.y;

  const nodes: Node[] = visible.map((entry, index) => ({
    id: entry.id,
    type: 'triggerNode',
    position: { x, y: snap(yStart + index * TRIGGER_NODE_SPACING) },
    data: entry.data,
    width: TRIGGER_NODE_WIDTH,
    height: TRIGGER_NODE_HEIGHT,
    measured: { width: TRIGGER_NODE_WIDTH, height: TRIGGER_NODE_HEIGHT },
    draggable: false,
    connectable: false,
    deletable: false,
    selectable: true,
    selected: selectedTriggerId === entry.id,
    zIndex: 0,
  }));

  const edges: Edge[] = visible.map((entry) => ({
    id: `${TRIGGER_EDGE_PREFIX}${entry.id}`,
    source: entry.id,
    sourceHandle: 'trigger',
    target: startNodeId,
    targetHandle: 'trigger-in',
    type: 'projected',
    selectable: false,
    focusable: false,
    deletable: false,
    // Theme-aware strokes: the muted token keeps a backgrounded trigger quiet
    // in both themes, where a fixed light slate read as bright white on dark.
    style: entry.data.actual
      ? { stroke: 'var(--color-indigo-500, #6366f1)', strokeWidth: 2 }
      : entry.data.active && !entry.data.dimmed
        ? { strokeDasharray: '5 4', stroke: 'var(--color-indigo-400, #818cf8)', strokeWidth: 1.5 }
        : { strokeDasharray: '5 4', stroke: 'var(--muted-foreground)', strokeWidth: 1.5 },
  }));

  return { nodes, edges, hiddenPinnedCount };
}

/**
 * How many projected triggers other than Manual could actually start the flow.
 *
 * Not simply "every node that is not Manual": a paused schedule, a disabled
 * webhook, and a `flow.run` step that exists only in its parent's draft are all
 * projected, and none of them starts anything. The count answers "would turning
 * Manual off leave this flow unstartable", so each of those has to be excluded
 * or the warning never appears for the flow that needs it most.
 *
 * A caller whose parent has *any* uncommitted change is treated as not yet
 * effective. Whether that parent's own `flow.run` step is committed needs the
 * parent's committed definition, which only the caller panel loads; counting it
 * out here errs toward showing the confirmation, which is the harmless
 * direction.
 *
 * The overflow node stands for several collapsed triggers and is itself always
 * active, so its entries are counted rather than the node, by the same rules.
 */
export function countEffectiveTriggers(nodes: Node[]): number {
  let count = 0;
  for (const node of nodes) {
    if (node.id === MANUAL_TRIGGER_ID) continue;
    const data = node.data as TriggerNodeData;
    if (data.kind === 'overflow') {
      count += (data.overflow ?? []).filter(
        (entry) => entry.active && !(entry.kind === 'subflow' && entry.parentHasDraftChanges),
      ).length;
      continue;
    }
    if (!data.active) continue;
    if (data.kind === 'subflow' && data.parentHasDraftChanges) continue;
    count += 1;
  }
  return count;
}

/**
 * Build the projected trigger nodes for one flow plus their dashed edges into
 * the start node. Pure and deterministic so the caller can memoize on inputs.
 */
export function buildTriggerProjection(options: BuildTriggerProjectionOptions): TriggerProjection {
  const { entries, hiddenPinnedCount } = collectApplicableEntries(options);
  const visible = applyOverflow([manualEntry(options.manualRunsEnabled ?? true), ...entries]);
  return entriesToProjection(visible, options, hiddenPinnedCount);
}

/** One trigger as it stood when the run was created (runs.triggers_snapshot_json). */
export interface RunTriggerSnapshotEntry {
  kind: 'schedule' | 'webhook';
  id: string;
  name: string;
  active: boolean;
  version_pin: number | null;
  summary?: string | null;
}

export interface RunTriggersSnapshot {
  captured_at?: string;
  /** The flow's committed version at capture time; unpinned triggers follow it. */
  committed_version: number | null;
  triggers: RunTriggerSnapshotEntry[];
}

/** Read a run's trigger snapshot, tolerating the shape of older/unknown rows. */
export function parseTriggersSnapshot(raw: unknown): RunTriggersSnapshot | null {
  if (!raw || typeof raw !== 'object') return null;
  const value = raw as Record<string, unknown>;
  if (!Array.isArray(value.triggers)) return null;
  const triggers = (value.triggers as Array<Record<string, unknown>>).filter(
    (entry) =>
      (entry?.kind === 'schedule' || entry?.kind === 'webhook') &&
      typeof entry.id === 'string' &&
      typeof entry.name === 'string',
  ) as unknown as RunTriggerSnapshotEntry[];
  return {
    captured_at: typeof value.captured_at === 'string' ? value.captured_at : undefined,
    committed_version: typeof value.committed_version === 'number' ? value.committed_version : null,
    triggers,
  };
}

function snapshotEntry(entry: RunTriggerSnapshotEntry): TriggerEntry {
  return {
    id: entry.kind === 'schedule' ? scheduleTriggerId(entry.id) : webhookTriggerId(entry.id),
    data: {
      kind: entry.kind,
      label: entry.name,
      sublabel: entry.summary ?? undefined,
      active: entry.active,
      shared: false,
      entityId: entry.id,
      fromSnapshot: true,
      ...(entry.version_pin != null ? { versionLabel: `v${entry.version_pin}` } : {}),
    },
  };
}

/** Provenance of a run, as carried by the run read schema. */
export interface RunTriggerContext {
  flowId?: string | null;
  /** The definition version the run executed (null on legacy rows). */
  definitionVersion: number | null;
  scheduleId?: string | null;
  scheduleName?: string | null;
  webhookEndpointId?: string | null;
  webhookEndpointName?: string | null;
  createdBy?: string | null;
  parentRunId?: string | null;
  parentRunName?: string | null;
  parentFlowName?: string | null;
  /** Triggers recorded when the run was created, when the run carries them. */
  snapshot?: RunTriggersSnapshot | null;
}

export interface BuildRunTriggerProjectionOptions extends Omit<
  BuildTriggerProjectionOptions,
  'flowId' | 'viewVersion'
> {
  run: RunTriggerContext;
}

/**
 * Run-view variant: triggers applicable to the run's executed version, dimmed,
 * with the trigger that actually started the run highlighted. The actual
 * trigger always renders — synthesized from run provenance when its entity was
 * deleted or no longer applies to that version — and never folds into the
 * overflow node. When the executed version is unknown (legacy runs), only the
 * actual trigger is shown.
 */
export function buildRunTriggerProjection(
  options: BuildRunTriggerProjectionOptions,
): TriggerProjection {
  const { run, schedules, webhooks, committedVersion } = options;

  // Both entity branches accept a name without an id: schedule provenance is
  // stored columns whose id is SET NULL when the schedule goes, and treating
  // webhooks the same keeps a run from silently reading as a manual start.
  const actualKind: TriggerKind =
    run.webhookEndpointId || run.webhookEndpointName
      ? 'webhook'
      : run.scheduleId || run.scheduleName
        ? 'schedule'
        : run.parentRunId
          ? 'subflow'
          : 'manual';

  // Prefer the triggers recorded with the run: they are what could start it
  // at the time it ran. Runs from before the snapshot existed fall back to
  // live configuration, which is the best answer available for them.
  const collected = run.snapshot
    ? {
        entries: run.snapshot.triggers
          .filter((entry) =>
            triggerAppliesToVersion(
              entry.version_pin,
              run.definitionVersion,
              run.snapshot?.committed_version ?? null,
            ),
          )
          .map(snapshotEntry),
        hiddenPinnedCount: 0,
      }
    : run.definitionVersion != null
      ? collectApplicableEntries({
          flowId: run.flowId ?? undefined,
          schedules,
          webhooks,
          committedVersion,
          viewVersion: run.definitionVersion,
          // The run view answers "what started this run"; the actual parent
          // run already has its own node, so potential callers stay out.
          callers: [],
        })
      : { entries: [], hiddenPinnedCount: 0 };

  let entries: TriggerEntry[] = [
    manualEntry(options.manualRunsEnabled ?? true),
    ...collected.entries,
  ];
  for (const entry of entries) {
    entry.data.dimmed = true;
  }

  let actualId: string;
  if (actualKind === 'manual') {
    actualId = MANUAL_TRIGGER_ID;
    const manual = entries[0];
    manual.data.sublabel = run.createdBy ? `Started by ${run.createdBy}` : 'UI / API start';
    if (run.createdBy) manual.data.createdBy = run.createdBy;
  } else if (actualKind === 'subflow') {
    actualId = SUBFLOW_TRIGGER_ID;
    entries.unshift({
      id: SUBFLOW_TRIGGER_ID,
      data: {
        kind: 'subflow',
        label: run.parentFlowName ?? 'Parent flow',
        sublabel: run.parentRunName ?? 'Called by a parent run',
        active: true,
        shared: false,
        ...(run.parentRunId ? { parentRunId: run.parentRunId } : {}),
      },
    });
  } else if (actualKind === 'schedule') {
    actualId = scheduleTriggerId(run.scheduleId ?? 'unknown');
    if (!entries.some((entry) => entry.id === actualId)) {
      const schedule = run.scheduleId
        ? schedules.find((item) => item.id === run.scheduleId)
        : undefined;
      entries.splice(1, 0, {
        id: actualId,
        data: schedule
          ? scheduleEntry(schedule).data
          : {
              kind: 'schedule',
              label: run.scheduleName ?? 'Schedule',
              sublabel: 'Schedule',
              active: false,
              shared: false,
              missing: true,
              ...(run.scheduleId ? { entityId: run.scheduleId } : {}),
            },
      });
    }
  } else {
    actualId = webhookTriggerId(run.webhookEndpointId ?? 'unknown');
    if (!entries.some((entry) => entry.id === actualId)) {
      const webhook = run.webhookEndpointId
        ? webhooks.find((item) => item.id === run.webhookEndpointId)
        : undefined;
      entries.splice(1, 0, {
        id: actualId,
        data: webhook
          ? webhookEntry(webhook).data
          : {
              kind: 'webhook',
              label: run.webhookEndpointName ?? 'Webhook',
              sublabel: 'Webhook',
              active: false,
              shared: false,
              missing: true,
              ...(run.webhookEndpointId ? { entityId: run.webhookEndpointId } : {}),
            },
      });
    }
  }

  entries = entries.map((entry) =>
    entry.id === actualId
      ? { ...entry, data: { ...entry.data, actual: true, dimmed: false } }
      : entry,
  );

  const visible = applyOverflow(entries, actualId);
  return entriesToProjection(visible, options, collected.hiddenPinnedCount);
}
