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
import { BookOpen, ChevronDown, ChevronRight, LayoutGrid } from 'lucide-react';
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
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import type { FlowGraphNodeData, StepNodeData, TargetRoleHint, ExecutionAffinity } from '../types';
import { StepTagsField } from './StepTagsField';
import { HandlerDocsLink } from './HandlerDocsLink';
import { HandlerBrowserDialog } from './HandlerBrowserDialog';
import { openHelp } from '@/components/help/helpBus';
import { rememberRecentHandler } from '@/lib/recentHandlers';
import { dropLegacyKeys, ownTimeLimitStepTimeout, useHandlerTypeCatalog } from '../handlerTypes';
import { selectorsForTargeting, withStrandedTargetFields } from '../targetSelectors';
import { GraphSchemaField } from '../GraphSchemaField';
import { EgressPolicyEditor } from '@/components/flow/EgressPolicyEditor';
import { WorkerCombobox } from '@/components/WorkerCombobox';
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
  InheritHint,
  ProtoAddableFields,
  ProtoField,
  ProtoFieldCalm,
  ProtoFieldFilter,
  ProtoGroup,
  ProtoNav,
  ProtoPanelGroup,
  ProtoPlainGroups,
  ProtoProblemBar,
  ProtoSection,
  protoVariant,
} from './StepPanelProto';
import { FolderOpen, Gauge, Puzzle, Shield, Tag } from 'lucide-react';

// UX prototype: each step's values as they were when it was first opened here,
// standing in for the last saved version.
const PROTO_BASELINE = new Map<string, { params: Record<string, unknown>; timeout?: number }>();
// UX prototype: what an empty box really means, shown as faded text in the box.
const PROTO_EFFECTIVE: Record<string, string> = {
  memory: 'No limit',
  cpus: 'No limit',
  entrypoint: "The image's own entrypoint",
  timeout_seconds: 'Same as the step timeout',
  network_mode: 'Docker default network',
  pid_mode: 'Its own process namespace',
  working_dir: '/workspace (default)',
};

// Labelled once so the editor's dropdown and the read-only badge agree.
const EXECUTION_AFFINITY_LABELS = [
  { value: 'inherit', label: 'Inherit flow default' },
  { value: 'distributed', label: 'Distributed (any worker)' },
  { value: 'shared', label: "Shared (run's pinned worker)" },
  { value: 'explicit', label: 'Explicit (named worker)' },
] as const;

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
}: {
  nodeId: string;
  data: StepNodeData;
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
  const [activeTab, setActiveTab] = useState<'general' | 'handler' | 'files'>('general');
  const readOnlyMode = useReadOnlyMode();
  // A step without a handler cannot do anything yet, so its editor opens
  // straight into the handler browser (a newly added step lands here). The
  // panel is reused when the editor moves to another step, so this is
  // decided per step, not per mount.
  const [handlerOpen, setHandlerOpen] = useState(false);
  const [handlerPromptedFor, setHandlerPromptedFor] = useState<string | null>(null);
  if (handlerPromptedFor !== nodeId) {
    setHandlerPromptedFor(nodeId);
    setHandlerOpen(!readOnlyMode && !data.handler);
    if (!data.handler) setActiveTab('general');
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
  const [generalAdvancedExpanded, setGeneralAdvancedExpanded] = useState(false);
  const [handlerAdvancedExpanded, setHandlerAdvancedExpanded] = useState(false);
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

  const primaryHandlerFields = useMemo(
    () =>
      visibleHandlerFields.filter(
        (field) =>
          !field.advanced &&
          !isContainerFileField(containerBacked, field.key) &&
          !isContainerEgressField(containerBacked, field.key),
      ),
    [containerBacked, visibleHandlerFields],
  );

  const advancedHandlerFields = useMemo(
    () =>
      visibleHandlerFields.filter(
        (field) =>
          field.advanced &&
          !isContainerFileField(containerBacked, field.key) &&
          !isContainerEgressField(containerBacked, field.key),
      ),
    [containerBacked, visibleHandlerFields],
  );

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
  // tab shows the attachment picker and a layout note instead.
  const hasContainerFilesystem = data.handler === 'container.run';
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

  const protoAffinityLabels =
    protoVariant() === 'Q'
      ? EXECUTION_AFFINITY_LABELS.map((o) =>
          o.value === 'inherit'
            ? {
                ...o,
                label: `From the flow: ${
                  EXECUTION_AFFINITY_LABELS.find((x) => x.value === flowExecutionAffinity)?.label ??
                  flowExecutionAffinity
                }`,
              }
            : o,
        )
      : EXECUTION_AFFINITY_LABELS;
  const timeoutField = (
    <>
      <div className="space-y-1.5">
        <div className="space-y-0.5">
          <FieldLabel htmlFor="step-timeout-override">Timeout Override (seconds)</FieldLabel>
          <p className="text-xs text-muted-foreground">{stepTimeoutHelperText}</p>
          {ownTimeLimitNote && <p className="text-xs text-muted-foreground">{ownTimeLimitNote}</p>}
        </div>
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
            placeholder={
              protoVariant() === 'Q'
                ? flowStepTimeoutSeconds != null
                  ? `From the flow: ${flowStepTimeoutSeconds}s`
                  : handlerDefaultTimeout != null
                    ? `Handler default: ${handlerDefaultTimeout}s`
                    : ownTimeLimitTimeout != null
                      ? `At least ${ownTimeLimitTimeout}s (the handler's own limit)`
                      : 'Platform default'
                : flowStepTimeoutSeconds != null
                  ? String(flowStepTimeoutSeconds)
                  : 'Use flow/default'
            }
          />
        )}
      </div>
    </>
  );
  const triggerField = (
    <>
      <div className="space-y-1.5">
        <div className="space-y-0.5">
          <FieldLabel>Trigger Limit</FieldLabel>
          <p className="text-xs text-muted-foreground">
            Max times this node fires when tokens arrive. 0 = unlimited.
          </p>
        </div>
        {readOnly ? (
          <p className="text-sm">
            {data.trigger_limit === 0 ? 'Unlimited' : (data.trigger_limit ?? '1 (default)')}
          </p>
        ) : (
          <Input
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
            placeholder={protoVariant() === 'Q' ? 'Once (default)' : '1 (default)'}
          />
        )}
        {!readOnly && (data.trigger_limit ?? 1) === 1 && (
          <p className="text-xs text-muted-foreground">
            Default: only the first arriving token triggers execution. Subsequent tokens are
            absorbed. Set higher for count-bounded cycles, or 0 for unlimited.
          </p>
        )}
      </div>
    </>
  );
  const affinityField = (
    <>
      <div className="space-y-1.5">
        <div className="space-y-0.5">
          <FieldLabel id="step-execution-affinity-label" htmlFor="step-execution-affinity">
            Execution Affinity
          </FieldLabel>
          <p className="text-xs text-muted-foreground">
            Worker placement for this step. Inherit uses the flow default.
          </p>
        </div>
        {readOnly ? (
          <ReadOnlySelectValue
            value={data.execution_affinity ?? 'inherit'}
            options={protoAffinityLabels}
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
                  ...(value !== 'explicit' && { execution_worker: undefined }),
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
              {protoAffinityLabels.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        {data.execution_affinity === 'explicit' && (
          <div className="space-y-1.5">
            <FieldLabel id="step-execution-worker-label" htmlFor="step-execution-worker">
              Explicit Worker
            </FieldLabel>
            {readOnly ? (
              <p className="text-sm font-mono break-all">
                {data.execution_worker || <EmptyValue />}
              </p>
            ) : (
              <WorkerCombobox
                value={data.execution_worker ?? ''}
                onChange={(worker) => onUpdate(nodeId, { execution_worker: worker || undefined })}
                triggerId="step-execution-worker"
                triggerAriaLabelledBy="step-execution-worker-label"
              />
            )}
          </div>
        )}
      </div>
    </>
  );
  const notificationBlock = isNotificationHandler && (
    <div className="space-y-3 border-t pt-3">
      <FieldLabel className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Notification Template
      </FieldLabel>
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
  const egressBlock = hasEgressFields && (
    <div className="space-y-2 pt-2 border-t">
      <div className="space-y-0.5">
        <FieldLabel className="text-xs">Container Egress Policy</FieldLabel>
        <p className="text-xs text-muted-foreground">
          Narrows the flow's egress policy for this step's container; widening beyond the flow
          policy needs the admin role.
          {hasHostAccessFields &&
            ' Cannot be combined with host-access options or disabled networking.'}
        </p>
      </div>
      {readOnly ? (
        <>
          <ReadOnlyField label="Mode">
            {typeof data.params?.egress_mode === 'string' && data.params.egress_mode ? (
              data.params.egress_mode
            ) : (
              <span className="text-muted-foreground italic">Inherit flow policy</span>
            )}
          </ReadOnlyField>
          <ReadOnlyField label="Allow">
            <ReadOnlyList items={paramStringList(data.params?.egress_allow)} />
          </ReadOnlyField>
          <ReadOnlyField label="Deny">
            <ReadOnlyList items={paramStringList(data.params?.egress_deny)} />
          </ReadOnlyField>
        </>
      ) : (
        <EgressPolicyEditor
          value={{
            mode: typeof data.params?.egress_mode === 'string' ? data.params.egress_mode : '',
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
      )}
    </div>
  );
  const filesContent = (
    <>
      {hasContainerFilesystem ? (
        <>
          <ContainerStepFilesTab
            nodeId={nodeId}
            data={data}
            flowId={flowId}
            artifactSourceNodes={artifactSourceNodes}
            hasSharedWorkspace={hasSharedWorkspace}
          />

          {fileTabFields.length > 0 && (
            <div className="space-y-3 pt-2 border-t">
              <FieldLabel className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                Files & Mounts
              </FieldLabel>
              {renderSchemaFields(fileTabFields)}
            </div>
          )}
        </>
      ) : containerBacked ? (
        <>
          <div
            className="space-y-1 text-xs text-muted-foreground"
            data-testid="tool-step-file-layout"
          >
            <p>
              Selected flow attachments are copied into the container under{' '}
              <code>/attachments</code>.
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

          {fileTabFields.length > 0 && (
            <div className="space-y-3 pt-2 border-t">
              <FieldLabel className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                Files & Mounts
              </FieldLabel>
              {renderSchemaFields(fileTabFields)}
            </div>
          )}
        </>
      ) : data.handler ? (
        <div className={EMPTY_STATE_PANEL_CLASS_NAME}>
          This handler does not expose a container filesystem view.
        </div>
      ) : (
        <div className={EMPTY_STATE_PANEL_CLASS_NAME}>
          {readOnly
            ? 'This step has no handler set, so it has no runtime file layout.'
            : 'Select a handler in General to view the runtime file layout for this step.'}
        </div>
      )}
    </>
  );

  const variant = protoVariant();
  // ---- UX prototype layouts -------------------------------------------
  const PROTO_GROUPS: Record<string, string> = {
    image: 'Image',
    cache_image: 'Image',
    command: 'Command',
    entrypoint: 'Command',
    timeout_seconds: 'Command',
    env: 'Environment & secrets',
    secrets: 'Environment & secrets',
    trusted_cas: 'Environment & secrets',
    memory: 'Resources',
    cpus: 'Resources',
  };
  const isEmptyParam = (v: unknown) =>
    v === undefined || v === null || v === '' || (Array.isArray(v) && v.length === 0);
  const protoHandlerFields = [...primaryHandlerFields, ...advancedHandlerFields];
  const missingHandler =
    protoHandlerFields.filter((f) => f.required && isEmptyParam(data.params?.[f.key])).length +
    (data.handler ? 0 : 1);
  const changedAdvanced = advancedHandlerFields.filter(
    (f) => !isEmptyParam(data.params?.[f.key]),
  ).length;
  const egressMode = typeof data.params?.egress_mode === 'string' ? data.params.egress_mode : '';
  const egressRules =
    paramStringList(data.params?.egress_allow).length +
    paramStringList(data.params?.egress_deny).length;
  const fileCount = fileTabFields.filter((f) => !isEmptyParam(data.params?.[f.key])).length;
  const timeoutOverridden = data.policy?.timeout_sec != null;
  const inheritedTimeout =
    flowStepTimeoutSeconds != null
      ? `flow ${flowStepTimeoutSeconds}s`
      : handlerDefaultTimeout != null
        ? `handler ${handlerDefaultTimeout}s`
        : 'flow default';
  const execChanged =
    (timeoutOverridden ? 1 : 0) +
    (data.trigger_limit != null ? 1 : 0) +
    (data.execution_affinity ? 1 : 0);
  const tagCount = Object.keys(data.tags ?? {}).length;
  const affinityLabel =
    EXECUTION_AFFINITY_LABELS.find((o) => o.value === (data.execution_affinity ?? 'inherit'))
      ?.label ?? 'Inherit';
  const execSummary = [
    timeoutOverridden ? `Timeout ${data.policy?.timeout_sec}s` : `Timeout: ${inheritedTimeout}`,
    data.trigger_limit === 0 ? 'Fires unlimited' : `Fires ${data.trigger_limit ?? 1}×`,
    affinityLabel,
  ].join(' · ');

  const q = variant === 'Q';
  const polish = variant.startsWith('P') || q;
  if (!PROTO_BASELINE.has(nodeId)) {
    PROTO_BASELINE.set(nodeId, {
      params: structuredClone(data.params ?? {}),
      timeout: data.policy?.timeout_sec ?? undefined,
    });
  }
  const baseline = PROTO_BASELINE.get(nodeId)!;
  const fmtValue = (v: unknown) => {
    if (v === undefined || v === null || v === '' || (Array.isArray(v) && v.length === 0))
      return 'empty';
    if (Array.isArray(v)) return v.join(', ');
    if (typeof v === 'object')
      return Object.entries(v as Record<string, unknown>)
        .map(([k, x]) => `${k}=${String(x)}`)
        .join(', ');
    return String(v);
  };
  const isEditedKey = (k: string) =>
    JSON.stringify(data.params?.[k] ?? null) !== JSON.stringify(baseline.params[k] ?? null);
  const timeoutEdited = q && (data.policy?.timeout_sec ?? null) !== (baseline.timeout ?? null);
  const fieldMode = variant.includes('+f') || polish;
  const isChangedField = (f: (typeof protoHandlerFields)[number]) => {
    const v = data.params?.[f.key];
    return !isEmptyParam(v) && JSON.stringify(v) !== JSON.stringify(f.defaultValue);
  };
  const handlerChanged = fieldMode
    ? protoHandlerFields.filter(isChangedField).length
    : changedAdvanced;
  const protoFields = (fields: typeof protoHandlerFields) =>
    fieldMode
      ? fields.map((f) => (
          <ProtoField
            key={f.key}
            changed={isChangedField(f)}
            missing={Boolean(f.required) && isEmptyParam(data.params?.[f.key])}
            longHelp={(f.helperText?.length ?? 0) > 90}
            onReset={() => handleParamsPatch({ [f.key]: undefined })}
          >
            {renderSchemaFields([f])}
          </ProtoField>
        ))
      : renderSchemaFields(fields);
  const GROUP_HINTS: Record<string, string> = {
    Image: 'what runs',
    Command: 'how it starts',
    'Environment & secrets': 'what it can read',
    Resources: 'limits',
  };
  const ghosted = (f: (typeof protoHandlerFields)[number]) =>
    PROTO_EFFECTIVE[f.key]
      ? {
          ...f,
          placeholder: PROTO_EFFECTIVE[f.key],
          helperText: f.placeholder
            ? `Example: ${f.placeholder}. ${f.helperText ?? ''}`
            : f.helperText,
        }
      : f.placeholder
        ? { ...f, placeholder: `e.g. ${f.placeholder}` }
        : f;
  const qField = (f: (typeof protoHandlerFields)[number]) => {
    const g = ghosted(f);
    return (
      <ProtoFieldCalm
        key={f.key}
        id={f.key}
        changed={isChangedField(f)}
        missing={Boolean(f.required) && isEmptyParam(data.params?.[f.key])}
        helpText={g.helperText}
        edited={
          isEditedKey(f.key)
            ? {
                was: fmtValue(baseline.params[f.key]),
                onUndo: () => handleParamsPatch({ [f.key]: baseline.params[f.key] }),
              }
            : undefined
        }
        onReset={() => handleParamsPatch({ [f.key]: undefined })}
      >
        {renderSchemaFields([g])}
      </ProtoFieldCalm>
    );
  };
  const handlerEdited = q ? protoHandlerFields.filter((f) => isEditedKey(f.key)).length : 0;
  const groupedHandlerFields = () => {
    if (q) {
      const groups = new Map<string, typeof protoHandlerFields>();
      const rest: typeof protoHandlerFields = [];
      for (const f of protoHandlerFields) {
        const g = containerBacked ? PROTO_GROUPS[f.key] : undefined;
        if (g) groups.set(g, [...(groups.get(g) ?? []), f]);
        else if (!f.advanced) groups.set('Settings', [...(groups.get('Settings') ?? []), f]);
        else rest.push(f);
      }
      return (
        <ProtoPlainGroups
          groups={[...groups.entries()].map(([title, list]) => ({
            title,
            hint: GROUP_HINTS[title],
            set: list.filter(isChangedField).length,
            edited: list.filter((f) => isEditedKey(f.key)).length,
            items: list.map(qField),
          }))}
          more={{
            count: rest.length,
            set: rest.filter(isChangedField).length,
            items: rest.map(qField),
          }}
        />
      );
    }
    if (polish) {
      return (
        <ProtoAddableFields
          fields={protoHandlerFields}
          initiallyShown={(f) => Boolean(f.required) || !isEmptyParam(data.params?.[f.key])}
          groupOf={(f) =>
            (containerBacked ? PROTO_GROUPS[f.key] : undefined) ??
            (f.advanced ? 'Container runtime' : 'Settings')
          }
          hints={{ ...GROUP_HINTS, 'Container runtime': 'network, privileges, mounts' }}
          isChanged={isChangedField}
          renderField={(f) => (
            <ProtoFieldCalm
              key={f.key}
              id={f.key}
              changed={isChangedField(f)}
              missing={Boolean(f.required) && isEmptyParam(data.params?.[f.key])}
              helpText={f.helperText}
              onReset={() => handleParamsPatch({ [f.key]: undefined })}
            >
              {renderSchemaFields([f])}
            </ProtoFieldCalm>
          )}
        />
      );
    }
    const build = (list: typeof protoHandlerFields) => {
      const groups = new Map<string, typeof protoHandlerFields>();
      const rest: typeof protoHandlerFields = [];
      for (const f of list) {
        const g = containerBacked ? PROTO_GROUPS[f.key] : undefined;
        if (g) groups.set(g, [...(groups.get(g) ?? []), f]);
        else if (!f.advanced) groups.set('Settings', [...(groups.get('Settings') ?? []), f]);
        else rest.push(f);
      }
      return { groups, rest };
    };
    const body = (list: typeof protoHandlerFields) => {
      const { groups, rest } = build(list);
      if (list.length === 0)
        return <p className="text-xs text-muted-foreground">No changed fields in this card.</p>;
      return (
        <>
          {[...groups.entries()].map(([title, fields]) =>
            fieldMode ? (
              <ProtoPanelGroup
                key={title}
                title={title}
                hint={GROUP_HINTS[title]}
                changed={fields.filter(isChangedField).length}
                columns={title === 'Resources' ? 2 : 1}
              >
                {protoFields(fields)}
              </ProtoPanelGroup>
            ) : (
              <ProtoGroup key={title} title={title}>
                {renderSchemaFields(fields)}
              </ProtoGroup>
            ),
          )}
          {rest.length > 0 && (
            <ProtoGroup
              title="More handler options"
              collapsible
              summary={`${rest.length} options${changedAdvanced ? `, ${changedAdvanced} changed` : ''}`}
            >
              {fieldMode ? (
                <div className="divide-y divide-border/60">{protoFields(rest)}</div>
              ) : (
                renderSchemaFields(rest)
              )}
            </ProtoGroup>
          )}
        </>
      );
    };
    return fieldMode ? (
      <ProtoFieldFilter items={protoHandlerFields} isChanged={isChangedField} render={body} />
    ) : (
      body(protoHandlerFields)
    );
  };

  const handlerHeader = (
    <div className="flex items-start gap-2 rounded-md border border-border bg-muted/30 p-2.5">
      <div className="min-w-0 flex-1 space-y-0.5">
        <p className="truncate text-sm font-medium">{selectedHandlerLabel}</p>
        {data.handler && (
          <code className="font-mono text-xs text-muted-foreground">{data.handler}</code>
        )}
        {selectedHandler?.description && (
          <p className="line-clamp-2 text-xs text-muted-foreground">
            {selectedHandler.description}
          </p>
        )}
      </div>
      <div className="flex shrink-0 flex-col items-end gap-1">
        <Button type="button" size="sm" variant="outline" onClick={() => setHandlerOpen(true)}>
          {data.handler ? 'Change' : 'Choose handler'}
        </Button>
        {data.handler && handlerCatalog.docsAvailable.has(data.handler) && (
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto gap-1 p-0 text-xs"
            onClick={() => data.handler && openHelp({ handlerId: data.handler })}
          >
            <BookOpen className="h-3.5 w-3.5" aria-hidden />
            Docs
          </Button>
        )}
      </div>
    </div>
  );

  const stepSection = (
    <ProtoSection
      id="step"
      icon={Tag}
      title="Step"
      summary={`${data.name || 'Unnamed'} · ${tagCount} tags · id ${nodeId}`}
      defaultOpen={variant.startsWith('B')}
    >
      <NodeNameField
        id="node-name"
        nodeId={nodeId}
        name={data.name}
        required
        onChange={handleStepNameChange}
      />
      <StepTagsField
        nodeId={nodeId}
        value={data.tags ?? {}}
        onChange={(tags) =>
          onUpdate(nodeId, {
            tags: Object.keys(tags).length > 0 ? tags : undefined,
          })
        }
      />
      <NodeIdOverrideField
        nodeIdOverrideDraft={nodeIdOverrideDraft}
        setNodeIdOverrideDraft={setNodeIdOverrideDraft}
        autoNodeIdPreview={autoNodeIdPreview}
        commitNodeIdOverride={commitNodeIdOverride}
        resetNodeIdOverrideDraft={resetNodeIdOverrideDraft}
      />
    </ProtoSection>
  );
  const handlerSection = (
    <ProtoSection
      id="handler"
      icon={Puzzle}
      title="Handler"
      summary={selectedHandlerLabel}
      status={{ missing: missingHandler, changed: handlerChanged, edited: handlerEdited }}
    >
      {handlerHeader}
      {handlerSchema && groupedHandlerFields()}
      {notificationBlock}
    </ProtoSection>
  );
  const networkSection = hasEgressFields ? (
    <ProtoSection
      id="network"
      icon={Shield}
      title="Network access"
      summary={
        egressMode
          ? `${egressMode} · ${egressRules} ${egressRules === 1 ? 'rule' : 'rules'}`
          : 'Inherits the flow policy'
      }
      status={{ changed: egressMode ? 1 : 0 }}
      defaultOpen={variant.startsWith('B')}
    >
      <div className="[&>div]:border-t-0 [&>div]:pt-0">{egressBlock}</div>
    </ProtoSection>
  ) : null;
  const filesSection =
    containerBacked || hasContainerFilesystem ? (
      <ProtoSection
        id="files"
        icon={FolderOpen}
        title="Files & mounts"
        summary={fileCount ? `${fileCount} mounts set` : 'Defaults: /attachments, /artifacts'}
        defaultOpen={variant.startsWith('B')}
      >
        {filesContent}
      </ProtoSection>
    ) : null;
  const executionSection = (
    <ProtoSection
      id="execution"
      icon={Gauge}
      title="Execution"
      summary={execSummary}
      status={{ changed: execChanged, edited: timeoutEdited ? 1 : 0 }}
      defaultOpen={variant.startsWith('B')}
    >
      {!q && (
        <div className="flex items-center justify-between gap-2">
          <span className="text-xs text-muted-foreground">Step timeout</span>
          <InheritHint
            overridden={timeoutOverridden}
            inheritedLabel={inheritedTimeout}
            onReset={() =>
              onUpdate(nodeId, {
                policy: buildStepPolicyWithTimeoutOverride(data.policy, undefined),
              })
            }
          />
        </div>
      )}
      {q ? (
        <div className="-my-1 divide-y divide-border/60">
          <ProtoFieldCalm
            id="step-timeout"
            helpText={[stepTimeoutHelperText, ownTimeLimitNote].filter(Boolean).join(' ')}
            edited={
              timeoutEdited
                ? {
                    was: fmtValue(baseline.timeout),
                    onUndo: () =>
                      onUpdate(nodeId, {
                        policy: buildStepPolicyWithTimeoutOverride(data.policy, baseline.timeout),
                      }),
                  }
                : undefined
            }
          >
            {timeoutField}
          </ProtoFieldCalm>
          <ProtoFieldCalm
            id="trigger-limit"
            helpText="How many times this step may run when several paths reach it. Once by default; 0 means no limit."
          >
            {triggerField}
          </ProtoFieldCalm>
          <ProtoFieldCalm
            id="affinity"
            helpText="Which worker runs this step. With no choice of its own, the step follows the flow's setting."
          >
            {affinityField}
          </ProtoFieldCalm>
        </div>
      ) : (
        <>
          {timeoutField}
          {triggerField}
          {affinityField}
        </>
      )}
    </ProtoSection>
  );

  const firstMissing = protoHandlerFields.find(
    (f) => f.required && isEmptyParam(data.params?.[f.key]),
  );
  const paramText = (k: string) => {
    const v = data.params?.[k];
    if (Array.isArray(v)) return v.length ? String(v[0]) : '';
    return v == null ? '' : String(v);
  };
  const stepSummary = containerBacked
    ? [
        paramText('image') ? `Runs ${paramText('image')}` : 'No image yet',
        paramText('command') && `“${paramText('command')}”`,
        paramText('timeout_seconds') && `up to ${paramText('timeout_seconds')}s`,
        `network ${egressMode || 'as the flow'}`,
      ]
        .filter(Boolean)
        .join(' · ')
    : (selectedHandler?.description ?? '');
  const renderProto = (v: string) => {
    const nav = [
      {
        id: 'handler',
        label: 'Handler',
        status: { missing: missingHandler, changed: handlerChanged, edited: handlerEdited },
      },
      ...(filesSection ? [{ id: 'files', label: 'Files' }] : []),
      ...(networkSection
        ? [
            {
              id: 'network',
              label: 'Network',
              status: { changed: egressMode ? 1 : 0 },
            },
          ]
        : []),
      {
        id: 'execution',
        label: 'Execution',
        status: { changed: execChanged, edited: timeoutEdited ? 1 : 0 },
      },
      { id: 'step', label: 'Step' },
    ];
    const dialog = !readOnly && (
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
    );
    if (v.startsWith('B')) {
      const tabLabel = (label: string, s?: { missing?: number; changed?: number }) => (
        <span className="inline-flex items-center gap-1">
          {label}
          {s?.missing ? (
            <span className="h-1.5 w-1.5 rounded-full bg-destructive" />
          ) : s?.changed ? (
            <span className="rounded bg-muted px-1 text-[10px] text-muted-foreground">
              {s.changed}
            </span>
          ) : null}
        </span>
      );
      return (
        <Tabs defaultValue={v === 'B-exec' ? 'execution' : 'handler'}>
          {dialog}
          <TabsList className="grid w-full grid-cols-4">
            <TabsTrigger value="handler">
              {tabLabel('Handler', {
                missing: missingHandler,
                changed: handlerChanged,
              })}
            </TabsTrigger>
            <TabsTrigger value="files" disabled={!filesSection && !networkSection}>
              {tabLabel('Container', { changed: egressMode ? 1 : 0 })}
            </TabsTrigger>
            <TabsTrigger value="execution">
              {tabLabel('Execution', { changed: execChanged })}
            </TabsTrigger>
            <TabsTrigger value="step">{tabLabel('Step')}</TabsTrigger>
          </TabsList>
          <TabsContent value="handler" className="mt-3 space-y-3">
            {handlerHeader}
            {handlerSchema && groupedHandlerFields()}
            {notificationBlock}
          </TabsContent>
          <TabsContent value="files" className="mt-3 space-y-3">
            {filesSection}
            {networkSection}
          </TabsContent>
          <TabsContent value="execution" className="mt-3 space-y-3">
            {executionSection}
          </TabsContent>
          <TabsContent value="step" className="mt-3 space-y-3">
            {stepSection}
          </TabsContent>
        </Tabs>
      );
    }
    return (
      <div className="space-y-3">
        {dialog}
        <div className="sticky -top-3 z-10 -mx-3 -mt-3 space-y-1.5 border-b border-border bg-background/95 px-3 py-2 backdrop-blur">
          <div className="flex items-center gap-2">
            <span className="truncate text-sm font-semibold">{data.name || 'Unnamed step'}</span>
            {data.handler && (
              <code className="truncate rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                {data.handler}
              </code>
            )}
          </div>
          {polish && !q && stepSummary && (
            <p className="truncate text-xs text-muted-foreground">{stepSummary}</p>
          )}
          <ProtoNav items={nav} />
          {polish && firstMissing && (
            <ProtoProblemBar
              count={missingHandler}
              label={firstMissing.label}
              targetId={`proto-field-${firstMissing.key}`}
            />
          )}
        </div>
        {handlerSection}
        {filesSection}
        {networkSection}
        {executionSection}
        {stepSection}
      </div>
    );
  };

  if (variant !== 'current') return renderProto(variant);

  return (
    <Tabs value={activeTab} onValueChange={(value) => setActiveTab(value as typeof activeTab)}>
      {/* Outside the tab contents, which unmount when inactive: a step without a
        handler must open the browser whichever tab the reused panel was on. */}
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
      <TabsList className="grid w-full grid-cols-3">
        <TabsTrigger value="general">General</TabsTrigger>
        <TabsTrigger value="handler">Handler</TabsTrigger>
        <TabsTrigger value="files">Files</TabsTrigger>
      </TabsList>

      <TabsContent value="general" className="mt-3 space-y-3">
        <NodeNameField
          id="node-name"
          nodeId={nodeId}
          name={data.name}
          required
          onChange={handleStepNameChange}
        />

        {renderHandlerSelector()}

        {readOnly ? (
          <ReadOnlyField label="Tags">
            {Object.keys(data.tags ?? {}).length > 0 ? (
              <TagList tags={data.tags ?? {}} showAll />
            ) : (
              <EmptyValue />
            )}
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

        <div className="space-y-1.5 pt-2 border-t">
          <button
            type="button"
            className="flex items-center gap-1 text-sm font-medium w-full"
            onClick={() => setGeneralAdvancedExpanded(!generalAdvancedExpanded)}
            aria-expanded={generalAdvancedExpanded}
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
              <NodeIdOverrideField
                nodeIdOverrideDraft={nodeIdOverrideDraft}
                setNodeIdOverrideDraft={setNodeIdOverrideDraft}
                autoNodeIdPreview={autoNodeIdPreview}
                commitNodeIdOverride={commitNodeIdOverride}
                resetNodeIdOverrideDraft={resetNodeIdOverrideDraft}
              />

              {timeoutField}
              {triggerField}
              {affinityField}
            </div>
          )}
        </div>
      </TabsContent>

      <TabsContent value="handler" className="mt-3 space-y-3">
        {handlerSchema ? (
          <>
            {primaryHandlerFields.length > 0 ? (
              <div className="space-y-3">
                <FieldLabel className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                  Handler Settings
                </FieldLabel>
                {renderSchemaFields(primaryHandlerFields)}
              </div>
            ) : (
              !isNotificationHandler && (
                <div className={EMPTY_STATE_PANEL_CLASS_NAME}>
                  This handler has no non-file configuration fields.
                </div>
              )
            )}

            {notificationBlock}
            {(advancedHandlerFields.length > 0 || hasEgressFields) && (
              <div className="space-y-1.5 pt-2 border-t">
                <button
                  type="button"
                  className="flex items-center gap-1 text-sm font-medium w-full"
                  onClick={() => setHandlerAdvancedExpanded(!handlerAdvancedExpanded)}
                  aria-expanded={handlerAdvancedExpanded}
                >
                  {handlerAdvancedExpanded ? (
                    <ChevronDown className="w-4 h-4" />
                  ) : (
                    <ChevronRight className="w-4 h-4" />
                  )}
                  Advanced Options
                </button>

                {handlerAdvancedExpanded && (
                  <div className="space-y-3 pl-2">
                    {renderSchemaFields(advancedHandlerFields)}
                    {egressBlock}
                  </div>
                )}
              </div>
            )}

            {data.handler && handlerCatalog.docsAvailable.has(data.handler) && (
              <HandlerDocsLink handlerId={data.handler} />
            )}
          </>
        ) : data.handler ? (
          // A handler with no schema: the catalog call failed, or the plugin
          // that defines it is not installed on this instance - which a run
          // from an older definition can easily hit. Say so, and fall back to
          // the stored params so the configuration stays readable.
          <div className="space-y-3">
            <div className={EMPTY_STATE_PANEL_CLASS_NAME}>
              {handlerCatalogLoading
                ? 'Loading the handler catalog…'
                : `No schema is available for ${data.handler}. Its plugin may not be installed on this instance.`}
            </div>
            {!handlerCatalogLoading && data.params && Object.keys(data.params).length > 0 && (
              <div className="space-y-2">
                <FieldLabel className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                  Stored Parameters
                </FieldLabel>
                <pre className="overflow-x-auto whitespace-pre-wrap rounded bg-muted px-2 py-1 font-mono text-xs">
                  {JSON.stringify(data.params, null, 2)}
                </pre>
              </div>
            )}
          </div>
        ) : (
          <div className={EMPTY_STATE_PANEL_CLASS_NAME}>
            {readOnly
              ? 'This step has no handler set.'
              : 'Select a handler in General to configure step behavior.'}
          </div>
        )}
      </TabsContent>

      <TabsContent value="files" className="mt-3 space-y-3">
        {filesContent}
      </TabsContent>
    </Tabs>
  );
}
