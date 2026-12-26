// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GraphSchemaField - Schema field wrapper for graph editor node panel
 *
 * Renders form fields for step node parameters based on handler schemas.
 */
import { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { FieldHelpLink } from '@/components/help/FieldHelpLink';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { ChipInput } from '@/components/ui/chip-input';
import { Input } from '@/components/ui/input';
import { Checkbox } from '@/components/ui/checkbox';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Plus, Trash2, X } from 'lucide-react';
import {
  getFlowLaunchContract,
  getFlowVersions,
  listFilesQuery,
  listFlows,
  listNotificationDestinations,
  previewResolveInterface,
} from '@/api/client';
import { GitSourcesField } from './GitSourcesField';
import { FileRepositoryFileSelectDialog } from '@/components/FileRepositoryFileSelectDialog';
import { RepositoryFileRefPicker } from '@/components/flow/RepositoryFileRefPicker';
import { ToggleButtonGroup } from '@/components/ToggleButtonGroup';
import { MountedArtifactsSelector } from '@/components/flow/MountedArtifactsSelector';
import { MountedFilesSelector } from '@/components/flow/MountedFilesSelector';
import { TargetDeviceDefaultBadges } from '@/components/flow/TargetDeviceDefaultBadges';
import { VariablePicker } from '@/components/flow/VariablePicker';
import { MultiSelect } from '@/components/ui/multi-select';
import { normalizeDeviceIdList } from '@/lib/deviceIdList';
import { formatFileRef, readFileRefs } from '@/lib/fileRefs';
import { insertAtCursor } from '@/lib/insertAtCursor';
import { conditionFieldIds, evaluateContractCondition, ipChipValidator } from '@/lib/validation';
import type { FieldSchema } from './handlerTypes';
import type { NodeSummary } from './NodeEditorPanel/shared';
import {
  EmptyValue,
  ReadOnlyField,
  ReadOnlyList,
  ReadOnlySectionLabel,
  renderReadOnlyValue,
  useReadOnlyMode,
} from './NodeEditorPanel/readOnly';
import {
  isRoleSelector,
  LOOP_ITEM_DEVICE,
  roleDeviceValueLists,
  roleSelectorsFor,
  selectedRoleNames,
  toggleRole,
  withRoleDevice,
} from './targetSelectors';
import type { StepNodeData, TargetRoleHint } from './types';
import type {
  CompiledField,
  CompiledInterfaceContract,
  Flow,
  FlowLaunchContract,
  FlowVersionSummary,
  InterfacePreviewResolveResponse,
} from '@/api/contract';

/** Textarea types parsed on blur, so typing is never normalized under the cursor. */
const DEFERRED_PARSE_TYPES = new Set(['commands', 'lines', 'env-vars', 'key-value', 'json']);
const SELECTED_FILE_ROW_CLASS_NAME =
  'flex items-center justify-between rounded-md border bg-muted/50 px-3 py-2 text-sm';
const DEFAULT_RUN_FLOW_RUN_NAME = '{{ run_name }}_{{ some_random_short_hash }}';

interface GraphSchemaFieldProps {
  field: FieldSchema;
  data: StepNodeData;
  bag: 'params' | 'config';
  onChange: (fieldName: string, value: unknown) => void;
  /**
   * Writes several keys of the bag in one update. Needed when one choice sets
   * more than one key: back-to-back onChange calls each start from the same
   * stale bag, so the last call would undo the earlier ones.
   */
  onPatch?: (patch: Record<string, unknown>) => void;
  onNodeChange?: (updates: Partial<StepNodeData>) => void;
  /** All fields in the schema, needed for visibility checks with defaults */
  allFields: FieldSchema[];
  /** Step nodes for step-select fields */
  stepNodes?: NodeSummary[];
  /** Flow-level targets for role-select field */
  flowTargetRoles?: TargetRoleHint[];
  /** Special handler for targeting fields that write to target_selectors */
  onTargetingChange?: (selectors: Array<Record<string, unknown>>) => void;
  /** Flow ID for VariablePicker context (enables flow-specific scopes) */
  flowId?: string;
  /** Current node ID for predecessor-filtered step outputs */
  nodeId?: string;
  /** In-memory flow definition for picker overrides (unsaved graph). Caller must memoize. */
  definitionOverride?: Record<string, unknown>;
}

/** Whether a stored value is an object or a list, which only JSON text shows in full. */
function isStructured(value: unknown): value is object {
  return typeof value === 'object' && value !== null;
}

/** The object or list that `text` holds as JSON; undefined when it holds neither. */
function parseStructured(text: string): object | undefined {
  try {
    const parsed: unknown = JSON.parse(text);
    return isStructured(parsed) ? parsed : undefined;
  } catch {
    return undefined;
  }
}

/**
 * Get value from params or config bag
 */
function getValue<T>(
  data: StepNodeData,
  bag: 'params' | 'config',
  key: string,
  legacyKeys: string[] | undefined,
  defaultValue: T | undefined,
): T | undefined {
  const bagData = bag === 'params' ? data.params : data.config;
  if (!bagData) return defaultValue;

  // Check primary key
  if (key in bagData && bagData[key] !== undefined && bagData[key] !== '') {
    return bagData[key] as T;
  }

  // Check legacy keys
  if (legacyKeys) {
    for (const legacyKey of legacyKeys) {
      if (legacyKey in bagData && bagData[legacyKey] !== undefined && bagData[legacyKey] !== '') {
        return bagData[legacyKey] as T;
      }
    }
  }

  return defaultValue;
}

/**
 * Check visibility based on showWhen/hideWhen
 * Uses the same getValue logic to check defaults
 */
function isVisible(
  data: StepNodeData,
  bag: 'params' | 'config',
  field: FieldSchema,
  allFields: FieldSchema[],
): boolean {
  if (field.hideWhen) {
    // Find the field we're checking to get its default value and legacy keys
    const dependentField = allFields.find((f) => f.key === field.hideWhen!.field);
    const currentValue = getValue(
      data,
      bag,
      field.hideWhen.field,
      dependentField?.legacyKeys,
      dependentField?.defaultValue,
    );
    if (currentValue === field.hideWhen.value) {
      return false;
    }
  }

  if (field.showWhen) {
    // Find the field we're checking to get its default value and legacy keys
    const dependentField = allFields.find((f) => f.key === field.showWhen!.field);
    const currentValue = getValue(
      data,
      bag,
      field.showWhen.field,
      dependentField?.legacyKeys,
      dependentField?.defaultValue,
    );
    return currentValue === field.showWhen.value;
  }

  return true;
}

/**
 * Check if field should be disabled based on disabledWhen
 */
function isDisabled(
  data: StepNodeData,
  bag: 'params' | 'config',
  field: FieldSchema,
  allFields: FieldSchema[],
): boolean {
  if (!field.disabledWhen) {
    return false;
  }

  const fieldValue = getValue(data, bag, field.key, field.legacyKeys, field.defaultValue);
  const fieldHasValue = Array.isArray(fieldValue)
    ? fieldValue.length > 0
    : typeof fieldValue === 'boolean'
      ? fieldValue
      : fieldValue !== undefined && fieldValue !== null && fieldValue !== '';

  const dependentField = allFields.find((f) => f.key === field.disabledWhen!.field);
  const currentValue = getValue(
    data,
    bag,
    field.disabledWhen.field,
    dependentField?.legacyKeys,
    dependentField?.defaultValue,
  );

  if (field.disabledWhen.isNotEmpty) {
    if (Array.isArray(currentValue)) {
      return currentValue.length > 0 && !fieldHasValue;
    }
    return (
      currentValue !== undefined && currentValue !== null && currentValue !== '' && !fieldHasValue
    );
  }

  if ('value' in field.disabledWhen) {
    return currentValue === field.disabledWhen.value && !fieldHasValue;
  }

  return false;
}

/** Whether a field shows at all: the step panel frames only the fields that do. */
export function isSchemaFieldVisible(
  data: StepNodeData,
  bag: 'params' | 'config',
  field: FieldSchema,
  allFields: FieldSchema[],
): boolean {
  return isVisible(data, bag, field, allFields);
}

/** A field's stored value, read through its legacy keys, without the schema default. */
export function storedSchemaFieldValue(
  data: StepNodeData,
  bag: 'params' | 'config',
  field: FieldSchema,
): unknown {
  return getValue(data, bag, field.key, field.legacyKeys, undefined);
}

/**
 * Render a schema field for the graph editor node panel
 */
export function GraphSchemaField({
  field,
  data,
  bag,
  onChange,
  onPatch,
  onNodeChange,
  allFields,
  stepNodes,
  flowTargetRoles,
  onTargetingChange,
  flowId,
  nodeId,
  definitionOverride,
}: GraphSchemaFieldProps) {
  const readOnly = useReadOnlyMode();

  // Every hook runs before the early returns below: a field's visibility flips
  // as the field it depends on changes, so bailing out above a hook would
  // change the hook count between two renders of the same field.
  const handleChange = useCallback(
    (fieldName: string, nextValue: unknown) => {
      if (fieldName === 'network_disabled' && nextValue === true) {
        onChange('network_mode', undefined);
      } else if (
        fieldName === 'network_mode' &&
        typeof nextValue === 'string' &&
        nextValue.trim()
      ) {
        onChange('network_disabled', false);
      }
      onChange(fieldName, nextValue);
    },
    [onChange],
  );

  // Check visibility
  if (!isVisible(data, bag, field, allFields)) {
    return null;
  }

  const value = getValue(data, bag, field.key, field.legacyKeys, field.defaultValue);

  // Read-only screens render every field as a static row. None of the widgets
  // below mount, so their pickers and list endpoints stay unqueried.
  if (readOnly) {
    return (
      <ReadOnlySchemaField field={field} data={data} value={value} stepNodes={stepNodes ?? []} />
    );
  }

  const disabled = isDisabled(data, bag, field, allFields);

  // For targeting fields, read from target_selectors instead of params/config
  if (field.special === 'target-selectors-roles' && field.removeOnly) {
    return (
      <RemovableRoleTargetsField
        field={field}
        data={data}
        onTargetingChange={onTargetingChange}
        disabled={disabled}
      />
    );
  }

  if (field.special === 'target-selectors-roles') {
    return (
      <RoleSelectField
        field={field}
        data={data}
        flowTargetRoles={flowTargetRoles || []}
        onTargetingChange={onTargetingChange}
        disabled={disabled}
      />
    );
  }

  if (field.special === 'target-selectors-ip') {
    return (
      <IPTargetField
        field={field}
        data={data}
        onTargetingChange={onTargetingChange}
        disabled={disabled}
      />
    );
  }

  if (field.type === 'mounted-files') {
    return (
      <MountedFilesField
        field={field}
        data={data}
        flowId={flowId}
        onNodeChange={onNodeChange}
        disabled={disabled}
      />
    );
  }

  // Render based on field type
  switch (field.type) {
    case 'text':
    // Fallback for a config-schema `ip-list` widget (none today); the step's
    // Additional IP Targets field is rendered as chips via the `special` branch.
    case 'ip-list':
      return (
        <TextField
          field={field}
          value={value}
          onChange={handleChange}
          disabled={disabled}
          flowId={flowId}
          nodeId={nodeId}
          definitionOverride={definitionOverride}
        />
      );

    case 'textarea':
    case 'commands': // Commands are newline-separated text
    case 'lines': // One value per line, string[]
    case 'env-vars': // KEY=VALUE lines parsed into Record<string,string>
    case 'key-value': // name=value lines, any name, Record<string,string>
    case 'json': // An object or a list, edited as JSON text
      return (
        <TextareaField
          field={field}
          value={value}
          onChange={handleChange}
          disabled={disabled}
          flowId={flowId}
          nodeId={nodeId}
          definitionOverride={definitionOverride}
        />
      );

    case 'inline-files':
      return (
        <InlineFilesField
          field={field}
          value={value as Array<{ path: string; content: string }> | undefined}
          onChange={handleChange}
          disabled={disabled}
        />
      );

    case 'cli-prompts':
      return (
        <CliPromptsField
          field={field}
          value={value as CliPromptEntry[] | undefined}
          onChange={handleChange}
          disabled={disabled}
        />
      );

    case 'run-flow':
      return (
        <RunFlowField
          data={data}
          onChange={handleChange}
          onNodeChange={onNodeChange}
          flowTargetRoles={flowTargetRoles || []}
          disabled={disabled}
          flowId={flowId}
          nodeId={nodeId}
          definitionOverride={definitionOverride}
        />
      );

    case 'mounted-artifacts':
      return (
        <MountedArtifactsField
          field={field}
          data={data}
          onChange={handleChange}
          stepNodes={stepNodes || []}
          disabled={disabled}
        />
      );

    case 'mounted-step-outputs':
      return (
        <MountedStepOutputsField
          field={field}
          data={data}
          onChange={handleChange}
          stepNodes={stepNodes || []}
          disabled={disabled}
        />
      );

    case 'number':
      return (
        <NumberField
          field={field}
          value={value as number | undefined}
          onChange={handleChange}
          disabled={disabled}
        />
      );

    case 'checkbox':
      return (
        <CheckboxField
          field={field}
          value={value as boolean | undefined}
          onChange={handleChange}
          disabled={disabled}
        />
      );

    case 'select':
      return (
        <SelectField
          field={field}
          value={value as string | undefined}
          onChange={handleChange}
          disabled={disabled}
        />
      );

    case 'repository-file-select':
      return (
        <FileRepositoryFileSelectField
          field={field}
          value={value as string[] | string | undefined}
          onChange={handleChange}
          disabled={disabled}
        />
      );

    case 'git-sources':
      return (
        <GitSourcesField field={field} value={value} onChange={handleChange} disabled={disabled} />
      );

    case 'repository-file-ref':
      return (
        <RepositoryFileRefField
          // Keyed by node too: the chosen mode of an unset field is local
          // state and must not carry over to the same field of another node.
          key={`${nodeId ?? ''}:${field.key}`}
          field={field}
          value={value}
          onChange={handleChange}
          disabled={disabled}
          flowId={flowId}
          nodeId={nodeId}
          definitionOverride={definitionOverride}
        />
      );

    case 'step-select':
      return (
        <StepSelectField
          field={field}
          value={value as string | undefined}
          onChange={handleChange}
          stepNodes={stepNodes || []}
          disabled={disabled}
        />
      );

    case 'destination-select':
      return (
        <DestinationSelectField
          field={field}
          value={value as string | undefined}
          onChange={handleChange}
          disabled={disabled}
        />
      );

    case 'role-select':
      // Role-select without special targeting handling (fallback)
      return (
        <RoleSelectField
          field={field}
          data={data}
          flowTargetRoles={flowTargetRoles || []}
          onTargetingChange={onTargetingChange}
          disabled={disabled}
        />
      );

    case 'evidence-output-select':
      return (
        <EvidenceOutputSelectField
          field={field}
          data={data}
          onPatch={onPatch ?? applyPatchKeyByKey(handleChange)}
          stepNodes={stepNodes || []}
          disabled={disabled}
        />
      );

    default:
      // Unknown type - render as text
      return (
        <TextField
          field={field}
          value={String(value ?? '')}
          onChange={handleChange}
          disabled={disabled}
        />
      );
  }
}

/**
 * The read-only face of a schema field: the same label the editor shows, with
 * the value as text instead of a control.
 *
 * The helper text comes along only for a field that carries a value. It is
 * written to guide someone filling the field in ("leave empty to ...", "set
 * /bin/sh for tool images"), so on a field nobody set it is three lines of
 * advice under a dash, and a panel of those is unreadable.
 *
 * Three field types read from outside the params bag and need their own
 * formatting; everything else goes through renderReadOnlyValue.
 */
function ReadOnlySchemaField({
  field,
  data,
  value,
  stepNodes,
}: {
  field: FieldSchema;
  data: StepNodeData;
  value: unknown;
  stepNodes: NodeSummary[];
}) {
  const hint = value === undefined || value === null || value === '' ? undefined : field.helperText;

  if (field.special === 'target-selectors-roles' || field.type === 'role-select') {
    const roles = getRoleTargets(data.target_selectors);
    const devices = roleDeviceValueLists(data.target_selectors);
    return (
      <ReadOnlyField label={field.label} hint={roles.length > 0 ? field.helperText : undefined}>
        {roles.length > 0 ? (
          <div className="flex flex-wrap gap-1">
            {roles.map((role) => (
              <Badge key={role} variant="secondary">
                {role}
                {devices[role] && (
                  <span className="ml-1 font-mono text-muted-foreground">
                    : {devices[role].join(', ')}
                  </span>
                )}
              </Badge>
            ))}
          </div>
        ) : (
          <EmptyValue />
        )}
      </ReadOnlyField>
    );
  }

  if (field.special === 'target-selectors-ip') {
    const addresses = (data.target_selectors ?? [])
      .filter((selector) => selector.type === 'ip')
      .flatMap((selector) =>
        Array.isArray(selector.addresses)
          ? selector.addresses.filter(
              (address): address is string =>
                typeof address === 'string' && address.trim().length > 0,
            )
          : [],
      );
    return (
      <ReadOnlyField label={field.label} hint={addresses.length > 0 ? field.helperText : undefined}>
        <ReadOnlyList items={addresses} />
      </ReadOnlyField>
    );
  }

  if (field.type === 'mounted-files') {
    // No list at all means every flow file is mounted; an empty list means
    // none. Rendering both as "-" would say the opposite of one of them.
    const mounted = data.mounted_files;
    const selected = Array.isArray(mounted) && mounted.length > 0;
    return (
      <ReadOnlyField label={field.label} hint={selected ? field.helperText : undefined}>
        {mounted === null || mounted === undefined ? (
          <span>All files</span>
        ) : mounted.length === 0 ? (
          <span className="text-muted-foreground italic">No files</span>
        ) : (
          <ReadOnlyList items={mounted} />
        )}
      </ReadOnlyField>
    );
  }

  // The evidence-output control is one synthetic field over two params, so its
  // own key holds nothing; read the pair it writes.
  if (field.type === 'evidence-output-select') {
    const target = getStringParam(data.params, 'target_role');
    const command = getStringParam(data.params, 'command');
    return (
      <ReadOnlyField label={field.label} hint={target || command ? field.helperText : undefined}>
        {target || command ? (
          <span className="break-all">
            {target || '—'} / <span className="font-mono">{command || '—'}</span>
          </span>
        ) : (
          <EmptyValue />
        )}
      </ReadOnlyField>
    );
  }

  // A file reference reads as `repository: path`; a template as written.
  if (field.type === 'repository-file-ref') {
    const refs = readFileRefs(value);
    return (
      <ReadOnlyField label={field.label} hint={hint}>
        {typeof value === 'string' && value ? (
          <span className="break-all font-mono text-xs">{value}</span>
        ) : refs.length > 0 ? (
          <ReadOnlyList items={refs.map(formatFileRef)} />
        ) : (
          <EmptyValue />
        )}
      </ReadOnlyField>
    );
  }

  // Likewise flow.run: one widget over the whole config, so its synthetic key
  // holds nothing and the launch settings must be read out by hand.
  if (field.type === 'run-flow') {
    return <ReadOnlyRunFlowField label={field.label} params={data.params} />;
  }

  // A step reference is stored as a node id; the editor's picker shows the
  // step's name, so name it here too rather than making the reader map it.
  if (field.type === 'step-select') {
    const referenced = stepNodes.find((node) => node.id === value);
    return (
      <ReadOnlyField label={field.label} hint={hint}>
        {value ? (
          <span className="break-all">{referenced?.name || String(value)}</span>
        ) : (
          <EmptyValue />
        )}
      </ReadOnlyField>
    );
  }

  return (
    <ReadOnlyField label={field.label} hint={hint}>
      {renderReadOnlyValue(field, value)}
    </ReadOnlyField>
  );
}

/** The nested-flow launch config as text: which flow, and what it is handed. */
function ReadOnlyRunFlowField({
  label,
  params,
}: {
  label: string;
  params: Record<string, unknown> | undefined;
}) {
  const flowId = getStringParam(params, 'flow_id');
  const flowName = getStringParam(params, 'flow_name');
  const version = params?.version;
  const runName = getStringParam(params, 'run_name');
  const waits = params?.wait_for_completion !== false;
  const pollInterval = params?.poll_interval_seconds;
  const fieldMappings = readFieldMappings(params?.field_mappings);
  const targetMappings = readTargetMappings(params?.target_mappings);

  return (
    <div className="space-y-2">
      <ReadOnlySectionLabel>{label}</ReadOnlySectionLabel>
      <ReadOnlyField label="Child flow">
        {flowName || flowId ? (
          <span className="break-all">{flowName || flowId}</span>
        ) : (
          <EmptyValue />
        )}
      </ReadOnlyField>
      <ReadOnlyField label="Version">
        {version == null ? (
          <span className="text-muted-foreground italic">Newest committed</span>
        ) : (
          String(version)
        )}
      </ReadOnlyField>
      <ReadOnlyField label="Child run name">
        {runName ? <span className="break-all">{runName}</span> : <EmptyValue />}
      </ReadOnlyField>
      <ReadOnlyField label="Wait for completion">
        <Badge variant="outline">{waits ? 'Yes' : 'No'}</Badge>
      </ReadOnlyField>
      {waits && pollInterval != null && (
        <ReadOnlyField label="Poll interval">{String(pollInterval)}s</ReadOnlyField>
      )}
      <ReadOnlyField label="Field mappings">
        {Object.keys(fieldMappings).length > 0 ? (
          <ReadOnlyList
            items={Object.entries(fieldMappings).map(([fieldId, mapping]) =>
              mapping.mode === 'default'
                ? `${fieldId}: child default`
                : `${fieldId}: ${mapping.mode} = ${JSON.stringify(mapping.value ?? null)}`,
            )}
          />
        ) : (
          <EmptyValue />
        )}
      </ReadOnlyField>
      <ReadOnlyField label="Target mappings">
        {Object.keys(targetMappings).length > 0 ? (
          <ReadOnlyList
            items={Object.entries(targetMappings).map(([roleId, mapping]) =>
              mapping.mode === 'parent_role'
                ? `${roleId}: from parent role ${mapping.parent_role_id ?? '—'}`
                : `${roleId}: ${mapping.mode.replace(/_/g, ' ')}`,
            )}
          />
        ) : (
          <EmptyValue />
        )}
      </ReadOnlyField>
    </div>
  );
}

function getStringParam(params: Record<string, unknown> | undefined, key: string): string {
  const value = params?.[key];
  return typeof value === 'string' ? value : '';
}

function getStringListParam(params: Record<string, unknown> | undefined, key: string): string[] {
  const value = params?.[key];
  if (Array.isArray(value)) {
    return value
      .map((entry) => (typeof entry === 'string' ? entry.trim() : ''))
      .filter((entry) => entry.length > 0);
  }
  if (typeof value === 'string') {
    return value
      .split(/\r?\n/)
      .map((entry) => entry.trim())
      .filter((entry) => entry.length > 0);
  }
  return [];
}

function getRoleTargets(selectors: Array<Record<string, unknown>> | undefined): string[] {
  if (!Array.isArray(selectors)) {
    return [];
  }
  const targets = selectors
    .map((selector) =>
      isRoleSelector(selector) && typeof selector.role === 'string' ? selector.role.trim() : '',
    )
    .filter((role) => role.length > 0);
  return Array.from(new Set(targets));
}

// Fallback for callers without onPatch. Only safe when the caller's onChange
// does not rebuild the bag from a stale snapshot on each call.
function applyPatchKeyByKey(
  onChange: (key: string, value: unknown) => void,
): (patch: Record<string, unknown>) => void {
  return (patch) => {
    for (const [key, value] of Object.entries(patch)) {
      onChange(key, value);
    }
  };
}

function evidenceOutputValue(target: string, command: string): string {
  return JSON.stringify([target, command]);
}

function parseEvidenceOutputValue(value: string): [string, string] | null {
  try {
    const parsed = JSON.parse(value) as unknown;
    if (
      Array.isArray(parsed) &&
      parsed.length === 2 &&
      typeof parsed[0] === 'string' &&
      typeof parsed[1] === 'string'
    ) {
      return [parsed[0], parsed[1]];
    }
  } catch {
    return null;
  }
  return null;
}

type RunFlowFieldMappingMode = 'default' | 'literal' | 'template';
type RunFlowTargetMappingMode = 'child_default' | 'parent_role' | 'none';

interface RunFlowFieldMapping {
  mode: RunFlowFieldMappingMode;
  value?: unknown;
}

interface RunFlowTargetMapping {
  mode: RunFlowTargetMappingMode;
  parent_role_id?: string;
}

interface RunFlowFieldGroup {
  id: string;
  title: string;
  fields: Array<[string, CompiledField]>;
}

const FIELD_MAPPING_MODE_OPTIONS: Array<{
  value: RunFlowFieldMappingMode;
  label: string;
}> = [
  { value: 'default', label: 'Use child default' },
  { value: 'literal', label: 'Literal' },
  { value: 'template', label: 'Template' },
];

const TARGET_MAPPING_MODE_OPTIONS: Array<{
  value: RunFlowTargetMappingMode;
  label: string;
}> = [
  { value: 'child_default', label: 'Use child default' },
  { value: 'parent_role', label: 'Map from parent target' },
  { value: 'none', label: 'None' },
];

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function isFieldMapping(value: unknown): value is RunFlowFieldMapping {
  return (
    isRecord(value) &&
    (value.mode === 'default' || value.mode === 'literal' || value.mode === 'template')
  );
}

function isTargetMapping(value: unknown): value is RunFlowTargetMapping {
  return (
    isRecord(value) &&
    (value.mode === 'child_default' || value.mode === 'parent_role' || value.mode === 'none')
  );
}

function readFieldMappings(value: unknown): Record<string, RunFlowFieldMapping> {
  if (!isRecord(value)) return {};
  return Object.fromEntries(
    Object.entries(value).filter((entry): entry is [string, RunFlowFieldMapping] =>
      isFieldMapping(entry[1]),
    ),
  );
}

function readTargetMappings(value: unknown): Record<string, RunFlowTargetMapping> {
  if (!isRecord(value)) return {};
  return Object.fromEntries(
    Object.entries(value).filter((entry): entry is [string, RunFlowTargetMapping] =>
      isTargetMapping(entry[1]),
    ),
  );
}

function getRunFlowConfigShapeErrors(params: Record<string, unknown>, selectedFlowId: string) {
  if (!selectedFlowId) return [];
  const errors: string[] = [];
  if ('input_mappings' in params) {
    errors.push('This node still uses the removed input_mappings format.');
  }
  if (!isRecord(params.field_mappings)) {
    errors.push('field_mappings is required. Re-select the child flow to configure mappings.');
  }
  if (!isRecord(params.target_mappings)) {
    errors.push('target_mappings is required. Re-select the child flow to configure mappings.');
  } else if (Object.values(params.target_mappings).some((value) => !isTargetMapping(value))) {
    errors.push('target_mappings must use the new structured target mapping format.');
  }
  if (isRecord(params.field_mappings)) {
    for (const [fieldId, value] of Object.entries(params.field_mappings)) {
      if (!isFieldMapping(value)) {
        errors.push('field_mappings must use the new structured field mapping format.');
        break;
      }
      if ((value.mode === 'literal' || value.mode === 'template') && !('value' in value)) {
        errors.push(`${fieldId} is missing a value for ${value.mode} mode.`);
      }
      if (value.mode === 'template' && typeof value.value === 'string' && !value.value.trim()) {
        errors.push(`${fieldId} template mapping cannot be empty.`);
      }
    }
  }
  // A `parent_role` mapping with no parent target picked yet is not a shape
  // error: the row that holds it says so and is where it gets fixed. Counting
  // it here hid the whole child form, including the buttons that undo it.
  return errors;
}

// Groups every field in the contract, in section order, with anything the
// sections did not claim appended as one trailing group. Callers split the
// result by `routes_to` themselves (see `inputFields` / `targetFields`), so
// this does no routing of its own: it used to take an optional `route`, but
// no caller ever passed one, which left the filter inert and every group
// titled 'Child form' regardless.
const DEFAULT_FIELD_GROUP_TITLE = 'Child form';

function buildRunFlowFieldGroups(
  contract: CompiledInterfaceContract | null | undefined,
): RunFlowFieldGroup[] {
  const fields = contract?.fields ?? {};

  const used = new Set<string>();
  const groups: RunFlowFieldGroup[] = [];
  for (const section of contract?.sections ?? []) {
    const sectionFields: Array<[string, CompiledField]> = [];
    for (const row of section.rows ?? []) {
      for (const fieldId of row.field_ids ?? []) {
        const field = fields[fieldId];
        if (!field) continue;
        sectionFields.push([fieldId, field]);
        used.add(fieldId);
      }
    }
    if (sectionFields.length > 0) {
      groups.push({
        id: section.id,
        title: section.title || DEFAULT_FIELD_GROUP_TITLE,
        fields: sectionFields,
      });
    }
  }

  const remaining = Object.entries(fields).filter(([fieldId]) => !used.has(fieldId));
  if (remaining.length > 0) {
    groups.push({
      id: '_remaining',
      title: DEFAULT_FIELD_GROUP_TITLE,
      fields: remaining,
    });
  }
  return groups;
}

function conditionUsesTemplateMapping(
  condition: CompiledField['visible_when'],
  fieldMappings: Record<string, RunFlowFieldMapping>,
) {
  // A group counts when any of the fields it reads is mapped by a template.
  return conditionFieldIds(condition).some(
    (fieldId) => fieldMappings[fieldId]?.mode === 'template',
  );
}

function conditionUsesRuntimeTargetMapping(
  condition: CompiledField['visible_when'],
  targetMappings: Record<string, RunFlowTargetMapping>,
  fields: Record<string, CompiledField>,
) {
  return conditionFieldIds(condition).some((fieldId) => {
    const field = fields[fieldId];
    if (!field || field.routes_to !== 'related_targets') return false;
    const childRole = field.role || fieldId;
    return targetMappings[childRole]?.mode === 'parent_role';
  });
}

function conditionIsRuntimeEvaluated(
  condition: CompiledField['visible_when'],
  fieldMappings: Record<string, RunFlowFieldMapping>,
  targetMappings: Record<string, RunFlowTargetMapping>,
  fields: Record<string, CompiledField>,
) {
  return (
    conditionUsesTemplateMapping(condition, fieldMappings) ||
    conditionUsesRuntimeTargetMapping(condition, targetMappings, fields)
  );
}

function resolveFieldRequired(
  field: CompiledField,
  values: Record<string, unknown>,
  fieldMappings: Record<string, RunFlowFieldMapping>,
  targetMappings: Record<string, RunFlowTargetMapping>,
  fields: Record<string, CompiledField>,
) {
  if (
    field.required_when &&
    !conditionIsRuntimeEvaluated(field.required_when, fieldMappings, targetMappings, fields)
  ) {
    return evaluateContractCondition(field.required_when, values, false);
  }
  return field.required || Boolean(field.required_when);
}

function resolveFieldVisible(
  field: CompiledField,
  values: Record<string, unknown>,
  fieldMappings: Record<string, RunFlowFieldMapping>,
  targetMappings: Record<string, RunFlowTargetMapping>,
  fields: Record<string, CompiledField>,
) {
  if (
    !field.visible_when ||
    conditionIsRuntimeEvaluated(field.visible_when, fieldMappings, targetMappings, fields)
  ) {
    return true;
  }
  return evaluateContractCondition(field.visible_when, values);
}

function resolveFieldEnabled(
  field: CompiledField,
  values: Record<string, unknown>,
  fieldMappings: Record<string, RunFlowFieldMapping>,
  targetMappings: Record<string, RunFlowTargetMapping>,
  fields: Record<string, CompiledField>,
) {
  if (
    !field.enabled_when ||
    conditionIsRuntimeEvaluated(field.enabled_when, fieldMappings, targetMappings, fields)
  ) {
    return true;
  }
  return evaluateContractCondition(field.enabled_when, values);
}

function targetSelectionPreviewValue(field: CompiledField, deviceIds: string[]): unknown {
  if (field.multiple) return deviceIds;
  if (deviceIds.length === 0) return null;
  if (deviceIds.length === 1) return deviceIds[0];
  return deviceIds;
}

function RunFlowField({
  data,
  onChange,
  onNodeChange,
  flowTargetRoles,
  disabled,
  flowId,
  nodeId,
  definitionOverride,
}: {
  data: StepNodeData;
  onChange: (key: string, value: unknown) => void;
  onNodeChange?: (updates: Partial<StepNodeData>) => void;
  flowTargetRoles: TargetRoleHint[];
  disabled?: boolean;
  flowId?: string;
  nodeId?: string;
  definitionOverride?: Record<string, unknown>;
}) {
  const params = data.params || {};
  const configuredFlowId = typeof params.flow_id === 'string' ? params.flow_id.trim() : '';
  // `flow.run` accepts either `flow_id` (a UUID) or `flow_name` (portable across
  // instances, so imported bundles use it). The picker is id-based, so a name
  // reference is resolved against the loaded flow list for display and edits are
  // written back in whichever style the node already uses.
  const configuredFlowName =
    !configuredFlowId && typeof params.flow_name === 'string' ? params.flow_name.trim() : '';
  const selectedVersion = typeof params.version === 'number' ? params.version : undefined;
  const versionPinned = selectedVersion !== undefined;
  const waitForCompletion = params.wait_for_completion !== false;
  const configuredRunName = typeof params.run_name === 'string' ? params.run_name : undefined;
  const runNameValue = configuredRunName ?? DEFAULT_RUN_FLOW_RUN_NAME;
  const fieldMappings = useMemo(
    () => readFieldMappings(params.field_mappings),
    [params.field_mappings],
  );
  const targetMappings = useMemo(
    () => readTargetMappings(params.target_mappings),
    [params.target_mappings],
  );
  const [flows, setFlows] = useState<Flow[]>([]);
  const [availableVersions, setAvailableVersions] = useState<FlowVersionSummary[]>([]);
  const [launchContract, setLaunchContract] = useState<FlowLaunchContract | null>(null);
  const [previewResult, setPreviewResult] = useState<InterfacePreviewResolveResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [flowsLoading, setFlowsLoading] = useState(false);
  const [flowsError, setFlowsError] = useState<string | null>(null);
  const [versionsLoading, setVersionsLoading] = useState(false);
  const [versionsError, setVersionsError] = useState<string | null>(null);
  const [contractLoading, setContractLoading] = useState(false);
  const [contractError, setContractError] = useState<string | null>(null);
  const dismissedTargetMappingsRef = useRef<Map<string, Set<string>>>(new Map());
  const selectedFlow = configuredFlowName
    ? // Launch time resolves a name to the newest matching flow; mirror that here
      // so the picker shows what the step will actually call.
      flows.find((flow) => flow.name === configuredFlowName)
    : flows.find((flow) => flow.id === configuredFlowId);
  const selectedFlowId = configuredFlowName ? (selectedFlow?.id ?? '') : configuredFlowId;
  const unresolvedFlowName = configuredFlowName && !selectedFlow ? configuredFlowName : '';
  const configShapeErrors = useMemo(
    () => getRunFlowConfigShapeErrors(params, selectedFlowId),
    [params, selectedFlowId],
  );
  const hasConfigShapeErrors = configShapeErrors.length > 0;

  useEffect(() => {
    let cancelled = false;
    setFlowsLoading(true);
    setFlowsError(null);
    listFlows()
      .then((items) => {
        if (!cancelled) {
          setFlows(items.filter((flow) => flow.committed_version != null && flow.id !== flowId));
          setFlowsLoading(false);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setFlows([]);
          setFlowsError('Failed to load committed flows.');
          setFlowsLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [flowId]);

  useEffect(() => {
    let cancelled = false;
    if (!selectedFlowId) {
      setAvailableVersions([]);
      setVersionsLoading(false);
      setVersionsError(null);
      return () => {
        cancelled = true;
      };
    }

    setAvailableVersions([]);
    setVersionsLoading(true);
    setVersionsError(null);
    getFlowVersions(selectedFlowId)
      .then((versions) => {
        if (!cancelled) {
          setAvailableVersions(versions);
          setVersionsLoading(false);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setAvailableVersions([]);
          setVersionsError('Failed to load child flow versions.');
          setVersionsLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [selectedFlowId]);

  useEffect(() => {
    let cancelled = false;
    if (!selectedFlowId || (versionPinned && !selectedVersion)) {
      setLaunchContract(null);
      setContractLoading(false);
      setContractError(null);
      return () => {
        cancelled = true;
      };
    }
    setLaunchContract(null);
    setContractLoading(true);
    setContractError(null);
    getFlowLaunchContract(selectedFlowId, versionPinned ? selectedVersion : undefined)
      .then((contract) => {
        if (!cancelled) {
          setLaunchContract(contract);
          setContractLoading(false);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setLaunchContract(null);
          setContractError('Failed to load the child flow launch contract.');
          setContractLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [selectedFlowId, selectedVersion, versionPinned]);

  useEffect(() => {
    if (disabled || !selectedFlowId || configuredRunName !== undefined) {
      return;
    }
    onChange('run_name', DEFAULT_RUN_FLOW_RUN_NAME);
  }, [configuredRunName, disabled, onChange, selectedFlowId]);

  const childFields = launchContract?.compiled_contract?.fields ?? {};
  const childFieldGroups = useMemo(
    () => buildRunFlowFieldGroups(launchContract?.compiled_contract),
    [launchContract],
  );
  const inputFields = useMemo(
    () =>
      childFieldGroups
        .flatMap((group) => group.fields)
        .filter(([, field]) => field.routes_to !== 'related_targets'),
    [childFieldGroups],
  );
  const targetFields = useMemo(
    () =>
      childFieldGroups
        .flatMap((group) => group.fields)
        .filter(([, field]) => field.routes_to === 'related_targets'),
    [childFieldGroups],
  );
  const contractKey =
    selectedFlowId && launchContract
      ? `${selectedFlowId}:${versionPinned ? `v${selectedVersion}` : 'latest'}:${launchContract.version}`
      : null;

  useEffect(() => {
    if (!contractKey || hasConfigShapeErrors) {
      return;
    }
    if (targetFields.length === 0 || flowTargetRoles.length === 0) {
      return;
    }

    const parentRoles = new Set(flowTargetRoles.map((role) => role.role));
    const dismissedRoles = dismissedTargetMappingsRef.current.get(contractKey) ?? new Set<string>();
    const nextMappings: Record<string, RunFlowTargetMapping> = {
      ...targetMappings,
    };
    let changed = false;
    for (const [fieldId, field] of targetFields) {
      const childRole = field.role || fieldId;
      if (
        nextMappings[childRole] == null &&
        parentRoles.has(childRole) &&
        !dismissedRoles.has(childRole)
      ) {
        nextMappings[childRole] = {
          mode: 'parent_role',
          parent_role_id: childRole,
        };
        changed = true;
      }
    }
    if (changed) onChange('target_mappings', nextMappings);
  }, [contractKey, flowTargetRoles, hasConfigShapeErrors, onChange, targetFields, targetMappings]);

  const updateFieldMapping = (fieldId: string, mapping: RunFlowFieldMapping) => {
    onChange('field_mappings', { ...fieldMappings, [fieldId]: mapping });
  };

  const updateTargetMapping = (childRole: string, mapping: RunFlowTargetMapping) => {
    if (contractKey) {
      const nextDismissed = new Map(dismissedTargetMappingsRef.current);
      const dismissedRoles = new Set(nextDismissed.get(contractKey) ?? []);
      if (mapping.mode !== 'parent_role') {
        dismissedRoles.add(childRole);
        nextDismissed.set(contractKey, dismissedRoles);
      } else {
        dismissedRoles.delete(childRole);
        if (dismissedRoles.size === 0) {
          nextDismissed.delete(contractKey);
        } else {
          nextDismissed.set(contractKey, dismissedRoles);
        }
      }
      dismissedTargetMappingsRef.current = nextDismissed;
    }

    onChange('target_mappings', { ...targetMappings, [childRole]: mapping });
  };

  const updateVersionPinning = (useLatest: boolean) => {
    if (useLatest) {
      onChange('version', undefined);
      return;
    }

    const versionToPin =
      selectedVersion ??
      launchContract?.version ??
      selectedFlow?.committed_version ??
      availableVersions[0]?.version;
    if (versionToPin != null) {
      onChange('version', versionToPin);
    }
  };

  const previewSubmittedValues = useMemo(() => {
    const values: Record<string, unknown> = {};
    for (const [fieldId] of inputFields) {
      const mapping = fieldMappings[fieldId];
      if (!mapping || mapping.mode === 'default') continue;
      values[fieldId] = mapping.value;
    }
    return values;
  }, [fieldMappings, inputFields]);
  const previewRequestKey = JSON.stringify({
    flowId: selectedFlowId,
    version: versionPinned ? selectedVersion : null,
    values: previewSubmittedValues,
    ready: Boolean(launchContract?.compiled_contract) && !hasConfigShapeErrors,
  });

  useEffect(() => {
    if (!selectedFlowId || !launchContract?.compiled_contract || hasConfigShapeErrors) {
      setPreviewResult(null);
      setPreviewError(null);
      setPreviewLoading(false);
      return;
    }

    let cancelled = false;
    setPreviewLoading(true);
    setPreviewError(null);
    const timer = window.setTimeout(() => {
      previewResolveInterface(
        selectedFlowId,
        { submitted_values: previewSubmittedValues },
        versionPinned ? selectedVersion : undefined,
      )
        .then((result) => {
          if (!cancelled) {
            setPreviewResult(result);
            setPreviewLoading(false);
          }
        })
        .catch(() => {
          if (!cancelled) {
            setPreviewResult(null);
            setPreviewError('Failed to preview child form resolution.');
            setPreviewLoading(false);
          }
        });
    }, 200);

    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [
    hasConfigShapeErrors,
    launchContract,
    previewRequestKey,
    previewSubmittedValues,
    selectedFlowId,
    selectedVersion,
    versionPinned,
  ]);

  const previewValues = useMemo(() => {
    const targetValues: Record<string, unknown> = {};
    for (const [fieldId, field] of targetFields) {
      const childRole = field.role || fieldId;
      const mapping = targetMappings[childRole] ?? { mode: 'child_default' };
      if (mapping.mode === 'parent_role') {
        targetValues[fieldId] = field.multiple
          ? ['__runtime_parent_role_targets__']
          : '__runtime_parent_role_target__';
        continue;
      }

      const deviceIds = previewResult?.related_targets?.[childRole] ?? [];
      targetValues[fieldId] = targetSelectionPreviewValue(field, deviceIds);
    }

    return {
      ...previewSubmittedValues,
      ...previewResult?.resolved,
      ...targetValues,
    };
  }, [previewResult, previewSubmittedValues, targetFields, targetMappings]);
  const parentMappedTargetFieldIds = useMemo(
    () =>
      new Set(
        targetFields
          .filter(([fieldId, field]) => {
            const childRole = field.role || fieldId;
            return targetMappings[childRole]?.mode === 'parent_role';
          })
          .map(([fieldId]) => fieldId),
      ),
    [targetFields, targetMappings],
  );
  const previewErrors = (previewResult?.errors ?? []).filter(
    (error) =>
      !Array.from(parentMappedTargetFieldIds).some((fieldId) => error.includes(`'${fieldId}'`)),
  );
  const runtimeWarnings = useMemo(() => {
    const warnings: string[] = [];
    for (const [fieldId, field] of inputFields) {
      if (
        conditionUsesTemplateMapping(field.visible_when, fieldMappings) ||
        conditionUsesTemplateMapping(field.enabled_when, fieldMappings) ||
        conditionUsesTemplateMapping(field.required_when, fieldMappings) ||
        conditionUsesRuntimeTargetMapping(field.visible_when, targetMappings, childFields) ||
        conditionUsesRuntimeTargetMapping(field.enabled_when, targetMappings, childFields) ||
        conditionUsesRuntimeTargetMapping(field.required_when, targetMappings, childFields)
      ) {
        warnings.push(`${field.label || fieldId} has graph logic evaluated at run time.`);
      }
    }
    for (const [fieldId, field] of targetFields) {
      const childRole = field.role || fieldId;
      const mapping = targetMappings[childRole];
      if (mapping?.mode === 'parent_role') {
        warnings.push(
          `${childRole} targets are resolved from parent target ${mapping.parent_role_id}.`,
        );
      }
    }
    return warnings;
  }, [childFields, fieldMappings, inputFields, targetFields, targetMappings]);
  const previewWarnings = [...(previewResult?.warnings ?? []), ...runtimeWarnings];

  return (
    <div className={`space-y-4 ${disabled ? 'opacity-60' : ''}`}>
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div className="space-y-1.5">
          <Label className="text-sm">Flow</Label>
          <Select
            value={selectedFlowId}
            disabled={disabled || flowsLoading || flowsError !== null}
            onValueChange={(value) => {
              // Keep the node's reference style: a name reference stays a name
              // reference so imported bundles remain portable. Exactly one of the
              // two keys may be set - the backend rejects both.
              const byName = configuredFlowName !== '';
              const pickedName = flows.find((flow) => flow.id === value)?.name ?? '';
              const useName = byName && pickedName !== '';
              const nextParams: Record<string, unknown> = {
                ...params,
                field_mappings: {},
                target_mappings: {},
              };
              if (useName) {
                nextParams.flow_name = pickedName;
                delete nextParams.flow_id;
              } else {
                nextParams.flow_id = value;
                delete nextParams.flow_name;
              }
              delete nextParams.version;
              delete nextParams.input_mappings;
              if (typeof params.run_name !== 'string' || params.run_name.trim() === '') {
                nextParams.run_name = DEFAULT_RUN_FLOW_RUN_NAME;
              }

              if (onNodeChange) {
                onNodeChange({
                  params: Object.keys(nextParams).length > 0 ? nextParams : undefined,
                });
                return;
              }

              if (useName) {
                onChange('flow_id', undefined);
                onChange('flow_name', pickedName);
              } else {
                onChange('flow_name', undefined);
                onChange('flow_id', value);
              }
              onChange('version', undefined);
              onChange('input_mappings', undefined);
              onChange('field_mappings', {});
              onChange('target_mappings', {});
              if (typeof params.run_name !== 'string' || params.run_name.trim() === '') {
                onChange('run_name', DEFAULT_RUN_FLOW_RUN_NAME);
              }
            }}
          >
            <SelectTrigger className="h-8 text-sm">
              <SelectValue placeholder="Select flow" />
            </SelectTrigger>
            <SelectContent>
              {flowsLoading ? (
                <SelectItem value="__loading__" disabled>
                  Loading committed flows…
                </SelectItem>
              ) : flowsError ? (
                <SelectItem value="__error__" disabled>
                  Failed to load flows
                </SelectItem>
              ) : flows.length === 0 ? (
                <SelectItem value="__empty__" disabled>
                  No committed flows available
                </SelectItem>
              ) : (
                flows.map((flow) => (
                  <SelectItem key={flow.id} value={flow.id}>
                    {flow.name}
                  </SelectItem>
                ))
              )}
            </SelectContent>
          </Select>
          {flowsLoading ? (
            <p className="text-xs text-muted-foreground">Loading committed flows…</p>
          ) : flowsError ? (
            <p className="text-xs text-destructive">{flowsError}</p>
          ) : flows.length === 0 ? (
            <p className="text-xs text-muted-foreground italic">No committed flows available.</p>
          ) : unresolvedFlowName ? (
            <p className="text-xs text-amber-600 dark:text-amber-400">
              Referenced by name — no committed flow named &ldquo;
              {unresolvedFlowName}&rdquo; is visible here. The name is resolved when the step runs.
            </p>
          ) : configuredFlowName ? (
            <p className="text-xs text-muted-foreground">
              Referenced by name — resolved to the newest matching flow when the step runs.
            </p>
          ) : null}
        </div>
        <div className="space-y-1.5">
          <Label className="text-sm">Version</Label>
          <div className="flex flex-col gap-2">
            <BooleanSegmentedControl
              value={!versionPinned}
              onValueChange={updateVersionPinning}
              trueLabel="Latest"
              falseLabel="Pin"
              disabled={disabled || !selectedFlowId}
            />
            {versionPinned ? (
              <Select
                value={selectedVersion?.toString() ?? ''}
                disabled={
                  disabled ||
                  versionsLoading ||
                  versionsError !== null ||
                  availableVersions.length === 0
                }
                onValueChange={(value) => onChange('version', parseInt(value, 10))}
              >
                <SelectTrigger className="h-8 text-sm">
                  <SelectValue placeholder="Select version" />
                </SelectTrigger>
                <SelectContent>
                  {versionsLoading ? (
                    <SelectItem value="__loading__" disabled>
                      Loading versions…
                    </SelectItem>
                  ) : versionsError ? (
                    <SelectItem value="__error__" disabled>
                      Failed to load versions
                    </SelectItem>
                  ) : availableVersions.length === 0 ? (
                    <SelectItem value="__empty__" disabled>
                      No committed versions
                    </SelectItem>
                  ) : (
                    availableVersions.map((version) => (
                      <SelectItem key={version.version} value={version.version.toString()}>
                        v{version.version} - {version.message || 'No message'}
                      </SelectItem>
                    ))
                  )}
                </SelectContent>
              </Select>
            ) : selectedFlowId ? (
              <p className="text-xs text-muted-foreground">
                {contractLoading
                  ? 'Resolving latest version…'
                  : launchContract
                    ? `Latest committed v${launchContract.version}`
                    : selectedFlow?.committed_version != null
                      ? `Latest committed v${selectedFlow.committed_version}`
                      : 'Latest committed version'}
              </p>
            ) : null}
          </div>
          {versionsError ? <p className="text-xs text-destructive">{versionsError}</p> : null}
        </div>
      </div>

      <div className="space-y-1.5">
        <Label className="text-sm">Wait for Finish</Label>
        <BooleanSegmentedControl
          value={waitForCompletion}
          onValueChange={(value) => onChange('wait_for_completion', value)}
          trueLabel="Enabled"
          falseLabel="Disabled"
          disabled={disabled}
        />
      </div>

      {selectedFlowId ? (
        contractLoading ? (
          <p className="text-sm text-muted-foreground">Loading child flow contract…</p>
        ) : contractError ? (
          <p className="text-sm text-destructive">{contractError}</p>
        ) : hasConfigShapeErrors ? (
          <div className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive">
            <p className="font-medium">Run Flow mapping must be reconfigured.</p>
            <ul className="mt-1 list-disc space-y-0.5 pl-4">
              {configShapeErrors.map((error) => (
                <li key={error}>{error}</li>
              ))}
            </ul>
          </div>
        ) : launchContract && inputFields.length === 0 && targetFields.length === 0 ? (
          <p className="text-sm text-muted-foreground italic">
            This child flow has no configurable inputs or target mappings.
          </p>
        ) : null
      ) : null}

      <div className="space-y-1.5">
        <Label className="text-sm">Run Name</Label>
        <MappingInput
          value={runNameValue}
          onChange={(value) => onChange('run_name', value)}
          disabled={disabled}
          flowId={flowId}
          nodeId={nodeId}
          definitionOverride={definitionOverride}
        />
      </div>

      {!hasConfigShapeErrors && childFieldGroups.length > 0 && (
        <div className="space-y-3">
          <Label className="text-sm">Child Form</Label>
          {childFieldGroups.map((group) => (
            <div key={group.id} className="space-y-2 rounded-md border bg-muted/20 p-3">
              <p className="text-xs font-medium text-muted-foreground">{group.title}</p>
              {group.fields.map(([fieldId, field]) => {
                const runtimeEvaluated =
                  conditionIsRuntimeEvaluated(
                    field.visible_when,
                    fieldMappings,
                    targetMappings,
                    childFields,
                  ) ||
                  conditionIsRuntimeEvaluated(
                    field.enabled_when,
                    fieldMappings,
                    targetMappings,
                    childFields,
                  ) ||
                  conditionIsRuntimeEvaluated(
                    field.required_when,
                    fieldMappings,
                    targetMappings,
                    childFields,
                  );
                const required = resolveFieldRequired(
                  field,
                  previewValues,
                  fieldMappings,
                  targetMappings,
                  childFields,
                );
                const visible = resolveFieldVisible(
                  field,
                  previewValues,
                  fieldMappings,
                  targetMappings,
                  childFields,
                );
                const enabled = resolveFieldEnabled(
                  field,
                  previewValues,
                  fieldMappings,
                  targetMappings,
                  childFields,
                );

                if (field.routes_to === 'related_targets') {
                  const childRole = field.role || fieldId;
                  return (
                    <RunFlowTargetMappingRow
                      key={fieldId}
                      fieldId={fieldId}
                      field={field}
                      childRole={childRole}
                      mapping={targetMappings[childRole] ?? { mode: 'child_default' }}
                      required={required}
                      visible={visible}
                      enabled={enabled}
                      runtimeEvaluated={runtimeEvaluated}
                      disabled={disabled}
                      flowTargetRoles={flowTargetRoles}
                      onChange={(mapping) => updateTargetMapping(childRole, mapping)}
                    />
                  );
                }

                return (
                  <RunFlowFieldMappingRow
                    key={fieldId}
                    fieldId={fieldId}
                    field={field}
                    mapping={fieldMappings[fieldId] ?? { mode: 'default' }}
                    required={required}
                    visible={visible}
                    enabled={enabled}
                    runtimeEvaluated={runtimeEvaluated}
                    disabled={disabled}
                    flowId={flowId}
                    nodeId={nodeId}
                    definitionOverride={definitionOverride}
                    onChange={(mapping) => updateFieldMapping(fieldId, mapping)}
                  />
                );
              })}
            </div>
          ))}
        </div>
      )}

      {!hasConfigShapeErrors && selectedFlowId && launchContract?.compiled_contract ? (
        <div className="space-y-2">
          {previewError ? <p className="text-xs text-destructive">{previewError}</p> : null}
          {previewErrors.length > 0 ? (
            <div className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2">
              <p className="text-xs font-medium text-destructive">Child form validation</p>
              <ul className="mt-1 list-disc space-y-0.5 pl-4 text-xs text-destructive">
                {previewErrors.map((error) => (
                  <li key={error}>{error}</li>
                ))}
              </ul>
            </div>
          ) : null}
          {previewWarnings.length > 0 ? (
            <div className="rounded-md border border-warning/30 bg-warning/10 px-3 py-2">
              <p className="text-xs font-medium text-warning">Runtime checks</p>
              <ul className="mt-1 list-disc space-y-0.5 pl-4 text-xs text-warning">
                {previewWarnings.map((warning) => (
                  <li key={warning}>{warning}</li>
                ))}
              </ul>
            </div>
          ) : previewLoading ? (
            <p className="text-xs text-muted-foreground">Checking child form mappings…</p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function RunFlowFieldMappingRow({
  fieldId,
  field,
  mapping,
  required,
  visible,
  enabled,
  runtimeEvaluated,
  disabled,
  flowId,
  nodeId,
  definitionOverride,
  onChange,
}: {
  fieldId: string;
  field: CompiledField;
  mapping: RunFlowFieldMapping;
  required: boolean;
  visible: boolean;
  enabled: boolean;
  runtimeEvaluated: boolean;
  disabled?: boolean;
  flowId?: string;
  nodeId?: string;
  definitionOverride?: Record<string, unknown>;
  onChange: (mapping: RunFlowFieldMapping) => void;
}) {
  const rowMuted = !visible || !enabled;
  const setMode = (mode: RunFlowFieldMappingMode) => {
    if (mode === 'default') {
      onChange({ mode: 'default' });
      return;
    }
    onChange({
      mode,
      value:
        mode === 'template'
          ? typeof mapping.value === 'string'
            ? mapping.value
            : ''
          : (mapping.value ?? defaultLiteralValueForField(field)),
    });
  };

  return (
    <div
      className={`grid grid-cols-1 gap-2 rounded-md border bg-background p-3 md:grid-cols-[190px_1fr] ${
        rowMuted ? 'opacity-60' : ''
      }`}
    >
      <div className="min-w-0 text-sm">
        <div className="flex flex-wrap items-center gap-1">
          <span className="font-medium">{field.label || fieldId}</span>
          {required && <span className="text-destructive">*</span>}
        </div>
        <p className="mt-0.5 font-mono text-[11px] text-muted-foreground">{fieldId}</p>
        {field.description ? (
          <p className="mt-1 text-xs text-muted-foreground">{field.description}</p>
        ) : null}
        {!visible ? (
          <p className="mt-1 text-xs text-muted-foreground">Hidden by child logic</p>
        ) : null}
        {visible && !enabled ? (
          <p className="mt-1 text-xs text-muted-foreground">Disabled by child logic</p>
        ) : null}
        {runtimeEvaluated ? (
          <p className="mt-1 text-xs text-warning">Graph logic is evaluated at run time.</p>
        ) : null}
      </div>
      <div className="space-y-2">
        <RunFlowModeButtons
          value={mapping.mode}
          options={FIELD_MAPPING_MODE_OPTIONS}
          disabled={disabled}
          onChange={setMode}
        />
        {mapping.mode === 'default' ? (
          <RunFlowDefaultValue field={field} />
        ) : mapping.mode === 'template' ? (
          <MappingInput
            value={typeof mapping.value === 'string' ? mapping.value : ''}
            onChange={(value) => onChange({ mode: 'template', value })}
            disabled={disabled}
            flowId={flowId}
            nodeId={nodeId}
            definitionOverride={definitionOverride}
          />
        ) : (
          <RunFlowLiteralInput
            field={field}
            value={mapping.value}
            disabled={disabled}
            onChange={(value) => onChange({ mode: 'literal', value })}
          />
        )}
      </div>
    </div>
  );
}

function RunFlowTargetMappingRow({
  fieldId,
  field,
  childRole,
  mapping,
  required,
  visible,
  enabled,
  runtimeEvaluated,
  disabled,
  flowTargetRoles,
  onChange,
}: {
  fieldId: string;
  field: CompiledField;
  childRole: string;
  mapping: RunFlowTargetMapping;
  required: boolean;
  visible: boolean;
  enabled: boolean;
  runtimeEvaluated: boolean;
  disabled?: boolean;
  flowTargetRoles: TargetRoleHint[];
  onChange: (mapping: RunFlowTargetMapping) => void;
}) {
  const rowMuted = !visible || !enabled;
  const hasParentTargets = flowTargetRoles.length > 0;
  const hasChildDefault = normalizeDeviceIdList(field.default_value).length > 0;
  // With no parent targets there is nothing to pick, and choosing the mode
  // anyway leaves an unsaveable mapping. A node already stored that way keeps
  // the option enabled so it still reads as selected.
  const modeOptions = TARGET_MAPPING_MODE_OPTIONS.map((option) =>
    option.value === 'parent_role' && !hasParentTargets && mapping.mode !== 'parent_role'
      ? { ...option, disabled: true }
      : option,
  );
  // A parent mapping must name one of this flow's current target roles. A
  // blank one was never finished; a stale one names a target field since
  // removed from this flow, which the Select cannot show and commit rejects.
  const parentRoleId = mapping.parent_role_id?.trim() ?? '';
  let parentRoleError: string | null = null;
  if (mapping.mode === 'parent_role') {
    if (!hasParentTargets) {
      parentRoleError = 'This flow has no targets to map from. Use the child default or None.';
    } else if (!parentRoleId) {
      parentRoleError = 'Select the parent target to map from.';
    } else if (!flowTargetRoles.some((role) => role.role === parentRoleId)) {
      parentRoleError = `Parent target "${parentRoleId}" is not a target of this flow. Select another.`;
    }
  }
  const setMode = (mode: RunFlowTargetMappingMode) => {
    if (mode === 'parent_role') {
      onChange({
        mode: 'parent_role',
        parent_role_id: mapping.parent_role_id || flowTargetRoles[0]?.role || '',
      });
      return;
    }
    onChange({ mode });
  };

  return (
    <div
      className={`grid grid-cols-1 gap-2 rounded-md border bg-background p-3 md:grid-cols-[190px_1fr] ${
        rowMuted ? 'opacity-60' : ''
      }`}
    >
      <div className="min-w-0 text-sm">
        <div className="flex flex-wrap items-center gap-1">
          <span className="font-medium">{childRole}</span>
          {required && <span className="text-destructive">*</span>}
        </div>
        <p className="mt-0.5 font-mono text-[11px] text-muted-foreground">{fieldId}</p>
        {field.description ? (
          <p className="mt-1 text-xs text-muted-foreground">{field.description}</p>
        ) : null}
        {!visible ? (
          <p className="mt-1 text-xs text-muted-foreground">Hidden by child logic</p>
        ) : null}
        {visible && !enabled ? (
          <p className="mt-1 text-xs text-muted-foreground">Disabled by child logic</p>
        ) : null}
        {runtimeEvaluated ? (
          <p className="mt-1 text-xs text-warning">Graph logic is evaluated at run time.</p>
        ) : null}
        <TargetDeviceDefaultBadges value={field.default_value} label="Child default" />
      </div>
      <div className="space-y-2">
        <RunFlowModeButtons
          value={mapping.mode}
          options={modeOptions}
          disabled={disabled}
          onChange={setMode}
        />
        {!hasParentTargets && mapping.mode !== 'parent_role' ? (
          <p className="text-xs text-muted-foreground">This flow has no targets to map from.</p>
        ) : null}
        {mapping.mode === 'parent_role' ? (
          <>
            <Select
              value={mapping.parent_role_id || ''}
              disabled={disabled || flowTargetRoles.length === 0}
              onValueChange={(value) => onChange({ mode: 'parent_role', parent_role_id: value })}
            >
              <SelectTrigger className="h-8 text-sm">
                <SelectValue placeholder="Parent target" />
              </SelectTrigger>
              <SelectContent>
                {flowTargetRoles.length === 0 ? (
                  <SelectItem value="__empty__" disabled>
                    No parent targets
                  </SelectItem>
                ) : (
                  flowTargetRoles.map((role) => (
                    <SelectItem key={role.role} value={role.role}>
                      {role.role}
                    </SelectItem>
                  ))
                )}
              </SelectContent>
            </Select>
            {parentRoleError ? <p className="text-xs text-destructive">{parentRoleError}</p> : null}
          </>
        ) : (
          <p className="text-xs text-muted-foreground">
            {mapping.mode === 'child_default'
              ? hasChildDefault
                ? 'No parent targets are forwarded for this target.'
                : 'The child flow has no default targets for this field.'
              : 'This child target receives no parent target mapping.'}
          </p>
        )}
      </div>
    </div>
  );
}

function RunFlowModeButtons<T extends string>({
  value,
  options,
  disabled,
  onChange,
}: {
  value: T;
  options: Array<{ value: T; label: string; disabled?: boolean }>;
  disabled?: boolean;
  onChange: (value: T) => void;
}) {
  return (
    <div className="flex flex-wrap gap-1">
      {options.map((option) => (
        <Button
          key={option.value}
          type="button"
          size="sm"
          variant={option.value === value ? 'default' : 'outline'}
          className="h-7 px-2 text-xs"
          disabled={disabled || option.disabled}
          onClick={() => onChange(option.value)}
        >
          {option.label}
        </Button>
      ))}
    </div>
  );
}

function RunFlowDefaultValue({ field }: { field: CompiledField }) {
  if (field.default_value == null || field.default_value === '') {
    return <p className="text-xs text-muted-foreground">No child default is configured.</p>;
  }
  if (field.routes_to === 'related_targets') {
    return <TargetDeviceDefaultBadges value={field.default_value} label="Child default" />;
  }
  const defaultRefs =
    field.type === 'files.repository_file' ? readFileRefs(field.default_value) : [];
  return (
    <p className="break-all rounded-md border bg-muted/30 px-2 py-1 text-xs text-muted-foreground">
      Child default:{' '}
      {defaultRefs.length > 0
        ? defaultRefs.map(formatFileRef).join(', ')
        : formatLiteralValue(field.default_value)}
    </p>
  );
}

function RunFlowLiteralInput({
  field,
  value,
  disabled,
  onChange,
}: {
  field: CompiledField;
  value: unknown;
  disabled?: boolean;
  onChange: (value: unknown) => void;
}) {
  if (field.type === 'files.repository_file') {
    // A file reference (a list when the child field takes several), limited
    // like the child's own run form field.
    const fileConfig = (field.config ?? {}) as Record<string, unknown>;
    return (
      <RepositoryFileRefPicker
        value={value}
        // null, not undefined, once the last file is removed: JSON drops an
        // undefined value, and a Literal mapping without one does not load.
        onChange={(next) => onChange(next ?? null)}
        multiple={fileConfig.multiple === true || field.multiple === true}
        repository={typeof fileConfig.repository === 'string' ? fileConfig.repository : null}
        folder={typeof fileConfig.folder === 'string' ? fileConfig.folder : null}
        disabled={disabled}
        label={field.label}
      />
    );
  }

  if (field.type === 'core.bool') {
    return (
      <BooleanSegmentedControl
        value={Boolean(value)}
        onValueChange={onChange}
        trueLabel="True"
        falseLabel="False"
        disabled={disabled}
      />
    );
  }

  if (field.option_source?.kind === 'core.static') {
    const options = (field.option_source.static_options ?? [])
      .map((option) => {
        const row = option as Record<string, unknown>;
        const optionValue = String(row.value ?? row.label ?? '');
        const optionLabel = String(row.label ?? row.value ?? '');
        return { value: optionValue, label: optionLabel };
      })
      .filter((option) => option.value !== '');

    if (field.multiple) {
      const selected = Array.isArray(value)
        ? value.map(String)
        : value != null && value !== ''
          ? [String(value)]
          : [];
      return (
        <MultiSelect
          options={options}
          selected={selected}
          onChange={(next) => onChange(next.length > 0 ? next : undefined)}
          disabled={disabled || options.length === 0}
          placeholder={options.length === 0 ? 'No options available' : 'Select values'}
          emptyMessage="No options defined for this field."
        />
      );
    }

    return (
      <select
        value={value != null ? String(value) : ''}
        disabled={disabled || options.length === 0}
        className="h-8 w-full rounded-md border border-input bg-background px-2 text-sm"
        onChange={(event) => onChange(event.target.value || undefined)}
      >
        <option value="">{options.length === 0 ? 'No options available' : 'Select value'}</option>
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    );
  }

  if (field.type === 'core.number') {
    return (
      <Input
        type="number"
        className="h-8 text-sm"
        disabled={disabled}
        value={value != null ? String(value) : ''}
        onChange={(event) => onChange(event.target.value === '' ? undefined : event.target.value)}
      />
    );
  }

  const config = (field.config ?? {}) as Record<string, unknown>;
  if (config.multiline) {
    return (
      <Textarea
        rows={3}
        className="text-sm"
        disabled={disabled}
        value={value != null ? String(value) : ''}
        onChange={(event) => onChange(event.target.value || undefined)}
      />
    );
  }

  return (
    <Input
      className="h-8 text-sm"
      disabled={disabled}
      value={value != null ? String(value) : ''}
      onChange={(event) => onChange(event.target.value || undefined)}
    />
  );
}

function defaultLiteralValueForField(field: CompiledField): unknown {
  if (field.default_value != null && field.routes_to !== 'related_targets') {
    return field.default_value;
  }
  if (field.type === 'core.bool') return false;
  if (field.multiple) return [];
  return '';
}

function formatLiteralValue(value: unknown): string {
  if (Array.isArray(value)) return value.map(String).join(', ');
  if (typeof value === 'object' && value !== null) return JSON.stringify(value);
  return String(value);
}

function MappingInput({
  value,
  onChange,
  disabled,
  flowId,
  nodeId,
  definitionOverride,
}: {
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  flowId?: string;
  nodeId?: string;
  definitionOverride?: Record<string, unknown>;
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
        nodeId={nodeId}
        definitionOverride={definitionOverride}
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

function MountedFilesField({
  field,
  data,
  flowId,
  onNodeChange,
  disabled,
}: {
  field: FieldSchema;
  data: StepNodeData;
  flowId?: string;
  onNodeChange?: (updates: Partial<StepNodeData>) => void;
  disabled?: boolean;
}) {
  const rawAttachmentsPath =
    typeof data.params?.attachments_path === 'string' ? data.params.attachments_path : '';
  const attachmentsMountPath = rawAttachmentsPath.replace(/\/+$/, '') || '/attachments';
  const readOnly = disabled || !onNodeChange;

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label className="text-sm">
        {field.label}
        {field.required && <span className="text-destructive ml-1">*</span>}
      </Label>
      <p className="text-xs text-muted-foreground">
        Flow files are copied into the container under{' '}
        <code className="font-mono">{attachmentsMountPath}</code>. Select which files are included.
      </p>
      <MountedFilesSelector
        flowId={flowId}
        value={data.mounted_files}
        onChange={(next) => onNodeChange?.({ mounted_files: next })}
        readOnly={readOnly}
      />
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

function MountedArtifactsField({
  field,
  data,
  onChange,
  stepNodes,
  disabled,
}: {
  field: FieldSchema;
  data: StepNodeData;
  onChange: (key: string, value: unknown) => void;
  stepNodes: NodeSummary[];
  disabled?: boolean;
}) {
  const rawArtifactsPath =
    typeof data.params?.artifacts_path === 'string' ? data.params.artifacts_path : '';
  const artifactsMountPath = rawArtifactsPath.replace(/\/+$/, '') || '/artifacts';

  const value = useMemo(() => {
    const rawValue = data.params?.mounted_artifacts;
    if (Array.isArray(rawValue)) {
      return rawValue.filter(
        (entry): entry is string => typeof entry === 'string' && entry.trim().length > 0,
      );
    }

    const legacyMounts = Array.isArray(data.params?.mount_step_artifacts)
      ? data.params.mount_step_artifacts
      : [];

    const legacySteps = legacyMounts.flatMap((entry) => {
      if (!entry || typeof entry !== 'object') {
        return [] as string[];
      }
      const stepId = typeof entry.step === 'string' ? entry.step.trim() : '';
      return stepId ? [stepId] : [];
    });

    return legacySteps.length > 0 ? Array.from(new Set(legacySteps)) : undefined;
  }, [
    data.params?.artifacts_path,
    data.params?.mount_step_artifacts,
    data.params?.mounted_artifacts,
  ]);

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label className="text-sm">
        {field.label}
        {field.required && <span className="ml-1 text-destructive">*</span>}
      </Label>
      <p className="text-xs text-muted-foreground">
        Upstream step artifacts are copied into the container under{' '}
        <code className="font-mono">{artifactsMountPath}</code>. Leave this at All to mount every
        upstream step artifact by default, or choose a subset.
      </p>
      <MountedArtifactsSelector
        stepNodes={stepNodes.map((node) => ({
          id: node.id,
          name: node.name || node.id,
        }))}
        value={value}
        onChange={(next) => onChange(field.key, next)}
        readOnly={disabled}
      />
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

function MountedStepOutputsField({
  field,
  data,
  onChange,
  stepNodes,
  disabled,
}: {
  field: FieldSchema;
  data: StepNodeData;
  onChange: (key: string, value: unknown) => void;
  stepNodes: NodeSummary[];
  disabled?: boolean;
}) {
  const rawStepOutputsPath =
    typeof data.params?.step_outputs_path === 'string' ? data.params.step_outputs_path : '';
  const stepOutputsMountPath = rawStepOutputsPath.replace(/\/+$/, '') || '/step_outputs';

  const value = useMemo(() => {
    const rawValue = data.params?.mounted_step_outputs;
    if (!Array.isArray(rawValue)) {
      return undefined;
    }

    return rawValue.filter(
      (entry): entry is string => typeof entry === 'string' && entry.trim().length > 0,
    );
  }, [data.params?.mounted_step_outputs]);
  const emptyStepOutputsMessage =
    'No upstream steps available yet. Step outputs from earlier steps will become selectable here.';

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label className="text-sm">
        {field.label}
        {field.required && <span className="ml-1 text-destructive">*</span>}
      </Label>
      <p className="text-xs text-muted-foreground">
        Upstream step output snapshots are copied into the container under{' '}
        <code className="font-mono">{stepOutputsMountPath}</code>. Leave this at All to mount every
        upstream predecessor step output by default, or choose a subset.
      </p>
      <MountedArtifactsSelector
        stepNodes={stepNodes.map((node) => ({
          id: node.id,
          name: node.name || node.id,
        }))}
        value={value}
        onChange={(next) => onChange(field.key, next)}
        readOnly={disabled}
        summaryNoneLabel="No step outputs"
        emptyMessage={emptyStepOutputsMessage}
        checkboxIdPrefix="mount-step-output"
      />
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

// File repository file selector field
function FileRepositoryFileSelectField({
  field,
  value,
  onChange,
  disabled,
}: {
  field: FieldSchema;
  value: string[] | string | undefined;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
}) {
  const [dialogOpen, setDialogOpen] = useState(false);
  const [selectedFiles, setSelectedFiles] = useState<Array<{ id: string; filename: string }>>([]);

  const isMultiple = field.multiple ?? true;
  // Intentional two-step memoization: normalize identity for value that may be
  // string[] | string | undefined so equivalent arrays don't trigger churn.
  const valueKey = useMemo(() => JSON.stringify(value), [value]);
  // Derive stable selected IDs from valueKey to avoid unnecessary re-renders
  // when array reference changes but contents are identical.
  const selectedValues: string[] = useMemo(
    () => (Array.isArray(value) ? value : value ? [value] : []),
    [valueKey],
  );

  // Fetch filenames for currently selected IDs to display them
  useEffect(() => {
    if (selectedValues.length === 0) {
      setSelectedFiles([]);
      return;
    }

    let cancelled = false;

    async function loadSelectedFiles() {
      try {
        const limit = 1000;
        const MAX_PAGES = 50;
        let offset = 0;
        let pageNum = 0;
        let allFiles: Array<{ id: string; filename: string }> = [];

        while (pageNum < MAX_PAGES) {
          const page = await listFilesQuery({
            limit,
            offset,
          });

          allFiles = allFiles.concat(page.map((f) => ({ id: f.id, filename: f.filename })));

          const foundIds = new Set(allFiles.map((f) => f.id));
          const allFound = selectedValues.every((id) => foundIds.has(id));
          if (allFound || page.length < limit) {
            break;
          }

          offset += limit;
          pageNum += 1;
        }

        if (cancelled) return;

        const matchedFiles = allFiles.filter((f) => selectedValues.includes(f.id));

        // If some IDs weren't found, just use the ID as the filename
        const finalFiles = selectedValues.map((id) => {
          const found = matchedFiles.find((f) => f.id === id);
          return found || { id, filename: `Unknown file (${id.substring(0, 8)}...)` };
        });

        setSelectedFiles(finalFiles);
      } catch {
        if (!cancelled) {
          // Fallback to just showing IDs
          setSelectedFiles(selectedValues.map((id) => ({ id, filename: id })));
        }
      }
    }

    loadSelectedFiles();
    return () => {
      cancelled = true;
    };
  }, [selectedValues]);

  const handleConfirm = (files: Array<{ id: string; filename: string }>) => {
    const ids = files.map((f) => f.id);
    if (isMultiple) {
      onChange(field.key, ids.length > 0 ? ids : undefined);
    } else {
      onChange(field.key, ids.length > 0 ? ids[0] : undefined);
    }
  };

  const handleRemove = (idToRemove: string) => {
    if (disabled) return;
    const newIds = selectedValues.filter((id) => id !== idToRemove);
    if (isMultiple) {
      onChange(field.key, newIds.length > 0 ? newIds : undefined);
    } else {
      onChange(field.key, undefined);
    }
  };

  return (
    <div className={`space-y-2 ${disabled ? 'opacity-60' : ''}`}>
      <Label className="text-sm">
        {field.label}
        {field.required && <span className="text-destructive ml-1">*</span>}
      </Label>

      <div className="flex flex-col gap-2">
        <Button
          type="button"
          variant="outline"
          onClick={() => setDialogOpen(true)}
          className="w-full justify-start text-left font-normal"
          disabled={disabled}
        >
          Browse File Repositories...
        </Button>

        {selectedFiles.length > 0 && (
          <div className="flex flex-col gap-1 mt-2">
            {selectedFiles.map((file) => (
              <div key={file.id} className={SELECTED_FILE_ROW_CLASS_NAME}>
                <span className="truncate mr-2" title={file.filename}>
                  {file.filename}
                </span>
                <button
                  type="button"
                  onClick={() => handleRemove(file.id)}
                  className="text-muted-foreground hover:text-destructive shrink-0"
                  disabled={disabled}
                >
                  &times;
                </button>
              </div>
            ))}
          </div>
        )}
      </div>

      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}

      <FileRepositoryFileSelectDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        onConfirm={handleConfirm}
        selectionMode={isMultiple ? 'multiple' : 'single'}
        initialSelectedIds={selectedValues}
        fileTypeFilter={field.fileTypeFilter}
      />
    </div>
  );
}

type FileRefMode = 'pick' | 'template';

const FILE_REF_MODE_OPTIONS: ReadonlyArray<{
  value: FileRefMode;
  label: string;
}> = [
  { value: 'pick', label: 'Pick file' },
  { value: 'template', label: 'Template' },
];

/**
 * A file reference: either a `{repository, path}` ref picked in the file
 * repository browser, or a template naming one at run time — typically a run
 * form field (`{{ inputs.firmware }}`) or an earlier step's output
 * (`{{ steps.fetch.output.file }}`). A string value is a template. Switching
 * modes clears the value, since neither form can show the other.
 */
function RepositoryFileRefField({
  field,
  value,
  onChange,
  disabled,
  flowId,
  nodeId,
  definitionOverride,
}: {
  field: FieldSchema;
  value: unknown;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
  flowId?: string;
  nodeId?: string;
  definitionOverride?: Record<string, unknown>;
}) {
  const valueMode: FileRefMode | null =
    typeof value === 'string' ? 'template' : readFileRefs(value).length > 0 ? 'pick' : null;
  const [mode, setMode] = useState<FileRefMode>(valueMode ?? 'pick');
  const [template, setTemplate] = useState(typeof value === 'string' ? value : '');
  const inputRef = useRef<HTMLInputElement>(null);
  const inputId = `${field.key}-template`;

  // Follow the stored value (undo, another node selected): a value of the
  // other kind switches the mode; an empty one keeps the chosen mode.
  useEffect(() => {
    if (valueMode) setMode(valueMode);
    setTemplate(typeof value === 'string' ? value : '');
  }, [value, valueMode]);

  const changeMode = (next: FileRefMode) => {
    if (next === mode) return;
    setMode(next);
    setTemplate('');
    if (value !== undefined) onChange(field.key, undefined);
  };

  const handleInsert = useCallback(
    (insertText: string) => {
      const { value: next, cursorPos } = insertAtCursor(inputRef.current, template, insertText);
      setTemplate(next);
      onChange(field.key, next || undefined);
      requestAnimationFrame(() => {
        inputRef.current?.setSelectionRange(cursorPos, cursorPos);
        inputRef.current?.focus();
      });
    },
    [template, field.key, onChange],
  );

  return (
    <div
      role="group"
      aria-label={field.label}
      className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}
    >
      <div className="flex items-center justify-between gap-2">
        <Label htmlFor={mode === 'template' ? inputId : undefined} className="text-sm">
          {field.label}
          {field.required && <span className="text-destructive ml-1">*</span>}
        </Label>
        <div className="flex items-center gap-1">
          {mode === 'template' && (
            <VariablePicker
              flowId={flowId}
              nodeId={nodeId}
              context={field.pickerContext}
              definitionOverride={definitionOverride}
              onInsert={handleInsert}
              disabled={disabled}
            />
          )}
          <ToggleButtonGroup
            label={`${field.label} source`}
            options={FILE_REF_MODE_OPTIONS}
            value={mode}
            onValueChange={changeMode}
            disabled={disabled}
          />
        </div>
      </div>
      {mode === 'pick' ? (
        <RepositoryFileRefPicker
          value={value}
          onChange={(next) => onChange(field.key, next)}
          multiple={false}
          disabled={disabled}
        />
      ) : (
        <Input
          ref={inputRef}
          id={inputId}
          className="font-mono"
          value={template}
          onChange={(e) => setTemplate(e.target.value)}
          onBlur={() => onChange(field.key, template.trim() || undefined)}
          placeholder={field.placeholder ?? '{{ inputs.firmware }}'}
          disabled={disabled}
        />
      )}
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

// Text field
function TextField({
  field,
  value,
  onChange,
  disabled,
  flowId,
  nodeId,
  definitionOverride,
}: {
  field: FieldSchema;
  value: unknown;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
  flowId?: string;
  nodeId?: string;
  definitionOverride?: Record<string, unknown>;
}) {
  // A setting that takes text or a list, or any JSON, may hold an object or a
  // list from the flow's YAML: show it as JSON and keep it one.
  const storedText = isStructured(value) ? JSON.stringify(value) : String(value ?? '');
  const [localValue, setLocalValue] = useState(storedText);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setLocalValue(storedText);
  }, [storedText]);

  const save = useCallback(
    (text: string) => {
      if (isStructured(value)) {
        if (text !== storedText) onChange(field.key, parseStructured(text) ?? (text || undefined));
        return;
      }
      onChange(field.key, text || undefined);
    },
    [value, storedText, field.key, onChange],
  );

  const handleInsert = useCallback(
    (insertText: string) => {
      const { value: newVal, cursorPos } = insertAtCursor(inputRef.current, localValue, insertText);
      setLocalValue(newVal);
      save(newVal);
      // Restore cursor after React re-render
      requestAnimationFrame(() => {
        inputRef.current?.setSelectionRange(cursorPos, cursorPos);
        inputRef.current?.focus();
      });
    },
    [localValue, save],
  );

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <div className="flex items-center justify-between">
        <Label htmlFor={field.key} className="text-sm">
          {field.label}
          {field.required && <span className="text-destructive ml-1">*</span>}
        </Label>
        <VariablePicker
          flowId={flowId}
          nodeId={nodeId}
          context={field.pickerContext}
          definitionOverride={definitionOverride}
          onInsert={handleInsert}
          disabled={disabled}
        />
      </div>
      <Input
        ref={inputRef}
        id={field.key}
        value={localValue}
        onChange={(e) => setLocalValue(e.target.value)}
        onBlur={() => save(localValue)}
        placeholder={field.placeholder}
        disabled={disabled}
      />
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

/** A whole number as a number. One too large to hold exactly stays as typed, not rounded. */
function wholeNumberOrText(line: string): number | string {
  return /^-?\d+$/.test(line) && Number.isSafeInteger(Number(line)) ? Number(line) : line;
}

// Textarea field
function TextareaField({
  field,
  value,
  onChange,
  disabled,
  flowId,
  nodeId,
  definitionOverride,
}: {
  field: FieldSchema;
  value: unknown;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
  flowId?: string;
  nodeId?: string;
  definitionOverride?: Record<string, unknown>;
}) {
  // Convert stored value to display string
  const toDisplayString = (v: unknown): string => {
    // A list or a map this field does not edit line by line is shown as JSON.
    // A plain text area gets one too: a setting that takes any JSON (an HTTP
    // step's JSON body) may hold an object from the flow's YAML.
    if (isStructured(v) && (field.type === 'json' || field.type === 'textarea')) {
      return JSON.stringify(v, null, 2);
    }
    if (Array.isArray(v)) return v.join('\n');
    if (isStructured(v)) {
      // Record<string,string> → KEY=VALUE lines
      return Object.entries(v)
        .map(([k, val]) => `${k}=${val}`)
        .join('\n');
    }
    return String(v ?? '');
  };

  const stringValue = toDisplayString(value);
  const [localValue, setLocalValue] = useState(stringValue);
  const [envParseWarning, setEnvParseWarning] = useState<string | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    setLocalValue(toDisplayString(value));
    setEnvParseWarning(null);
  }, [value]);

  const handleInsert = useCallback(
    (insertText: string) => {
      const { value: newVal, cursorPos } = insertAtCursor(
        textareaRef.current,
        localValue,
        insertText,
      );
      setLocalValue(newVal);
      // For commands/env-vars, only update localValue; defer onChange to handleBlur
      // to avoid silent normalization (dropping blank lines/malformed entries).
      if (!DEFERRED_PARSE_TYPES.has(field.type) && !isStructured(value)) {
        onChange(field.key, newVal || undefined);
      }
      requestAnimationFrame(() => {
        textareaRef.current?.focus();
        textareaRef.current?.setSelectionRange(cursorPos, cursorPos);
      });
    },
    [localValue, value, field.key, field.type, onChange],
  );

  const handleBlur = () => {
    if (!localValue.trim()) {
      onChange(field.key, undefined);
      return;
    }
    // For commands type, split into array
    if (field.type === 'commands') {
      // Preserve blank lines verbatim: they're used to send a bare Enter
      // (e.g. to confirm interactive prompts like "Proceed with reload?").
      const lines = localValue.split('\n').map((l) => l.trimEnd());
      onChange(field.key, lines.length > 0 ? lines : undefined);
    } else if (field.type === 'lines') {
      const lines = localValue
        .split('\n')
        .map((l) => l.trim())
        .filter(Boolean)
        .map((l) => (field.integerItems ? wholeNumberOrText(l) : l));
      onChange(field.key, lines.length > 0 ? lines : undefined);
    } else if (field.type === 'env-vars' || field.type === 'key-value') {
      // Parse KEY=VALUE lines into Record<string,string>
      const record: Record<string, string> = {};
      const malformedLines: string[] = [];
      for (const line of localValue.split('\n')) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        const eqIdx = trimmed.indexOf('=');
        const key = eqIdx > 0 ? trimmed.slice(0, eqIdx).trim() : '';
        // An environment variable needs a shell-safe name; a key-value map
        // (Jira statuses, for example) takes any name.
        const hasValidKey =
          field.type === 'key-value' ? key.length > 0 : /^[A-Za-z_][A-Za-z0-9_]*$/.test(key);
        if (eqIdx > 0 && hasValidKey) {
          record[key] = trimmed.slice(eqIdx + 1);
        } else {
          malformedLines.push(trimmed);
        }
      }
      if (malformedLines.length > 0) {
        const malformedPreview = malformedLines.slice(0, 2).join(', ');
        const malformedSuffix = malformedLines.length > 2 ? '…' : '';
        const lineKind = field.type === 'key-value' ? 'name=value' : 'env';
        setEnvParseWarning(
          `Ignored malformed ${lineKind} line(s): ${malformedPreview}${malformedSuffix}`,
        );
      } else {
        setEnvParseWarning(null);
      }
      onChange(field.key, Object.keys(record).length > 0 ? record : undefined);
    } else if (field.type === 'json' || isStructured(value)) {
      // Text that is not JSON is kept as typed, so nothing is lost; a JSON field says so.
      if (localValue !== stringValue || typeof value === 'string') {
        onChange(field.key, parseStructured(localValue) ?? localValue);
      }
    } else {
      onChange(field.key, localValue || undefined);
    }
  };

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <div className="flex items-center justify-between">
        <Label htmlFor={field.key} className="text-sm">
          {field.label}
          {field.required && <span className="text-destructive ml-1">*</span>}
        </Label>
        <VariablePicker
          flowId={flowId}
          nodeId={nodeId}
          context={field.pickerContext}
          definitionOverride={definitionOverride}
          onInsert={handleInsert}
          disabled={disabled}
        />
      </div>
      <Textarea
        ref={textareaRef}
        id={field.key}
        value={localValue}
        onChange={(e) => setLocalValue(e.target.value)}
        onBlur={handleBlur}
        placeholder={field.placeholder}
        className="min-h-20 font-mono text-xs"
        rows={field.rows ?? 3}
        disabled={disabled}
      />
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
      {envParseWarning && <p className="text-xs text-warning">{envParseWarning}</p>}
      {field.type === 'json' && typeof value === 'string' && value.trim() !== '' && (
        <p className="text-xs text-destructive">
          This is text, not JSON, so the step will not accept it. Write it like{' '}
          {'{"name": "value"}'}.
        </p>
      )}
    </div>
  );
}

// Inline files structured editor
function InlineFilesField({
  field,
  value,
  onChange,
  disabled,
}: {
  field: FieldSchema;
  value: Array<{ path: string; content: string }> | undefined;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
}) {
  const files = useMemo(() => value ?? [], [value]);
  const rowCounter = useRef(0);
  const [rowIds, setRowIds] = useState<string[]>([]);

  useEffect(() => {
    setRowIds((prev) => {
      if (prev.length === files.length) return prev;
      if (prev.length > files.length) return prev.slice(0, files.length);
      const next = [...prev];
      while (next.length < files.length) {
        rowCounter.current += 1;
        next.push(`inline-file-row-${rowCounter.current}`);
      }
      return next;
    });
  }, [files.length]);

  const addFile = useCallback(() => {
    rowCounter.current += 1;
    setRowIds((prev) => [...prev, `inline-file-row-${rowCounter.current}`]);
    onChange(field.key, [...files, { path: '', content: '' }]);
  }, [field.key, files, onChange]);

  const removeFile = useCallback(
    (index: number) => {
      setRowIds((prev) => prev.filter((_, i) => i !== index));
      const updated = files.filter((_, i) => i !== index);
      onChange(field.key, updated.length > 0 ? updated : undefined);
    },
    [field.key, files, onChange],
  );

  const updateFile = useCallback(
    (index: number, key: 'path' | 'content', val: string) => {
      const updated = files.map((f, i) => (i === index ? { ...f, [key]: val } : f));
      onChange(field.key, updated);
    },
    [field.key, files, onChange],
  );

  return (
    <div className={`space-y-2 ${disabled ? 'opacity-60' : ''}`}>
      <div className="flex items-center justify-between">
        <Label className="text-sm">
          {field.label}
          {field.required && <span className="text-destructive ml-1">*</span>}
        </Label>
        <Button type="button" variant="ghost" size="sm" onClick={addFile} disabled={disabled}>
          <Plus className="mr-1 h-3 w-3" />
          Add File
        </Button>
      </div>
      {files.length === 0 && (
        <p className="text-xs text-muted-foreground italic">
          No inline files. Click "Add File" to provision files into the container.
        </p>
      )}
      {files.map((file, index) => (
        <div
          key={rowIds[index] ?? `${file.path}-${file.content}`}
          className="rounded-md border border-border bg-muted/30 p-2 space-y-1.5"
        >
          <div className="flex items-center gap-2">
            <Input
              value={file.path}
              onChange={(e) => updateFile(index, 'path', e.target.value)}
              placeholder="scripts/run.sh"
              className="h-7 text-xs font-mono flex-1"
              disabled={disabled}
              aria-label={`File path for file ${index + 1}`}
            />
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 w-7 p-0 text-muted-foreground hover:text-destructive"
              onClick={() => removeFile(index)}
              disabled={disabled}
              aria-label={`Remove file ${file.path || index + 1}`}
            >
              <Trash2 className="h-3.5 w-3.5" />
            </Button>
          </div>
          <Textarea
            value={file.content}
            onChange={(e) => updateFile(index, 'content', e.target.value)}
            placeholder={'#!/bin/bash\necho "hello world"'}
            className="min-h-16 font-mono text-xs"
            rows={4}
            disabled={disabled}
          />
        </div>
      ))}
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

/** One question a CLI command may ask, and the answer to send (netcli.execute ``prompts``). */
interface CliPromptEntry {
  command?: string;
  expect: string;
  answer?: string;
  repeat?: boolean;
}

// The questions a CLI step answers: one row per entry. Empty strings are
// kept as they are: an empty command applies to every command and an empty
// answer sends Enter alone.
function CliPromptsField({
  field,
  value,
  onChange,
  disabled,
}: {
  field: FieldSchema;
  value: CliPromptEntry[] | undefined;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
}) {
  const entries = useMemo(() => (Array.isArray(value) ? value : []), [value]);
  const rowCounter = useRef(0);
  const [rowIds, setRowIds] = useState<string[]>([]);

  useEffect(() => {
    setRowIds((prev) => {
      if (prev.length === entries.length) return prev;
      if (prev.length > entries.length) return prev.slice(0, entries.length);
      const next = [...prev];
      while (next.length < entries.length) {
        rowCounter.current += 1;
        next.push(`cli-prompt-row-${rowCounter.current}`);
      }
      return next;
    });
  }, [entries.length]);

  const addEntry = useCallback(() => {
    rowCounter.current += 1;
    setRowIds((prev) => [...prev, `cli-prompt-row-${rowCounter.current}`]);
    onChange(field.key, [...entries, { command: '', expect: '', answer: '' }]);
  }, [field.key, entries, onChange]);

  const removeEntry = useCallback(
    (index: number) => {
      setRowIds((prev) => prev.filter((_, i) => i !== index));
      const updated = entries.filter((_, i) => i !== index);
      onChange(field.key, updated.length > 0 ? updated : undefined);
    },
    [field.key, entries, onChange],
  );

  const updateEntry = useCallback(
    (index: number, patch: Partial<CliPromptEntry>) => {
      const updated = entries.map((entry, i) => (i === index ? { ...entry, ...patch } : entry));
      onChange(field.key, updated);
    },
    [field.key, entries, onChange],
  );

  return (
    <div className={`space-y-2 ${disabled ? 'opacity-60' : ''}`}>
      <div className="flex items-center justify-between">
        <Label className="text-sm">
          {field.label}
          {field.required && <span className="text-destructive ml-1">*</span>}
        </Label>
        <Button type="button" variant="ghost" size="sm" onClick={addEntry} disabled={disabled}>
          <Plus className="mr-1 h-3 w-3" />
          Add Answer
        </Button>
      </div>
      {entries.length === 0 && (
        <p className="text-xs text-muted-foreground italic">
          No answers. Commands that ask a question wait until their timeout.
        </p>
      )}
      {entries.map((entry, index) => {
        const row = index + 1;
        return (
          <div
            key={rowIds[index] ?? `cli-prompt-${index}`}
            role="group"
            aria-label={`Answer ${row}`}
            className="rounded-md border border-border bg-muted/30 p-2 space-y-1"
          >
            <span
              aria-hidden="true"
              className="block text-[11px] font-medium text-muted-foreground"
            >
              Command pattern
            </span>
            <div className="flex items-center gap-2">
              <Input
                value={entry.command ?? ''}
                onChange={(e) => updateEntry(index, { command: e.target.value })}
                placeholder="^delete   (empty: every command)"
                className="h-7 text-xs font-mono flex-1"
                disabled={disabled}
                aria-label={`Command pattern of answer ${row}`}
              />
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 w-7 p-0 text-muted-foreground hover:text-destructive"
                onClick={() => removeEntry(index)}
                disabled={disabled}
                aria-label={`Remove answer ${row}`}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </Button>
            </div>
            <span
              aria-hidden="true"
              className="block text-[11px] font-medium text-muted-foreground"
            >
              Question
            </span>
            <Input
              value={entry.expect ?? ''}
              onChange={(e) => updateEntry(index, { expect: e.target.value })}
              placeholder="\[confirm\]   (matched against the last line)"
              className="h-7 text-xs font-mono"
              disabled={disabled}
              aria-label={`Question of answer ${row}`}
            />
            <span
              aria-hidden="true"
              className="block text-[11px] font-medium text-muted-foreground"
            >
              Answer
            </span>
            <div className="flex items-center gap-2">
              <Input
                value={entry.answer ?? ''}
                onChange={(e) => updateEntry(index, { answer: e.target.value })}
                placeholder="Empty: Enter alone"
                className="h-7 text-xs font-mono flex-1"
                disabled={disabled}
                aria-label={`Answer ${row} text`}
              />
              <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
                <Checkbox
                  checked={entry.repeat === true}
                  onCheckedChange={(checked) => updateEntry(index, { repeat: checked === true })}
                  disabled={disabled}
                  aria-label={`Answer ${row} every time`}
                />
                Every time
              </label>
            </div>
          </div>
        );
      })}
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
      <FieldHelpLink topic={field.helpTopic} />
    </div>
  );
}

function NumberField({
  field,
  value,
  onChange,
  disabled,
}: {
  field: FieldSchema;
  value: number | undefined;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
}) {
  const [localValue, setLocalValue] = useState(value?.toString() ?? '');

  useEffect(() => {
    setLocalValue(value?.toString() ?? '');
  }, [value]);

  const handleBlur = () => {
    const trimmed = localValue.trim();
    if (!trimmed) {
      onChange(field.key, undefined);
      return;
    }
    const num = parseFloat(trimmed);
    if (!isNaN(num)) {
      onChange(field.key, num);
    }
  };

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label htmlFor={field.key} className="text-sm">
        {field.label}
        {field.required && <span className="text-destructive ml-1">*</span>}
      </Label>
      <Input
        id={field.key}
        type="number"
        value={localValue}
        onChange={(e) => setLocalValue(e.target.value)}
        onBlur={handleBlur}
        placeholder={field.placeholder}
        min={field.min}
        max={field.max}
        step={field.step}
        disabled={disabled}
      />
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

// Checkbox field
function CheckboxField({
  field,
  value,
  onChange,
  disabled,
}: {
  field: FieldSchema;
  value: boolean | undefined;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
}) {
  const checked = value ?? (field.defaultValue as boolean) ?? false;

  return (
    <div className={`space-y-2 space-x-2 ${disabled ? 'opacity-60 pointer-events-none' : ''}`}>
      <Label className="text-sm">{field.label}</Label>
      <BooleanSegmentedControl
        value={checked}
        onValueChange={(val) => {
          if (!disabled) onChange(field.key, val);
        }}
        trueLabel="Yes"
        falseLabel="No"
        ariaLabel={field.label}
      />
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
      <FieldHelpLink topic={field.helpTopic} />
    </div>
  );
}

function EvidenceOutputSelectField({
  field,
  data,
  onPatch,
  stepNodes,
  disabled,
}: {
  field: FieldSchema;
  data: StepNodeData;
  onPatch: (patch: Record<string, unknown>) => void;
  stepNodes: NodeSummary[];
  disabled?: boolean;
}) {
  const params = data.params ?? {};
  const evidenceStepId = getStringParam(params, 'artifact_step_id');
  const selectedStep = stepNodes.find(
    (node) => node.id === evidenceStepId && node.handler === 'netcli.collect_evidence',
  );
  const targets = useMemo(
    () => getRoleTargets(selectedStep?.target_selectors),
    [selectedStep?.target_selectors],
  );
  const commands = useMemo(
    () => Array.from(new Set(getStringListParam(selectedStep?.params, 'commands'))),
    [selectedStep?.params],
  );
  const options = useMemo(
    () =>
      targets.flatMap((target) =>
        commands.map((command) => ({
          value: evidenceOutputValue(target, command),
          label: `${target} / ${command}`,
        })),
      ),
    [commands, targets],
  );
  const currentTarget = getStringParam(params, 'target_role');
  const currentCommand = getStringParam(params, 'command');
  const currentValue =
    currentTarget && currentCommand ? evidenceOutputValue(currentTarget, currentCommand) : '';

  useEffect(() => {
    if (!currentTarget && !currentCommand) {
      return;
    }
    const currentIsValid = options.some((option) => option.value === currentValue);
    if (currentIsValid) {
      return;
    }
    onPatch({ target_role: undefined, command: undefined });
  }, [currentCommand, currentTarget, currentValue, onPatch, options]);

  let emptyMessage = 'Select an evidence step first.';
  if (selectedStep && targets.length === 0) {
    emptyMessage = 'Selected evidence step has no named targets.';
  } else if (selectedStep && commands.length === 0) {
    emptyMessage = 'Selected evidence step has no commands.';
  }

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label htmlFor={field.key} className="text-sm">
        {field.label}
        {field.required && <span className="text-destructive ml-1">*</span>}
      </Label>
      <Select
        value={currentValue || '_none_'}
        onValueChange={(value) => {
          if (value === '_none_') {
            onPatch({ target_role: undefined, command: undefined });
            return;
          }
          const parsed = parseEvidenceOutputValue(value);
          if (!parsed) {
            return;
          }
          const [target, command] = parsed;
          // One update for both keys: two onChange calls would each start
          // from the same old params and the second would drop target_role.
          onPatch({ target_role: target, command });
        }}
        disabled={disabled || !selectedStep || options.length === 0}
      >
        <SelectTrigger id={field.key}>
          <SelectValue placeholder="Select target and command" />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="_none_" disabled>
            {options.length === 0 ? emptyMessage : 'Select target and command'}
          </SelectItem>
          {options.map((option) => (
            <SelectItem key={option.value} value={option.value}>
              {option.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {options.length === 0 ? (
        <p className="text-xs text-muted-foreground italic">{emptyMessage}</p>
      ) : field.helperText ? (
        <p className="text-xs text-muted-foreground">{field.helperText}</p>
      ) : null}
    </div>
  );
}

// Step select field - select from available step nodes
function StepSelectField({
  field,
  value,
  onChange,
  stepNodes,
  disabled,
}: {
  field: FieldSchema;
  value: string | undefined;
  onChange: (key: string, value: unknown) => void;
  stepNodes: NodeSummary[];
  disabled?: boolean;
}) {
  const currentValue = value ?? '';
  const options = useMemo(
    () =>
      field.stepHandlerFilter
        ? stepNodes.filter((node) => node.handler === field.stepHandlerFilter)
        : stepNodes,
    [field.stepHandlerFilter, stepNodes],
  );

  useEffect(() => {
    if (currentValue && !options.some((node) => node.id === currentValue)) {
      onChange(field.key, undefined);
    }
  }, [currentValue, field.key, onChange, options]);

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label htmlFor={field.key} className="text-sm">
        {field.label}
        {field.required && <span className="text-destructive ml-1">*</span>}
      </Label>
      <Select
        value={currentValue || '_none_'}
        onValueChange={(val) => onChange(field.key, val === '_none_' ? undefined : val)}
        disabled={disabled}
      >
        <SelectTrigger>
          <SelectValue placeholder={field.placeholder ?? 'Select step...'} />
        </SelectTrigger>
        <SelectContent>
          {!field.required && (
            <SelectItem value="_none_">{field.placeholder ?? 'Select step...'}</SelectItem>
          )}
          {options.map((node) => (
            <SelectItem key={node.id} value={node.id}>
              {node.name || node.id}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
      {options.length === 0 && (
        <p className="text-xs text-muted-foreground italic">
          {field.stepHandlerFilter ? 'No matching steps available' : 'No other steps available'}
        </p>
      )}
    </div>
  );
}

// Select field
function SelectField({
  field,
  value,
  onChange,
  disabled,
}: {
  field: FieldSchema;
  value: string | undefined;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
}) {
  const options = field.options ?? [];
  const currentValue = value ?? (field.defaultValue as string) ?? '';

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label htmlFor={field.key} className="text-sm">
        {field.label}
        {field.required && <span className="text-destructive ml-1">*</span>}
      </Label>
      <Select
        value={currentValue || '_none_'}
        onValueChange={(val) => onChange(field.key, val === '_none_' ? undefined : val)}
        disabled={disabled}
      >
        <SelectTrigger>
          <SelectValue placeholder={field.placeholder ?? 'Select...'} />
        </SelectTrigger>
        <SelectContent>
          {!field.required && <SelectItem value="_none_">None</SelectItem>}
          {options.map((opt) => (
            <SelectItem key={opt.value} value={opt.value}>
              {opt.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

// Destination select field - fetches from API
function DestinationSelectField({
  field,
  value,
  onChange,
  disabled,
}: {
  field: FieldSchema;
  value: string | undefined;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
}) {
  const [destinations, setDestinations] = useState<{ id: string; name: string }[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);

  useEffect(() => {
    listNotificationDestinations()
      .then((data) => {
        setDestinations(data.map((d) => ({ id: d.id, name: d.name })));
        setError(false);
        setLoading(false);
      })
      .catch(() => {
        setError(true);
        setLoading(false);
      });
  }, []);

  const currentValue = value ?? '';

  if (error) {
    return (
      <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
        <Label htmlFor={field.key} className="text-sm">
          {field.label}
          {field.required && <span className="text-destructive ml-1">*</span>}
        </Label>
        <p className="text-sm text-destructive">Failed to load destinations</p>
      </div>
    );
  }

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label htmlFor={field.key} className="text-sm">
        {field.label}
        {field.required && <span className="text-destructive ml-1">*</span>}
      </Label>
      <Select
        value={currentValue || '_none_'}
        onValueChange={(val) => onChange(field.key, val === '_none_' ? undefined : val)}
        disabled={loading || disabled}
      >
        <SelectTrigger>
          <SelectValue
            placeholder={loading ? 'Loading destinations...' : (field.placeholder ?? 'Select...')}
          />
        </SelectTrigger>
        <SelectContent>
          {!field.required && (
            <SelectItem value="_none_">{field.placeholder ?? 'Select destination...'}</SelectItem>
          )}
          {destinations.map((d) => (
            <SelectItem key={d.id} value={d.id}>
              {d.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

// Target multi-select field - select from flow's targets
function RoleSelectField({
  field,
  data,
  flowTargetRoles,
  onTargetingChange,
  disabled,
}: {
  field: FieldSchema;
  data: StepNodeData;
  flowTargetRoles: TargetRoleHint[];
  onTargetingChange?: (selectors: Array<Record<string, unknown>>) => void;
  disabled?: boolean;
}) {
  const normalizedFlowRoles = useMemo(() => {
    const deduped = new Map<string, string | null | undefined>();

    for (const role of flowTargetRoles) {
      const normalizedRole = role.role.trim();
      if (!normalizedRole) {
        continue;
      }
      if (!deduped.has(normalizedRole)) {
        deduped.set(normalizedRole, role.description);
      }
    }

    return Array.from(deduped.entries()).map(([normalizedRole, description]) => ({
      normalizedRole,
      description: description ?? undefined,
    }));
  }, [flowTargetRoles]);

  const availableRoleSet = useMemo(
    () => new Set(normalizedFlowRoles.map((role) => role.normalizedRole)),
    [normalizedFlowRoles],
  );

  // Extract currently selected roles from target_selectors
  const selectedRoles = useMemo(
    () => selectedRoleNames(data.target_selectors).filter((role) => availableRoleSet.has(role)),
    [data.target_selectors, availableRoleSet],
  );
  // Roles narrowed to the devices a value names (role_member selectors).
  const roleDevices = useMemo(
    () => roleDeviceValueLists(data.target_selectors),
    [data.target_selectors],
  );

  const handleRoleToggle = (role: string) => {
    if (!onTargetingChange || disabled) return;

    const currentSelectors = data.target_selectors || [];
    const otherSelectors = currentSelectors.filter((s) => !isRoleSelector(s));

    // A step that takes one target swaps its role instead of adding one.
    const newRoles = toggleRole(selectedRoles, role, field.multiple !== false);

    // Build new selectors array; a role that stays keeps its own selectors.
    onTargetingChange([...roleSelectorsFor(currentSelectors, newRoles), ...otherSelectors]);
  };

  const handleRoleDeviceChange = (role: string, device: string) => {
    if (!onTargetingChange || disabled) return;
    onTargetingChange(withRoleDevice(data.target_selectors, role, device));
  };

  // If no flow targets are defined, show a message
  if (normalizedFlowRoles.length === 0) {
    return (
      <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
        <Label className="text-sm">
          {field.label}
          {field.required && <span className="text-destructive ml-1">*</span>}
        </Label>
        <p className="text-xs text-muted-foreground italic">
          No targets defined. Add a Device target field in the Form tab first.
        </p>
      </div>
    );
  }

  return (
    <div className={`space-y-2 ${disabled ? 'opacity-60 pointer-events-none' : ''}`}>
      <Label className="text-sm">
        {field.label}
        {field.required && <span className="text-destructive ml-1">*</span>}
        {selectedRoles.length > 0 && (
          <span className="ml-2 text-xs text-muted-foreground">
            ({selectedRoles.length} selected)
          </span>
        )}
      </Label>
      <div className="flex flex-wrap gap-2">
        {normalizedFlowRoles.map((role) => {
          const isSelected = selectedRoles.includes(role.normalizedRole);
          return (
            <button
              key={role.normalizedRole}
              type="button"
              onClick={() => handleRoleToggle(role.normalizedRole)}
              className={`
                px-3 py-1.5 rounded-md text-sm border transition-colors
                ${
                  isSelected
                    ? 'bg-primary text-primary-foreground border-primary'
                    : 'bg-background text-foreground border-border hover:bg-muted'
                }
              `}
              title={role.description || role.normalizedRole}
              disabled={disabled}
            >
              {role.normalizedRole}
            </button>
          );
        })}
      </div>
      {selectedRoles.map((role) => (
        <RoleDeviceInput
          key={role}
          role={role}
          value={roleDevices[role]?.[0] ?? ''}
          moreValues={roleDevices[role]?.slice(1) ?? []}
          onChange={(device) => handleRoleDeviceChange(role, device)}
          disabled={disabled}
        />
      ))}
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

// Narrow one selected role to the devices a value names when the step runs:
// a device name or id, or a template such as {{ loop.item }} in a for-each
// loop. Blank targets every device of the role.
function RoleDeviceInput({
  role,
  value,
  moreValues,
  onChange,
  disabled,
}: {
  role: string;
  value: string;
  /** Further `role_member` values of the role, set outside the editor. */
  moreValues: string[];
  onChange: (device: string) => void;
  disabled?: boolean;
}) {
  const inputId = `role-device-${role}`;
  return (
    <div className="space-y-1 rounded-md border border-border p-2">
      <div className="flex items-center justify-between gap-2">
        <Label htmlFor={inputId} className="text-xs">
          Devices of {role}
        </Label>
        {value.trim() !== LOOP_ITEM_DEVICE && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 px-2 text-xs"
            onClick={() => onChange(LOOP_ITEM_DEVICE)}
            disabled={disabled}
          >
            Use loop item
          </Button>
        )}
      </div>
      <Input
        id={inputId}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder="All devices of the role"
        className="h-8 font-mono text-xs"
        disabled={disabled}
      />
      <p className="text-xs text-muted-foreground">
        {value.trim()
          ? `Each run of this step targets only the ${role} devices this names. A device outside ${role} fails the step.`
          : 'Leave empty for every device of the role, or name one: a device name, or a template such as {{ loop.item }} in a for-each loop.'}
      </p>
      {moreValues.length > 0 && (
        <p className="text-xs text-muted-foreground">
          {value.trim()
            ? 'It also targets the devices these further values name, set in YAML: '
            : 'Clearing the value targets the whole role and drops these further values, set in YAML: '}
          <span className="font-mono">{moreValues.join(', ')}</span>
        </p>
      )}
    </div>
  );
}

// Roles a step carries on a handler that takes none (see
// withStrandedTargetFields): listed so they can be removed, never added to.
function RemovableRoleTargetsField({
  field,
  data,
  onTargetingChange,
  disabled,
}: {
  field: FieldSchema;
  data: StepNodeData;
  onTargetingChange?: (selectors: Array<Record<string, unknown>>) => void;
  disabled?: boolean;
}) {
  const roles = getRoleTargets(data.target_selectors);

  const handleRemove = (role: string) => {
    if (!onTargetingChange || disabled) return;
    onTargetingChange(
      (data.target_selectors ?? []).filter(
        (selector) =>
          !isRoleSelector(selector) ||
          typeof selector.role !== 'string' ||
          selector.role.trim() !== role,
      ),
    );
  };

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label className="text-sm">{field.label}</Label>
      <div className="flex flex-wrap gap-1">
        {roles.map((role) => (
          <Badge key={role} variant="secondary" className="gap-1">
            {role}
            <button
              type="button"
              aria-label={`Remove target ${role}`}
              onClick={() => handleRemove(role)}
              disabled={disabled}
            >
              <X className="h-3 w-3 hover:text-destructive" />
            </button>
          </Badge>
        ))}
      </div>
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}

// IP target field - writes to target_selectors
function IPTargetField({
  field,
  data,
  onTargetingChange,
  disabled,
}: {
  field: FieldSchema;
  data: StepNodeData;
  onTargetingChange?: (selectors: Array<Record<string, unknown>>) => void;
  disabled?: boolean;
}) {
  // Extract current IP targets from target_selectors
  const currentIPs = useMemo(() => {
    const selectors = data.target_selectors || [];
    const ipSelectors = selectors.filter((s) => (s as { type: string }).type === 'ip') as Array<{
      addresses?: string[];
    }>;
    return ipSelectors.flatMap((s) => s.addresses || []);
  }, [data.target_selectors]);

  const handleChange = (ips: string[]) => {
    if (!onTargetingChange) return;

    const currentSelectors = data.target_selectors || [];
    const otherSelectors = currentSelectors.filter((s) => (s as { type: string }).type !== 'ip');

    // Build new selectors array
    const ipSelector = ips.length > 0 ? [{ type: 'ip', addresses: ips }] : [];
    onTargetingChange([...otherSelectors, ...ipSelector]);
  };

  return (
    <div className={`space-y-1.5 ${disabled ? 'opacity-60' : ''}`}>
      <Label htmlFor={field.key} className="text-sm">
        {field.label}
        {field.required && <span className="text-destructive ml-1">*</span>}
      </Label>
      <ChipInput
        id={field.key}
        values={currentIPs}
        onChange={handleChange}
        validate={ipChipValidator}
        placeholder={field.placeholder}
        disabled={disabled}
      />
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}
