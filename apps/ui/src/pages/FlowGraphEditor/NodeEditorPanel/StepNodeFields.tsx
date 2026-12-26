// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Step node editor: handler selection, schema-driven params, targeting,
 * execution affinity, timeout policy, and container file mounts.
 */
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { BookOpen, FolderOpen, Gauge, LayoutGrid, Puzzle, Shield, Tag } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import type { FlowGraphNodeData, StepNodeData, TargetRoleHint, ExecutionAffinity } from '../types';
import { StepTagsField } from './StepTagsField';
import { HandlerBrowserDialog } from './HandlerBrowserDialog';
import { openHelp } from '@/components/help/helpBus';
import { rememberRecentHandler } from '@/lib/recentHandlers';
import {
  dropLegacyKeys,
  ownTimeLimitStepTimeout,
  useHandlerTypeCatalog,
  type FieldSchema,
} from '../handlerTypes';
import { selectorsForTargeting, withStrandedTargetFields } from '../targetSelectors';
import {
  GraphSchemaField,
  isSchemaFieldVisible,
  storedSchemaFieldValue,
} from '../GraphSchemaField';
import { EgressPolicyEditor } from '@/components/flow/EgressPolicyEditor';
import { WorkerCombobox } from '@/components/WorkerCombobox';
import { useDeviceTransportOptions } from '@/hooks/useDeviceTransportOptions';
import { useAuth } from '@/auth';
import { getFlowNotificationDefaults } from '@/api/client';
import { ContainerStepFilesTab } from '../ContainerStepFilesTab';
import { NotificationTemplateFields } from './NotificationTemplateFields';
import { NodeIdOverrideField, NodeNameField, useAutoNodeIdState, type NodeSummary } from './shared';
import {
  EmptyValue,
  FieldLabel,
  ReadOnlyField,
  ReadOnlyList,
  ReadOnlySelectValue,
  useReadOnlyMode,
} from './readOnly';
import { TagList } from '@/components/TagBadge';
import {
  FieldFrame,
  FieldGroups,
  PanelSection,
  ProblemBar,
  SectionNav,
  fieldDomId,
  formatValue,
  isEmptyValue,
  sameValue,
  scrollToElement,
  sectionDomId,
  type FieldEdit,
  type SectionStatus,
} from './StepPanelSections';

// Labelled once so the editor's dropdown and the read-only badge agree.
const EXECUTION_AFFINITY_LABELS = [
  { value: 'inherit', label: 'Inherit flow default' },
  { value: 'distributed', label: 'Distributed (any worker)' },
  { value: 'shared', label: "Shared (run's pinned worker)" },
  { value: 'explicit', label: 'Explicit (named worker)' },
] as const;

// Select value for "no step override" (Radix Select forbids an empty value).
const TRANSPORT_FROM_DEVICE = '__device__';

// Why the transport list holds only the netmiko fallback, when it does.
const TRANSPORT_CATALOG_NOTES = {
  loading: 'Loading the installed transports…',
  error: 'Could not load the installed transports; only netmiko is offered.',
  empty: 'No transport plugins are listed; only netmiko is offered.',
} as const;

const CONTAINER_FILE_FIELD_KEYS = new Set([
  'working_dir',
  'mounted_files',
  'mounted_artifacts',
  'mounted_step_outputs',
  'artifacts_path',
  'new_artifacts_path',
  'attachments_path',
  'step_outputs_path',
  'shared_path',
]);

const PREDECESSOR_SCOPED_CONTAINER_FIELD_KEYS = new Set([
  'mounted_artifacts',
  'mounted_step_outputs',
]);
const EMPTY_STATE_PANEL_CLASS_NAME = [
  'rounded-md border border-dashed border-border bg-muted/20',
  'px-3 py-4 text-sm text-muted-foreground',
].join(' ');

// File and mount fields live in the Files tab for every container-backed
// handler: the tool handlers (tf.*, ansible.playbook) carry mounted_files too.
function isContainerFileField(containerBacked: boolean, fieldKey: string): boolean {
  return containerBacked && CONTAINER_FILE_FIELD_KEYS.has(fieldKey);
}

// Options that give a container host access. Only handlers whose schema
// carries one of them can conflict with an egress policy.
const CONTAINER_HOST_ACCESS_FIELD_KEYS = new Set([
  'network_mode',
  'attach_docker_socket',
  'privileged',
  'pid_mode',
  'extra_mounts',
  'network_disabled',
]);

// Egress params get the shared EgressPolicyEditor (same control as the flow
// settings panel) instead of generic schema widgets, so flow- and step-level
// policy editing look and validate identically. Every container-backed handler
// (container.run and the tool handlers built on its runner) carries them.
const CONTAINER_EGRESS_FIELD_KEYS = new Set(['egress_mode', 'egress_allow', 'egress_deny']);

function isContainerEgressField(containerBacked: boolean, fieldKey: string): boolean {
  return containerBacked && CONTAINER_EGRESS_FIELD_KEYS.has(fieldKey);
}

function paramStringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string')
    : [];
}

function paramString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

/** The step ids of a legacy mount_step_artifacts list. */
function legacyMountSteps(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const steps = value.flatMap((entry) =>
    entry && typeof entry === 'object' ? [paramString((entry as { step?: unknown }).step)] : [],
  );
  return [...new Set(steps.filter(Boolean))];
}

interface ArtifactSourceNodePreview extends NodeSummary {
  handler?: string;
  params?: Record<string, unknown>;
  target_selectors?: Array<Record<string, unknown>>;
}

function getGraphArray(definitionOverride: Record<string, unknown> | undefined, key: string) {
  const graph = definitionOverride?.graph;
  if (!graph || typeof graph !== 'object') return [];
  const value = (graph as Record<string, unknown>)[key];
  return Array.isArray(value) ? value : [];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function getPredecessorNodeIds(
  definitionOverride: Record<string, unknown> | undefined,
  nodeId: string,
): Set<string> {
  const edges = getGraphArray(definitionOverride, 'edges');
  const reverseEdges = new Map<string, string[]>();

  for (const edge of edges) {
    if (!edge || typeof edge !== 'object') continue;
    const record = edge as Record<string, unknown>;
    const edgeType = String(record.type ?? record.edge_type ?? 'execution').toLowerCase();
    if (edgeType.includes('termination')) continue;
    const source = typeof record.source === 'string' ? record.source : null;
    const target = typeof record.target === 'string' ? record.target : null;
    if (!source || !target) continue;
    reverseEdges.set(target, [...(reverseEdges.get(target) ?? []), source]);
  }

  const predecessors = new Set<string>();
  const stack = [...(reverseEdges.get(nodeId) ?? [])];
  while (stack.length > 0) {
    const current = stack.pop();
    if (!current || predecessors.has(current)) continue;
    predecessors.add(current);
    stack.push(...(reverseEdges.get(current) ?? []));
  }

  return predecessors;
}

function buildStepPolicyWithTimeoutOverride(
  policy: StepNodeData['policy'],
  timeoutSeconds: number | undefined,
): StepNodeData['policy'] | undefined {
  const hasCustomNonTimeoutFields =
    (policy?.retries ?? 0) !== 0 ||
    (policy?.on_failure ?? 'FAIL_RUN') !== 'FAIL_RUN' ||
    (policy?.evidence_required ?? true) !== true ||
    (policy?.required_artifacts?.length ?? 0) > 0;

  if (
    (timeoutSeconds === undefined || Number.isNaN(timeoutSeconds)) &&
    !hasCustomNonTimeoutFields
  ) {
    return undefined;
  }

  return {
    ...(timeoutSeconds !== undefined && !Number.isNaN(timeoutSeconds)
      ? { timeout_sec: timeoutSeconds }
      : {}),
    retries: policy?.retries ?? 0,
    on_failure: policy?.on_failure ?? 'FAIL_RUN',
    evidence_required: policy?.evidence_required ?? true,
    ...((policy?.required_artifacts?.length ?? 0) > 0
      ? { required_artifacts: policy?.required_artifacts }
      : {}),
  };
}

// Step node specific fields
export function StepNodeFields({
  nodeId,
  data,
  onUpdate,
  stepNodes,
  allNodeIds,
  flowId,
  flowExecutionAffinity,
  flowStepTimeoutSeconds,
  flowTargetRoles,
  definitionOverride,
  onRenameNode,
  savedData,
}: {
  nodeId: string;
  data: StepNodeData;
  /** The step as last saved, for the edited marks; absent for a step not saved yet. */
  savedData?: StepNodeData;
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  stepNodes: NodeSummary[];
  allNodeIds: string[];
  flowId?: string;
  flowExecutionAffinity: ExecutionAffinity;
  flowStepTimeoutSeconds?: number;
  flowTargetRoles: TargetRoleHint[];
  definitionOverride?: Record<string, unknown>;
  onRenameNode: (nodeId: string, newNodeId: string, updates?: Partial<FlowGraphNodeData>) => void;
}) {
  const readOnlyMode = useReadOnlyMode();
  // Which cards are open. Only the handler's is at first; the rest show a
  // one-line summary until opened.
  const [openSections, setOpenSections] = useState<Set<string>>(() => new Set(['handler']));
  // A step without a handler cannot do anything yet, so its editor opens
  // straight into the handler browser (a newly added step lands here). The
  // panel is reused when the editor moves to another step, so this is
  // decided per step, not per mount.
  const [handlerOpen, setHandlerOpen] = useState(false);
  const [handlerPromptedFor, setHandlerPromptedFor] = useState<string | null>(null);
  if (handlerPromptedFor !== nodeId) {
    setHandlerPromptedFor(nodeId);
    setHandlerOpen(!readOnlyMode && !data.handler);
    // A new step (no handler yet) or one with no name shows its Step card,
    // where the name goes.
    if (!data.handler || !data.name?.trim()) {
      setOpenSections((current) => new Set([...current, 'step']));
    }
  }
  // Naming a step can change its automatic ID; that is the same step, so
  // carry the prompt over instead of opening the browser again.
  const renameNode = useCallback(
    (fromId: string, toId: string, updates?: Partial<FlowGraphNodeData>) => {
      setHandlerPromptedFor(toId);
      onRenameNode(fromId, toId, updates);
    },
    [onRenameNode],
  );
  const { hasRole } = useAuth();
  const isAdmin = hasRole('admin');
  const readOnly = readOnlyMode;

  const isFieldVisible = useCallback(
    (field: { adminOnly?: boolean }) => isAdmin || !field.adminOnly,
    [isAdmin],
  );

  const predecessorNodeIds = useMemo(
    () => (definitionOverride ? getPredecessorNodeIds(definitionOverride, nodeId) : null),
    [definitionOverride, nodeId],
  );

  const stepNodesForField = useCallback(
    (fieldKey: string) => {
      if (!PREDECESSOR_SCOPED_CONTAINER_FIELD_KEYS.has(fieldKey) || predecessorNodeIds === null) {
        return stepNodes;
      }
      return stepNodes.filter((n) => predecessorNodeIds.has(n.id));
    },
    [predecessorNodeIds, stepNodes],
  );

  const artifactSourceNodeSummaries = useMemo(
    () => stepNodesForField('mounted_artifacts'),
    [stepNodesForField],
  );
  const artifactSourceNodes = useMemo<ArtifactSourceNodePreview[]>(() => {
    if (artifactSourceNodeSummaries.length === 0) {
      return [];
    }

    const sourceIds = new Set(artifactSourceNodeSummaries.map((node) => node.id));
    const detailedById = new Map<string, ArtifactSourceNodePreview>();

    for (const entry of getGraphArray(definitionOverride, 'nodes')) {
      if (!isRecord(entry)) {
        continue;
      }

      const id = typeof entry.id === 'string' ? entry.id : null;
      if (!id || !sourceIds.has(id)) {
        continue;
      }

      const type = typeof entry.type === 'string' ? entry.type : 'step';
      const name = typeof entry.name === 'string' && entry.name.trim() ? entry.name : id;

      detailedById.set(id, {
        id,
        name,
        type,
        handler: typeof entry.handler === 'string' ? entry.handler : undefined,
        params: isRecord(entry.params) ? entry.params : undefined,
        target_selectors: Array.isArray(entry.target_selectors)
          ? entry.target_selectors.filter(isRecord)
          : undefined,
      });
    }

    return artifactSourceNodeSummaries.map((node) => detailedById.get(node.id) ?? node);
  }, [artifactSourceNodeSummaries, definitionOverride]);
  const {
    autoNodeIdPreview,
    nodeIdOverrideDraft,
    setNodeIdOverrideDraft,
    commitNodeIdOverride,
    resetNodeIdOverrideDraft,
    autoRenameForName,
  } = useAutoNodeIdState({
    nodeId,
    nodeType: 'step',
    name: data.name,
    allNodeIds,
    onRenameNode: renameNode,
  });

  // Handler catalog served by GET /flows/step-handler-types
  const {
    catalog: handlerCatalog,
    isError: handlerCatalogError,
    isLoading: handlerCatalogLoading,
  } = useHandlerTypeCatalog();

  // Get the handler schema for the current handler, plus a way to remove any
  // targets the step carries that its handler does not take (saving refuses them).
  const handlerSchema = useMemo(() => {
    if (!data.handler) return null;
    const schema = handlerCatalog.getHandlerSchema(data.handler);
    return schema ? withStrandedTargetFields(schema, data.target_selectors) : null;
  }, [data.handler, data.target_selectors, handlerCatalog]);

  // The params every write starts from. data.params is this render's copy and
  // goes stale after the first write, so a second write in the same event (or
  // the same round of effects) would undo the first. Each write moves this ref
  // on at once; the layout effect resets it to the committed params before any
  // event handler or passive effect runs.
  const latestParamsRef = useRef(data.params);
  useLayoutEffect(() => {
    latestParamsRef.current = data.params;
  });

  const writeParams = useCallback(
    (next: Record<string, unknown>, other?: Partial<StepNodeData>) => {
      const params = Object.keys(next).length > 0 ? next : undefined;
      latestParamsRef.current = params;
      onUpdate(nodeId, { ...other, params });
    },
    [nodeId, onUpdate],
  );

  // Handle handler selection - also populate default params from schema
  const handleHandlerChange = useCallback(
    (handler: string) => {
      // Get the schema for the new handler to populate defaults
      const schema = handlerCatalog.getHandlerSchema(handler);
      const defaultParams: Record<string, unknown> = {};

      if (schema) {
        for (const field of schema.fields) {
          if (field.defaultValue !== undefined) {
            defaultParams[field.key] = field.defaultValue;
          }
        }
      }

      const allowedParamKeys = new Set(schema?.fields.map((field) => field.key) ?? []);
      const preservedParams = Object.fromEntries(
        Object.entries(latestParamsRef.current ?? {}).filter(([key]) => allowedParamKeys.has(key)),
      );
      const mergedParams = { ...defaultParams, ...preservedParams };

      writeParams(mergedParams, {
        handler,
        // Keep only the targets the new handler takes: the editor would hide
        // the rest, and saving refuses them. An unknown handler keeps them all.
        ...(schema
          ? {
              target_selectors: selectorsForTargeting(data.target_selectors, schema.targeting),
            }
          : {}),
      });
      rememberRecentHandler(handler);
      setHandlerOpen(false);
    },
    [data.target_selectors, writeParams, handlerCatalog],
  );

  // Handle params change from schema fields
  const handleParamChange = useCallback(
    (fieldName: string, value: unknown) => {
      const newParams = { ...latestParamsRef.current, [fieldName]: value };
      if (fieldName === 'mounted_artifacts' || fieldName === 'artifacts_path') {
        delete newParams.mount_step_artifacts;
      }
      // A renamed setting keeps only its current name once edited.
      dropLegacyKeys(newParams, handlerSchema?.fields, [fieldName]);
      // Remove undefined/null values
      if (value === undefined || value === null || value === '') {
        delete newParams[fieldName];
      }
      writeParams(newParams);
    },
    [handlerSchema, writeParams],
  );

  const handleStepDataChange = useCallback(
    (updates: Partial<StepNodeData>) => {
      if ('params' in updates) {
        latestParamsRef.current = updates.params;
      }
      onUpdate(nodeId, updates);
    },
    [nodeId, onUpdate],
  );

  // flow.notify renders its title/body via the notification template editor
  // (default prefilled + override + reset); fetch the backend defaults for that.
  const isNotificationHandler = data.handler === 'flow.notify';
  const {
    data: notifDefaults,
    isLoading: notifDefaultsLoading,
    isError: notifDefaultsError,
  } = useQuery({
    queryKey: ['flow-notification-defaults'],
    queryFn: getFlowNotificationDefaults,
    staleTime: Number.POSITIVE_INFINITY,
    enabled: isNotificationHandler && !readOnly,
  });
  const defaultNotifTitle = notifDefaults?.notification_templates?.title ?? '';
  const defaultNotifBody = notifDefaults?.notification_templates?.body ?? '';

  const handleNotificationTemplateChange = useCallback(
    (field: 'title' | 'body', value: string) => {
      const key = field === 'title' ? 'title' : 'message';
      const defaultValue = field === 'title' ? defaultNotifTitle : defaultNotifBody;
      // Pass '' to clear the override when the value matches the default or is empty.
      handleParamChange(key, !value || value === defaultValue ? '' : value);
    },
    [handleParamChange, defaultNotifTitle, defaultNotifBody],
  );

  const handleStepNameChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const nextName = e.target.value;
      onUpdate(nodeId, { name: nextName });

      autoRenameForName(nextName);
    },
    [autoRenameForName, nodeId, onUpdate],
  );

  // Handle targeting change from schema fields (writes to target_selectors)
  const handleTargetingChange = useCallback(
    (selectors: Array<Record<string, unknown>>) => {
      onUpdate(nodeId, {
        target_selectors: selectors.length > 0 ? selectors : undefined,
      });
    },
    [nodeId, onUpdate],
  );

  // Get selected handler display label
  const selectedHandler = useMemo(
    () => handlerCatalog.availableHandlers.find((h) => h.value === data.handler),
    [data.handler, handlerCatalog],
  );
  const selectedHandlerLabel = selectedHandler
    ? selectedHandler.label
    : data.handler || 'Choose a handler…';
  // Handlers the flow's other steps run, for the browser's "Used in this flow".
  const usedInFlow = useMemo(
    () =>
      stepNodes
        .filter((node) => node.id !== nodeId && node.handler)
        .map((node) => node.handler as string),
    [stepNodes, nodeId],
  );

  const visibleHandlerFields = useMemo(
    () => handlerSchema?.fields.filter(isFieldVisible) ?? [],
    [handlerSchema, isFieldVisible],
  );
  const containerBacked =
    handlerSchema?.containerBacked === true || data.handler === 'container.run';

  // Render the shared egress editor only when the handler schema actually
  // carries the egress params (an older plugin wheel may not).
  const hasEgressFields = useMemo(
    () => visibleHandlerFields.some((field) => isContainerEgressField(containerBacked, field.key)),
    [containerBacked, visibleHandlerFields],
  );
  const hasHostAccessFields = useMemo(
    () =>
      (handlerSchema?.fields ?? []).some((field) =>
        CONTAINER_HOST_ACCESS_FIELD_KEYS.has(field.key),
      ),
    [handlerSchema],
  );

  // Multi-key param patch in one update: a mode switch also clears rule lists.
  // Empty values delete their key, matching the single-key handler's semantics
  // (schema defaults cover absent keys).
  const handleParamsPatch = useCallback(
    (patch: Record<string, unknown>) => {
      const newParams = { ...latestParamsRef.current } as Record<string, unknown>;
      dropLegacyKeys(newParams, handlerSchema?.fields, Object.keys(patch));
      for (const [key, value] of Object.entries(patch)) {
        if (
          value === undefined ||
          value === null ||
          value === '' ||
          (Array.isArray(value) && value.length === 0)
        ) {
          delete newParams[key];
        } else {
          newParams[key] = value;
        }
      }
      writeParams(newParams);
    },
    [handlerSchema, writeParams],
  );

  const fileTabFields = useMemo(
    () => visibleHandlerFields.filter((field) => isContainerFileField(containerBacked, field.key)),
    [containerBacked, visibleHandlerFields],
  );

  const renderSchemaFields = (fields: typeof visibleHandlerFields) =>
    fields.map((field) => (
      <GraphSchemaField
        key={field.key}
        field={field}
        data={data}
        bag="params"
        onChange={handleParamChange}
        onPatch={handleParamsPatch}
        onNodeChange={handleStepDataChange}
        allFields={handlerSchema?.fields ?? []}
        stepNodes={stepNodesForField(field.key)}
        flowId={flowId}
        nodeId={nodeId}
        flowTargetRoles={flowTargetRoles}
        onTargetingChange={handleTargetingChange}
        definitionOverride={definitionOverride}
      />
    ));

  const renderHandlerSelector = () => {
    if (readOnly) {
      return (
        <ReadOnlyField label="Handler">
          {data.handler ? (
            <div className="space-y-0.5">
              <p>{selectedHandlerLabel}</p>
              <code className="break-all rounded bg-muted px-1 py-0.5 font-mono text-xs">
                {data.handler}
              </code>
            </div>
          ) : (
            <EmptyValue />
          )}
        </ReadOnlyField>
      );
    }

    return (
      <div className="space-y-1.5">
        <Label id="step-handler-label" htmlFor="step-handler">
          Handler <span className="text-destructive">*</span>
        </Label>
        <Button
          id="step-handler"
          type="button"
          variant="outline"
          aria-haspopup="dialog"
          aria-expanded={handlerOpen}
          aria-labelledby="step-handler-label step-handler"
          className="w-full justify-between font-normal"
          onClick={() => setHandlerOpen(true)}
        >
          <span className="truncate">{selectedHandlerLabel}</span>
          <LayoutGrid className="ml-2 h-4 w-4 shrink-0 opacity-50" aria-hidden />
        </Button>
        {selectedHandler?.description && (
          <p className="text-xs text-muted-foreground">{selectedHandler.description}</p>
        )}
        {data.handler && handlerCatalog.docsAvailable.has(data.handler) && (
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto gap-1 p-0 text-xs"
            onClick={() => data.handler && openHelp({ handlerId: data.handler })}
          >
            <BookOpen className="h-3.5 w-3.5" aria-hidden />
            Handler documentation
          </Button>
        )}
      </div>
    );
  };

  // The full filesystem view (upstream artifact and step-output mounts) is
  // container.run's; the tool handlers mount none of those, so their Files
  // card shows the attachment picker and a layout note instead.
  const hasContainerFilesystem = data.handler === 'container.run';
  const { ids: transportIds, status: transportCatalogStatus } = useDeviceTransportOptions(
    data.transport,
  );
  const transportSelectOptions = useMemo(
    () => [
      { value: TRANSPORT_FROM_DEVICE, label: "Use each device's transport" },
      ...transportIds.map((id) => ({ value: id, label: id })),
    ],
    [transportIds],
  );
  const hasSharedWorkspace =
    (data.execution_affinity ?? flowExecutionAffinity) === 'shared' ||
    (data.execution_affinity ?? flowExecutionAffinity) === 'explicit';
  const inheritedTimeoutLabel =
    flowStepTimeoutSeconds != null
      ? `Inherits the flow default (${flowStepTimeoutSeconds}s)`
      : 'Inherits the flow default';
  const handlerDefaultTimeout = handlerSchema?.defaultTimeoutSeconds;
  const stepTimeoutHelperText =
    flowStepTimeoutSeconds != null
      ? `Leave empty to inherit the flow default (${flowStepTimeoutSeconds}s).`
      : handlerDefaultTimeout != null
        ? `Leave empty to use the flow default. When the flow default is empty, this handler's default applies (${handlerDefaultTimeout}s).`
        : 'Leave empty to use the flow default. When the flow default is empty, built-in handler defaults apply.';
  // The worker raises the step timeout to the handler's own time limit plus a
  // margin, so a shorter override or flow default does not cut the step short.
  const ownTimeLimitTimeout = ownTimeLimitStepTimeout(handlerSchema, data.params, data.config);
  const ownTimeLimitNote =
    ownTimeLimitTimeout != null && handlerSchema?.runTimeout
      ? `This step's own time limit (${handlerSchema.runTimeout.field}) gives it at least ${ownTimeLimitTimeout}s.`
      : null;

  // ---- Field state: set, required and empty, edited since the last save ----
  // Targeting fields write target_selectors, not params: they can be required
  // and empty, but carry no set or edited mark of their own.
  const allHandlerFields = handlerSchema?.fields ?? [];
  // Edited marks compare with the last save, and only while the step runs the
  // handler it was saved with: a new handler makes every field new.
  const baseline = !readOnly && savedData && savedData.handler === data.handler ? savedData : null;
  const isFieldShown = (field: FieldSchema) =>
    isSchemaFieldVisible(data, 'params', field, allHandlerFields);
  // Most fields keep one value in params. A few do not: the evidence-output
  // control writes two params, the attachment picker writes the node's
  // mounted_files, and artifact mounts may still sit in a legacy list. For
  // the mount pickers an empty list means "none" and no value means the
  // default, so those two must not be read as the same.
  const keepsEmptyList = (field: FieldSchema) =>
    field.type === 'mounted-artifacts' ||
    field.type === 'mounted-step-outputs' ||
    field.type === 'mounted-files';
  const fieldParamKeys = (field: FieldSchema): string[] =>
    field.type === 'evidence-output-select'
      ? ['target_role', 'command']
      : [
          field.key,
          ...(field.legacyKeys ?? []),
          ...(field.key === 'mounted_artifacts' ? ['mount_step_artifacts'] : []),
        ];
  // Everything a field stores, as the save writes it; null means no value.
  const fieldSnapshot = (source: StepNodeData, field: FieldSchema) =>
    field.type === 'mounted-files'
      ? { mounted_files: source.mounted_files ?? undefined }
      : Object.fromEntries(fieldParamKeys(field).map((key) => [key, source.params?.[key]]));
  // The value a person sees, for empty, set and "was …".
  const fieldValue = (source: StepNodeData, field: FieldSchema): unknown => {
    if (field.type === 'mounted-files') return source.mounted_files ?? undefined;
    if (field.type === 'evidence-output-select') {
      const target = paramString(source.params?.target_role);
      const command = paramString(source.params?.command);
      return target || command ? `${target || '—'} / ${command || '—'}` : undefined;
    }
    const value = storedSchemaFieldValue(source, 'params', field);
    if (field.key === 'mounted_artifacts' && value === undefined) {
      const legacy = legacyMountSteps(source.params?.mount_step_artifacts);
      return legacy.length > 0 ? legacy : undefined;
    }
    return value;
  };
  const sameField = (field: FieldSchema, a: StepNodeData, b: StepNodeData) =>
    keepsEmptyList(field) || field.type === 'evidence-output-select'
      ? JSON.stringify(fieldSnapshot(a, field)) === JSON.stringify(fieldSnapshot(b, field))
      : sameValue(fieldValue(a, field), fieldValue(b, field));
  const isFieldMissing = (field: FieldSchema) => {
    if (readOnly || !field.required || !isFieldShown(field)) return false;
    if (field.special) return isEmptyValue(data.target_selectors);
    // The evidence output needs both its target and its command.
    if (field.type === 'evidence-output-select') {
      return !paramString(data.params?.target_role) || !paramString(data.params?.command);
    }
    return isEmptyValue(fieldValue(data, field));
  };
  const isFieldSet = (field: FieldSchema) => {
    if (field.special) return false;
    const value = fieldValue(data, field);
    if (keepsEmptyList(field)) return value !== undefined;
    return !isEmptyValue(value) && !sameValue(value, field.defaultValue);
  };
  // Put back exactly what the last save held for this field.
  const restoreSaved = (field: FieldSchema, saved: StepNodeData) => {
    if (field.type === 'mounted-files') {
      onUpdate(nodeId, { mounted_files: saved.mounted_files ?? null });
      return;
    }
    const next = { ...latestParamsRef.current } as Record<string, unknown>;
    for (const key of fieldParamKeys(field)) {
      if (saved.params?.[key] === undefined) delete next[key];
      else next[key] = saved.params[key];
    }
    writeParams(next);
  };
  const resetField = (field: FieldSchema) => {
    if (field.type === 'mounted-files') onUpdate(nodeId, { mounted_files: null });
    else
      handleParamsPatch(Object.fromEntries(fieldParamKeys(field).map((key) => [key, undefined])));
  };
  const fieldEdit = (field: FieldSchema): FieldEdit | undefined => {
    if (!baseline || field.special) return undefined;
    if (sameField(field, data, baseline)) return undefined;
    const saved = fieldValue(baseline, field);
    return {
      was:
        keepsEmptyList(field) && saved === undefined
          ? 'the default'
          : Array.isArray(saved) && saved.length === 0
            ? 'none'
            : formatValue(saved),
      onUndo: () => restoreSaved(field, baseline),
    };
  };
  const countFields = (fields: FieldSchema[]): SectionStatus => {
    const shown = fields.filter(isFieldShown);
    return {
      missing: shown.filter(isFieldMissing).length,
      set: shown.filter(isFieldSet).length,
      edited: shown.filter((field) => fieldEdit(field) !== undefined).length,
    };
  };

  // One handler field in its frame. Its help moves behind the frame's Help
  // link, and a handler's x_empty_text replaces an example placeholder, which
  // then moves into the help.
  const renderFramedField = (field: FieldSchema) => {
    if (!isFieldShown(field)) return null;
    if (readOnly) return renderSchemaFields([field]);
    const example =
      field.emptyText && field.placeholder ? `Example: ${field.placeholder}` : undefined;
    // A target field's text is a note about the step's targets, not help:
    // it stays in view.
    const help = field.special
      ? undefined
      : [field.helperText, example].filter(Boolean).join(' ') || undefined;
    const shownField: FieldSchema = {
      ...field,
      helperText: field.special ? field.helperText : undefined,
      placeholder: field.emptyText ?? field.placeholder,
    };
    return (
      <FieldFrame
        key={field.key}
        id={field.key}
        helpText={help}
        missing={isFieldMissing(field)}
        edited={fieldEdit(field)}
        onReset={isFieldSet(field) ? () => resetField(field) : undefined}
      >
        {renderSchemaFields([shownField])}
      </FieldFrame>
    );
  };

  // Fields under their x_group titles in schema order; rarely used ones fold
  // under "More options". With no groups at all, the fields need no title.
  const renderFieldGroups = (fields: FieldSchema[]) => {
    const shown = fields.filter(isFieldShown);
    // Targets decide what the step acts on: never folded away.
    const main = shown.filter((field) => !field.advanced || field.special);
    const more = shown.filter((field) => field.advanced && !field.special);
    const anyGroup = main.some((field) => field.group);
    const byGroup = new Map<string, FieldSchema[]>();
    for (const field of main) {
      const title = field.group ?? (anyGroup ? 'Settings' : '');
      byGroup.set(title, [...(byGroup.get(title) ?? []), field]);
    }
    const counts = (list: FieldSchema[]) => countFields(list);
    return (
      <FieldGroups
        groups={[...byGroup.entries()].map(([title, list]) => ({
          title: title || undefined,
          set: counts(list).set ?? 0,
          edited: counts(list).edited ?? 0,
          items: list.map(renderFramedField),
        }))}
        more={{
          count: more.length,
          set: more.filter(isFieldSet).length,
          // A read-only view hides nothing; an empty required field is never folded away.
          forceOpen: readOnly || more.some(isFieldMissing),
          items: more.map(renderFramedField),
        }}
      />
    );
  };

  const handlerSettingsFields = visibleHandlerFields.filter(
    (field) =>
      !isContainerFileField(containerBacked, field.key) &&
      !isContainerEgressField(containerBacked, field.key),
  );
  const egressFields = visibleHandlerFields.filter((field) =>
    isContainerEgressField(containerBacked, field.key),
  );

  // ---- Section state ----
  const handlerStatus: SectionStatus = {
    ...countFields(handlerSettingsFields),
    missing: countFields(handlerSettingsFields).missing! + (data.handler || readOnly ? 0 : 1),
  };
  const filesStatus = countFields(fileTabFields);
  const egressMode = typeof data.params?.egress_mode === 'string' ? data.params.egress_mode : '';
  const egressRuleCount =
    paramStringList(data.params?.egress_allow).length +
    paramStringList(data.params?.egress_deny).length;
  const networkStatus: SectionStatus = {
    set: egressMode || egressRuleCount ? 1 : 0,
    edited: egressFields.some((field) => fieldEdit(field) !== undefined) ? 1 : 0,
  };

  const savedTimeout = baseline?.policy?.timeout_sec ?? undefined;
  const timeoutEdit: FieldEdit | undefined =
    baseline && !sameValue(data.policy?.timeout_sec, savedTimeout)
      ? {
          was: formatValue(savedTimeout),
          onUndo: () =>
            onUpdate(nodeId, {
              policy: buildStepPolicyWithTimeoutOverride(data.policy, savedTimeout),
            }),
        }
      : undefined;
  const triggerLimitEdit: FieldEdit | undefined =
    baseline && !sameValue(data.trigger_limit, baseline.trigger_limit)
      ? {
          was: formatValue(baseline.trigger_limit),
          onUndo: () => onUpdate(nodeId, { trigger_limit: baseline.trigger_limit }),
        }
      : undefined;
  const transportEdit: FieldEdit | undefined =
    baseline && !sameValue(data.transport, baseline.transport)
      ? {
          was: formatValue(baseline.transport),
          onUndo: () => onUpdate(nodeId, { transport: baseline.transport }),
        }
      : undefined;
  const affinityEdit: FieldEdit | undefined =
    baseline &&
    (!sameValue(data.execution_affinity, baseline.execution_affinity) ||
      !sameValue(data.execution_worker, baseline.execution_worker))
      ? {
          was: [baseline.execution_affinity ?? 'from the flow', baseline.execution_worker]
            .filter(Boolean)
            .join(' · '),
          onUndo: () =>
            onUpdate(nodeId, {
              execution_affinity: baseline.execution_affinity,
              execution_worker: baseline.execution_worker,
            }),
        }
      : undefined;
  const executionStatus: SectionStatus = {
    set:
      (data.policy?.timeout_sec != null ? 1 : 0) +
      (data.trigger_limit != null ? 1 : 0) +
      (data.transport ? 1 : 0) +
      (data.execution_affinity ? 1 : 0),
    edited: [timeoutEdit, triggerLimitEdit, transportEdit, affinityEdit].filter(Boolean).length,
  };
  const nameMissing = !readOnly && !data.name?.trim();
  const tagCount = Object.keys(data.tags ?? {}).length;

  // The inherit option says what the step gets from the flow.
  const flowAffinityLabel =
    EXECUTION_AFFINITY_LABELS.find((option) => option.value === flowExecutionAffinity)?.label ??
    flowExecutionAffinity;
  const affinityOptions = EXECUTION_AFFINITY_LABELS.map((option) =>
    option.value === 'inherit'
      ? { ...option, label: `From the flow: ${flowAffinityLabel}` }
      : option,
  );
  // The worker never gives the step less than the handler's own limit, so a
  // shorter timeout reads with the floor that applies.
  const withFloor = (seconds: number) =>
    ownTimeLimitTimeout != null && ownTimeLimitTimeout > seconds
      ? `${seconds}s, raised to ${ownTimeLimitTimeout}s by the handler's own limit`
      : `${seconds}s`;
  // What an empty timeout box means, most specific source first.
  const timeoutEmptyText =
    flowStepTimeoutSeconds != null
      ? `From the flow: ${withFloor(flowStepTimeoutSeconds)}`
      : handlerDefaultTimeout != null
        ? `Handler default: ${withFloor(handlerDefaultTimeout)}`
        : ownTimeLimitTimeout != null
          ? `At least ${ownTimeLimitTimeout}s (the handler's own limit)`
          : 'Platform default';

  const sections = [
    { id: 'handler', label: 'Handler', status: handlerStatus },
    ...(containerBacked ? [{ id: 'files', label: 'Files', status: filesStatus }] : []),
    ...(hasEgressFields ? [{ id: 'network', label: 'Network', status: networkStatus }] : []),
    { id: 'execution', label: 'Execution', status: executionStatus },
    { id: 'step', label: 'Step', status: { missing: nameMissing ? 1 : 0 } },
  ];
  const isSectionOpen = (id: string) => readOnly || openSections.has(id);
  const setSectionOpen = (id: string, open: boolean) =>
    setOpenSections((current) => {
      const next = new Set(current);
      if (open) next.add(id);
      else next.delete(id);
      return next;
    });
  const jumpTo = (sectionId: string, domId = sectionDomId(sectionId), focus = false) => {
    setSectionOpen(sectionId, true);
    scrollToElement(domId, focus);
  };

  // Empty required fields in panel order: the bar names the first one.
  const problems = [
    ...(!readOnly && !data.handler
      ? [{ section: 'handler', domId: fieldDomId('handler'), label: 'Handler' }]
      : []),
    ...handlerSettingsFields
      .filter(isFieldMissing)
      .map((field) => ({ section: 'handler', domId: fieldDomId(field.key), label: field.label })),
    ...fileTabFields
      .filter(isFieldMissing)
      .map((field) => ({ section: 'files', domId: fieldDomId(field.key), label: field.label })),
    ...(nameMissing ? [{ section: 'step', domId: fieldDomId('name'), label: 'Name' }] : []),
  ];
  const firstProblem = problems[0];

  const execSummary = [
    data.policy?.timeout_sec != null
      ? `Timeout ${withFloor(data.policy.timeout_sec)}`
      : `Timeout: ${timeoutEmptyText}`,
    data.trigger_limit === 0
      ? 'Runs every time'
      : data.trigger_limit != null && data.trigger_limit > 1
        ? `Runs up to ${data.trigger_limit}×`
        : 'Runs once',
    data.execution_affinity
      ? (EXECUTION_AFFINITY_LABELS.find((option) => option.value === data.execution_affinity)
          ?.label ?? data.execution_affinity)
      : `Worker from the flow`,
  ].join(' · ');

  const notificationBlock = isNotificationHandler && (
    <div className="space-y-3 border-t pt-3">
      <FieldLabel className="text-[13px] font-semibold">Notification template</FieldLabel>
      {!readOnly && (
        <p className="text-xs text-muted-foreground">
          Override the default title/body. Variables: run.*, event, ui_base_url, target_lines,
          preceding step outputs (steps[&apos;node&apos;].summary), plus vars / secret().
        </p>
      )}
      {!readOnly && notifDefaultsError && (
        <p className="text-xs text-destructive">
          Failed to load default notification templates. Please retry.
        </p>
      )}
      <NotificationTemplateFields
        idPrefix={`notify-${nodeId}`}
        titleLabel="Title"
        bodyLabel="Message"
        defaultTitle={defaultNotifTitle}
        defaultBody={defaultNotifBody}
        defaultsLoading={notifDefaultsLoading || notifDefaultsError}
        titleOverride={data.params?.title as string | undefined}
        bodyOverride={data.params?.message as string | undefined}
        pickerContext="notification_step"
        flowId={flowId}
        nodeId={nodeId}
        definitionOverride={definitionOverride}
        bodyRows={8}
        onChange={handleNotificationTemplateChange}
      />
    </div>
  );

  const handlerContent = handlerSchema ? (
    <>
      {handlerSettingsFields.some(isFieldShown)
        ? renderFieldGroups(handlerSettingsFields)
        : !isNotificationHandler && (
            <div className={EMPTY_STATE_PANEL_CLASS_NAME}>This handler has no other settings.</div>
          )}
      {notificationBlock}
    </>
  ) : data.handler ? (
    // A handler with no schema: the catalog call failed, or the plugin that
    // defines it is not installed on this instance - which a run from an older
    // definition can easily hit. Say so, and fall back to the stored params so
    // the configuration stays readable.
    <div className="space-y-3">
      <div className={EMPTY_STATE_PANEL_CLASS_NAME}>
        {handlerCatalogLoading
          ? 'Loading the handler catalog…'
          : `No schema is available for ${data.handler}. Its plugin may not be installed on this instance.`}
      </div>
      {!handlerCatalogLoading && data.params && Object.keys(data.params).length > 0 && (
        <div className="space-y-2">
          <FieldLabel className="text-[13px] font-semibold">Stored parameters</FieldLabel>
          <pre className="overflow-x-auto whitespace-pre-wrap rounded bg-muted px-2 py-1 font-mono text-xs">
            {JSON.stringify(data.params, null, 2)}
          </pre>
        </div>
      )}
    </div>
  ) : (
    readOnly && <div className={EMPTY_STATE_PANEL_CLASS_NAME}>This step has no handler set.</div>
  );

  const filesContent = (
    <>
      {hasContainerFilesystem ? (
        <ContainerStepFilesTab
          nodeId={nodeId}
          data={data}
          flowId={flowId}
          artifactSourceNodes={artifactSourceNodes}
          hasSharedWorkspace={hasSharedWorkspace}
        />
      ) : (
        <div
          className="space-y-1 text-xs text-muted-foreground"
          data-testid="tool-step-file-layout"
        >
          <p>
            Selected flow attachments are copied into the container under <code>/attachments</code>.
          </p>
          {hasSharedWorkspace ? (
            <p>
              The run's shared workspace is at <code>/shared</code>
              {data.handler === 'tf.plan' && (
                <>
                  ; this plan's working directory is <code>/shared/tf/{nodeId}</code>
                </>
              )}
              {data.handler === 'tf.apply' && (
                <>
                  ; the apply runs in its plan's working directory,{' '}
                  <code>/shared/tf/&lt;plan step id&gt;</code>
                </>
              )}
              .
            </p>
          ) : (
            <p>
              With shared or explicit execution affinity, the run's shared workspace is mounted at{' '}
              <code>/shared</code>.
            </p>
          )}
        </div>
      )}
      {fileTabFields.some(isFieldShown) && (
        <div className="border-t pt-3">{renderFieldGroups(fileTabFields)}</div>
      )}
    </>
  );

  const egressHelp =
    "Narrows the flow's egress policy for this step's container; widening beyond the flow policy needs the admin role." +
    (hasHostAccessFields
      ? ' Cannot be combined with host-access options or disabled networking.'
      : '');
  const networkContent = readOnly ? (
    <>
      <ReadOnlyField label="Mode">
        {egressMode || <span className="text-muted-foreground italic">From the flow</span>}
      </ReadOnlyField>
      <ReadOnlyField label="Allow">
        <ReadOnlyList items={paramStringList(data.params?.egress_allow)} />
      </ReadOnlyField>
      <ReadOnlyField label="Deny">
        <ReadOnlyList items={paramStringList(data.params?.egress_deny)} />
      </ReadOnlyField>
    </>
  ) : (
    <FieldFrame
      id="egress"
      helpText={egressHelp}
      edited={
        baseline && networkStatus.edited
          ? {
              was: formatValue(
                [
                  baseline.params?.egress_mode,
                  ...paramStringList(baseline.params?.egress_allow),
                  ...paramStringList(baseline.params?.egress_deny),
                ].filter(Boolean),
              ),
              onUndo: () =>
                handleParamsPatch({
                  egress_mode: baseline.params?.egress_mode,
                  egress_allow: baseline.params?.egress_allow,
                  egress_deny: baseline.params?.egress_deny,
                }),
            }
          : undefined
      }
    >
      <EgressPolicyEditor
        value={{
          mode: egressMode,
          allow: paramStringList(data.params?.egress_allow),
          deny: paramStringList(data.params?.egress_deny),
        }}
        onChange={(patch) =>
          handleParamsPatch({
            ...(patch.mode !== undefined ? { egress_mode: patch.mode } : {}),
            ...(patch.allow !== undefined ? { egress_allow: patch.allow } : {}),
            ...(patch.deny !== undefined ? { egress_deny: patch.deny } : {}),
          })
        }
        idPrefix={`step-egress-${nodeId}`}
        allowInherit
      />
    </FieldFrame>
  );

  const executionContent = (
    <div className="-my-3 divide-y divide-border/60">
      <FieldFrame
        id="timeout"
        helpText={[stepTimeoutHelperText, ownTimeLimitNote].filter(Boolean).join(' ')}
        edited={timeoutEdit}
        onReset={
          !readOnly && data.policy?.timeout_sec != null
            ? () =>
                onUpdate(nodeId, {
                  policy: buildStepPolicyWithTimeoutOverride(data.policy, undefined),
                })
            : undefined
        }
      >
        <div className="space-y-1.5">
          <FieldLabel htmlFor="step-timeout-override">Step timeout (seconds)</FieldLabel>
          {readOnly ? (
            <p className="text-sm">
              {data.policy?.timeout_sec != null
                ? `${data.policy.timeout_sec}s`
                : inheritedTimeoutLabel}
            </p>
          ) : (
            <Input
              id="step-timeout-override"
              type="number"
              min={1}
              step={1}
              value={data.policy?.timeout_sec ?? ''}
              onChange={(e) => {
                const timeout = e.target.value === '' ? undefined : e.target.valueAsNumber;
                onUpdate(nodeId, {
                  policy: buildStepPolicyWithTimeoutOverride(
                    data.policy,
                    timeout !== undefined && Number.isInteger(timeout) && timeout > 0
                      ? timeout
                      : undefined,
                  ),
                });
              }}
              placeholder={timeoutEmptyText}
            />
          )}
        </div>
      </FieldFrame>

      <FieldFrame
        id="trigger-limit"
        helpText="How many times this step may run when several paths reach it. Once by default: later arrivals are absorbed. Set a higher number for count-bounded cycles, or 0 for no limit."
        edited={triggerLimitEdit}
        onReset={
          !readOnly && data.trigger_limit != null
            ? () => onUpdate(nodeId, { trigger_limit: undefined })
            : undefined
        }
      >
        <div className="space-y-1.5">
          <FieldLabel htmlFor="step-trigger-limit">Trigger limit</FieldLabel>
          {readOnly ? (
            <p className="text-sm">
              {data.trigger_limit === 0 ? 'No limit' : (data.trigger_limit ?? 'Once (default)')}
            </p>
          ) : (
            <Input
              id="step-trigger-limit"
              type="number"
              min={0}
              step={1}
              value={data.trigger_limit ?? ''}
              onChange={(e) => {
                const parsed = e.target.value === '' ? undefined : e.target.valueAsNumber;
                onUpdate(nodeId, {
                  trigger_limit:
                    parsed !== undefined && Number.isInteger(parsed) && parsed >= 0
                      ? parsed
                      : undefined,
                });
              }}
              placeholder="Once (default)"
            />
          )}
        </div>
      </FieldFrame>

      <FieldFrame
        id="transport"
        helpText="The transport plugin this step uses to reach devices. It takes the place of each device's own SSH transport."
        edited={transportEdit}
      >
        <div className="space-y-1.5">
          <FieldLabel id="step-transport-label" htmlFor="step-transport">
            Device transport
          </FieldLabel>
          {readOnly ? (
            <ReadOnlySelectValue
              value={data.transport || TRANSPORT_FROM_DEVICE}
              options={transportSelectOptions}
            />
          ) : (
            <Select
              value={data.transport || TRANSPORT_FROM_DEVICE}
              onValueChange={(value) =>
                onUpdate(nodeId, {
                  transport: value === TRANSPORT_FROM_DEVICE ? undefined : value,
                })
              }
            >
              <SelectTrigger id="step-transport" aria-labelledby="step-transport-label">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {transportSelectOptions.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          )}
          {!readOnly && transportCatalogStatus !== 'ready' && (
            <p
              className={
                transportCatalogStatus === 'error'
                  ? 'text-xs text-destructive'
                  : 'text-xs text-muted-foreground'
              }
              role={transportCatalogStatus === 'error' ? 'alert' : 'status'}
            >
              {TRANSPORT_CATALOG_NOTES[transportCatalogStatus]}
            </p>
          )}
        </div>
      </FieldFrame>

      <FieldFrame
        id="affinity"
        helpText="Which worker runs this step. With no choice of its own, the step follows the flow's setting."
        edited={affinityEdit}
      >
        <div className="space-y-1.5">
          <FieldLabel id="step-execution-affinity-label" htmlFor="step-execution-affinity">
            Execution affinity
          </FieldLabel>
          {readOnly ? (
            <ReadOnlySelectValue
              value={data.execution_affinity ?? 'inherit'}
              options={affinityOptions}
            />
          ) : (
            <Select
              value={data.execution_affinity ?? 'inherit'}
              onValueChange={(value) => {
                if (value === 'inherit') {
                  onUpdate(nodeId, {
                    execution_affinity: undefined,
                    execution_worker: undefined,
                  });
                } else {
                  onUpdate(nodeId, {
                    execution_affinity: value as 'distributed' | 'shared' | 'explicit',
                    ...(value !== 'explicit' && {
                      execution_worker: undefined,
                    }),
                  });
                }
              }}
            >
              <SelectTrigger
                id="step-execution-affinity"
                aria-labelledby="step-execution-affinity-label"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {affinityOptions.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          )}
          {data.execution_affinity === 'explicit' && (
            <div className="space-y-1.5 pt-2">
              <FieldLabel id="step-execution-worker-label" htmlFor="step-execution-worker">
                Explicit worker
              </FieldLabel>
              {readOnly ? (
                <p className="text-sm font-mono break-all">
                  {data.execution_worker || <EmptyValue />}
                </p>
              ) : (
                <WorkerCombobox
                  value={data.execution_worker ?? ''}
                  onChange={(worker) =>
                    onUpdate(nodeId, {
                      execution_worker: worker || undefined,
                    })
                  }
                  triggerId="step-execution-worker"
                  triggerAriaLabelledBy="step-execution-worker-label"
                />
              )}
            </div>
          )}
        </div>
      </FieldFrame>
    </div>
  );

  const stepContent = (
    <>
      <div id={fieldDomId('name')} className="scroll-mt-28">
        <NodeNameField
          id="node-name"
          nodeId={nodeId}
          name={data.name}
          required
          onChange={handleStepNameChange}
        />
      </div>
      {readOnly ? (
        <ReadOnlyField label="Tags">
          {tagCount > 0 ? <TagList tags={data.tags ?? {}} showAll /> : <EmptyValue />}
        </ReadOnlyField>
      ) : (
        <StepTagsField
          nodeId={nodeId}
          value={data.tags ?? {}}
          // An emptied map is stored as no map: the graph loads an untagged
          // node without a tags key, so writing {} would leave the editor
          // dirty after removing the last tag.
          onChange={(tags) =>
            onUpdate(nodeId, {
              tags: Object.keys(tags).length > 0 ? tags : undefined,
            })
          }
        />
      )}
      <NodeIdOverrideField
        nodeIdOverrideDraft={nodeIdOverrideDraft}
        setNodeIdOverrideDraft={setNodeIdOverrideDraft}
        autoNodeIdPreview={autoNodeIdPreview}
        commitNodeIdOverride={commitNodeIdOverride}
        resetNodeIdOverrideDraft={resetNodeIdOverrideDraft}
      />
    </>
  );

  return (
    <div className="space-y-3">
      {!readOnly && (
        <HandlerBrowserDialog
          open={handlerOpen}
          onOpenChange={setHandlerOpen}
          catalog={handlerCatalog}
          catalogLoading={handlerCatalogLoading}
          catalogError={handlerCatalogError}
          current={data.handler || undefined}
          currentParams={data.params}
          currentTargetSelectors={data.target_selectors}
          usedInFlow={usedInFlow}
          onSelect={handleHandlerChange}
        />
      )}

      {/* Stays in view while the cards scroll: which step this is, a chip per
        card, and the first empty required field. */}
      {!readOnly && (
        <div className="sticky -top-3 z-10 -mx-3 -mt-3 space-y-1.5 border-b border-border bg-background/95 px-3 py-2 backdrop-blur">
          <div className="flex min-w-0 items-center gap-2">
            <span className="truncate text-sm font-semibold">{data.name || 'Unnamed step'}</span>
            {data.handler && (
              <code className="truncate rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                {data.handler}
              </code>
            )}
          </div>
          <SectionNav items={sections} onJump={(id) => jumpTo(id)} />
          {firstProblem && (
            <ProblemBar
              count={problems.length}
              label={firstProblem.label}
              onGo={() => jumpTo(firstProblem.section, firstProblem.domId, true)}
            />
          )}
        </div>
      )}

      <PanelSection
        id="handler"
        icon={Puzzle}
        title="Handler"
        summary={selectedHandlerLabel}
        status={handlerStatus}
        open={isSectionOpen('handler')}
        onOpenChange={(open) => setSectionOpen('handler', open)}
      >
        <div id={fieldDomId('handler')} className="scroll-mt-28">
          {renderHandlerSelector()}
        </div>
        {handlerContent}
      </PanelSection>

      {containerBacked && (
        <PanelSection
          id="files"
          icon={FolderOpen}
          title="Files & mounts"
          summary={filesStatus.set ? `${filesStatus.set} set` : 'Default mounts'}
          status={filesStatus}
          open={isSectionOpen('files')}
          onOpenChange={(open) => setSectionOpen('files', open)}
        >
          {filesContent}
        </PanelSection>
      )}

      {hasEgressFields && (
        <PanelSection
          id="network"
          icon={Shield}
          title="Network access"
          summary={
            egressMode
              ? `${egressMode} · ${egressRuleCount} ${egressRuleCount === 1 ? 'rule' : 'rules'}`
              : "From the flow's policy"
          }
          status={networkStatus}
          open={isSectionOpen('network')}
          onOpenChange={(open) => setSectionOpen('network', open)}
        >
          {networkContent}
        </PanelSection>
      )}

      <PanelSection
        id="execution"
        icon={Gauge}
        title="Execution"
        summary={execSummary}
        status={executionStatus}
        open={isSectionOpen('execution')}
        onOpenChange={(open) => setSectionOpen('execution', open)}
      >
        {executionContent}
      </PanelSection>

      <PanelSection
        id="step"
        icon={Tag}
        title="Step"
        summary={`${data.name || 'Unnamed'} · ${tagCount} ${tagCount === 1 ? 'tag' : 'tags'} · ID ${nodeId}`}
        status={{ missing: nameMissing ? 1 : 0 }}
        open={isSectionOpen('step')}
        onOpenChange={(open) => setSectionOpen('step', open)}
      >
        {stepContent}
      </PanelSection>
    </div>
  );
}
