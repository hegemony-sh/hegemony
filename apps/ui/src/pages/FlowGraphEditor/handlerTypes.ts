// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Server-driven handler schemas for the flow editor.
 *
 * Handler types (metadata + pydantic config models as JSON schema) come from
 * GET /flows/step-handler-types — the single source of truth, replacing the
 * hand-maintained handlerSchemas.ts. This module adapts each handler's
 * config_schema (properties + x_widget / x_show_when / x_hide_when /
 * x_disabled_when extensions) into the editor's FieldSchema shape rendered by
 * GraphSchemaField, and appends the targeting fields derived from the
 * handler's targeting metadata.
 */
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useMemo } from 'react';
import { fetchStepHandlerTypes } from '@/api/client';
import type { StepHandlerTypeInfo } from '@/api/contract';

// ─────────────────────────────────────────────────────────────────────────────
// Field Types (rendered by GraphSchemaField)
// ─────────────────────────────────────────────────────────────────────────────

export type FieldType =
  | 'text'
  | 'textarea'
  | 'number'
  | 'checkbox'
  | 'select'
  | 'mounted-files' // Step-level flow attachment selection (mounted_files)
  | 'mounted-artifacts' // Step-level upstream artifact selection (params.mounted_artifacts)
  | 'mounted-step-outputs' // Step-level upstream step output selection (params.mounted_step_outputs)
  | 'repository-file-select' // Select file repository files (single or multi)
  | 'git-sources' // Folders of registered Git repositories a run pins (sources)
  | 'repository-file-ref' // A {repository, path} file reference, or a template such as {{ inputs.firmware }}
  | 'step-select' // Select from other steps in flow
  | 'destination-select' // Select notification destination
  | 'commands' // Textarea that parses into string[]
  | 'env-vars' // Textarea that parses KEY=VALUE lines into Record<string,string>
  | 'key-value' // Like env-vars, but a key is any text before the first '=' (e.g. "Ready for Change")
  | 'lines' // Textarea, one value per line, saved as string[] (blank lines dropped)
  | 'json' // Textarea holding an object or a list as JSON
  | 'inline-files' // Structured editor for {path, content}[] inline files
  | 'cli-prompts' // Structured editor for the {command, expect, answer, repeat}[] a CLI step answers
  | 'run-flow' // Configure a nested flow launch
  | 'ip-list' // Comma-separated IPs
  | 'role-select' // Multi-select from flow's targets
  | 'evidence-output-select'; // Select target+command output from a collect_evidence step

export interface SelectOption {
  value: string;
  label: string;
}

export interface FieldSchema {
  /** Field key used by the schema renderer (usually step.params; some field types target other step data) */
  key: string;
  /** Display label */
  label: string;
  /** Field type */
  type: FieldType;
  /** Placeholder text */
  placeholder?: string;
  /** Helper text shown below field */
  helperText?: string;
  /** Help topic (the schema's `x_help`) explaining exactly what the field changes */
  helpTopic?: string;
  /** Default value */
  defaultValue?: unknown;
  /** For number fields: min value */
  min?: number;
  /** For number fields: max value */
  max?: number;
  /** For number fields: step increment */
  step?: number;
  /** For select fields: options */
  options?: SelectOption[];
  /** For file repository selector fields: allow multiple file selection; for the target picker: allow more than one target */
  multiple?: boolean;
  /** For file repository selector fields: optional static file type filter */
  fileTypeFilter?: string;
  /** For step-select: filter steps by handler */
  stepHandlerFilter?: string;
  /** For lines: save a line that is a whole number as a number (the schema's items are integers) */
  integerItems?: boolean;
  /** For textarea: number of rows */
  rows?: number;
  /** Grid column span (1 or 2 for half/full width) */
  colSpan?: 1 | 2 | 3;
  /** Required field */
  required?: boolean;
  /** Conditional visibility: show only when another field has specific value */
  showWhen?: { field: string; value: unknown };
  /** Conditional visibility: hide when another field has specific value */
  hideWhen?: { field: string; value: unknown };
  /** Conditional disable: disable when another field has specific value or is not empty */
  disabledWhen?: { field: string; isNotEmpty?: boolean; value?: unknown };
  /** For legacy param names - also read from these if primary key is empty */
  legacyKeys?: string[];
  /** Special behavior flag for targeting fields */
  special?: 'target-selectors-ip' | 'target-selectors-roles';
  /** For the target picker: list only the roles the step carries, each removable, and add none. */
  removeOnly?: boolean;
  /** Fold this field under "More options" at the end of its card in the step panel. */
  advanced?: boolean;
  /** Group title (the schema's `x_group`): the step panel lists fields under it, in schema order. */
  group?: string;
  /** What applies when the field is left empty (the schema's `x_empty_text`), e.g. "No limit". */
  emptyText?: string;
  /** Only render this field for users with the `admin` role. Used to hide capabilities that can escape the worker sandbox (host socket, --privileged, host PID/mounts, etc.). */
  adminOnly?: boolean;
  /** VariablePicker context for text/textarea fields. Defaults to the flow step
   *  context; set to e.g. 'notification_template' when the field is rendered with
   *  a different scope than the step engine. */
  pickerContext?:
    | 'flow'
    | 'notification'
    | 'notification_template'
    | 'approval_template'
    | 'notification_step'
    | 'destination_message'
    | 'config'
    | 'device';
}

/** Targeting configuration for a handler schema */
export interface HandlerTargetingConfig {
  /** Whether this handler supports role-based targeting (default: true) */
  roles?: boolean;
  /** Whether this handler supports IP-based targeting (default: true) */
  ips?: boolean;
  /** Whether multiple roles can be selected (default: true) */
  multiRole?: boolean;
}

export interface HandlerSchema {
  /** Handler ID (e.g., 'probe.connectivity') */
  handler: string;
  /** Schema fields in display order */
  fields: FieldSchema[];
  /** Targeting configuration - if omitted, uses default (roles + ips enabled) */
  targeting?: HandlerTargetingConfig;
  /** The handler's steps launch containers on the sandbox (container.run and tool handlers). */
  containerBacked?: boolean;
  /** Built-in step timeout (seconds) used when neither the step nor the flow sets one. */
  defaultTimeoutSeconds?: number;
  /**
   * Config field holding the handler's own time limit, and the seconds the
   * step timeout adds to it. The field's earlier names and its default (from
   * the config schema) stand in when a step leaves the field out.
   */
  runTimeout?: RunTimeoutField;
}

export interface RunTimeoutField {
  field: string;
  marginSeconds: number;
  legacyKeys?: string[];
  defaultValue?: unknown;
}

/** A handler offered in the editor's add-step picker. */
export interface AvailableHandler {
  value: string;
  label: string;
  category: string;
  description?: string;
}

// ─────────────────────────────────────────────────────────────────────────────
// JSON schema (server config model) → FieldSchema adaptation
// ─────────────────────────────────────────────────────────────────────────────

type JsonRecord = Record<string, unknown>;

function isRecord(value: unknown): value is JsonRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** Flatten pydantic optional unions: pick the first non-null anyOf branch. */
function effectiveProperty(prop: JsonRecord): JsonRecord {
  const anyOf = prop.anyOf;
  if (!Array.isArray(anyOf)) return prop;
  const branch = anyOf.find((entry) => isRecord(entry) && entry.type !== 'null');
  if (!isRecord(branch)) return prop;
  // Extensions/metadata live on the parent property; merge branch under it.
  return { ...branch, ...prop, type: branch.type, enum: branch.enum ?? prop.enum };
}

function conditionFrom(value: unknown): { field: string; value: unknown } | undefined {
  if (!isRecord(value) || typeof value.field !== 'string') return undefined;
  return { field: value.field, value: value.value };
}

function disabledConditionFrom(
  value: unknown,
): { field: string; isNotEmpty?: boolean; value?: unknown } | undefined {
  if (!isRecord(value) || typeof value.field !== 'string') return undefined;
  const condition: { field: string; isNotEmpty?: boolean; value?: unknown } = {
    field: value.field,
  };
  if (value.is_not_empty === true) condition.isNotEmpty = true;
  if ('value' in value) condition.value = value.value;
  return condition;
}

function selectOptionsFrom(prop: JsonRecord): SelectOption[] | undefined {
  const values = prop.enum;
  if (!Array.isArray(values)) return undefined;
  const labels = isRecord(prop.x_option_labels) ? prop.x_option_labels : {};
  return values.map((value) => ({
    value: String(value),
    label:
      typeof labels[String(value)] === 'string' ? String(labels[String(value)]) : String(value),
  }));
}

function fieldTypeFor(prop: JsonRecord): FieldType {
  const widget = prop.x_widget;
  if (typeof widget === 'string') return widget as FieldType;
  if (Array.isArray(prop.enum)) return 'select';
  switch (prop.type) {
    case 'integer':
    case 'number':
      return 'number';
    case 'boolean':
      return 'checkbox';
    case 'array':
      // A list of plain values is one value per line; it was a single text box,
      // which saved one string where the schema wants a list.
      return isRecord(prop.items) && ['string', 'integer'].includes(String(prop.items.type))
        ? 'lines'
        : 'json';
    case 'object':
      return 'json';
    default:
      return typeof prop.x_rows === 'number' ? 'textarea' : 'text';
  }
}

function fieldSchemaFrom(key: string, rawProp: JsonRecord, required: boolean): FieldSchema {
  const prop = effectiveProperty(rawProp);
  const field: FieldSchema = {
    key,
    label: typeof prop.title === 'string' ? prop.title : key,
    type: fieldTypeFor(prop),
  };
  if (typeof prop.description === 'string') field.helperText = prop.description;
  if (typeof prop.x_placeholder === 'string') field.placeholder = prop.x_placeholder;
  if (typeof prop.x_help === 'string') field.helpTopic = prop.x_help;
  if (prop.default !== undefined && prop.default !== null) field.defaultValue = prop.default;
  if (typeof prop.minimum === 'number') field.min = prop.minimum;
  if (typeof prop.maximum === 'number') field.max = prop.maximum;
  if (typeof prop.x_step === 'number') field.step = prop.x_step;
  if (field.type === 'lines' && isRecord(prop.items) && prop.items.type === 'integer') {
    field.integerItems = true;
  }
  if (typeof prop.x_rows === 'number') field.rows = prop.x_rows;
  if (prop.x_col_span === 1 || prop.x_col_span === 2 || prop.x_col_span === 3) {
    field.colSpan = prop.x_col_span;
  }
  if (required) field.required = true;
  if (prop.x_advanced === true) field.advanced = true;
  if (typeof prop.x_group === 'string' && prop.x_group.trim()) field.group = prop.x_group.trim();
  if (typeof prop.x_empty_text === 'string' && prop.x_empty_text.trim()) {
    field.emptyText = prop.x_empty_text.trim();
  }
  if (prop.x_admin_only === true) field.adminOnly = true;
  if (typeof prop.x_step_handler_filter === 'string') {
    field.stepHandlerFilter = prop.x_step_handler_filter;
  }
  if (typeof prop.x_multiple === 'boolean') field.multiple = prop.x_multiple;
  if (typeof prop.x_file_type_filter === 'string') field.fileTypeFilter = prop.x_file_type_filter;
  if (Array.isArray(prop.x_legacy_keys)) {
    field.legacyKeys = prop.x_legacy_keys.filter((k): k is string => typeof k === 'string');
  }
  const showWhen = conditionFrom(prop.x_show_when);
  if (showWhen) field.showWhen = showWhen;
  const hideWhen = conditionFrom(prop.x_hide_when);
  if (hideWhen) field.hideWhen = hideWhen;
  const disabledWhen = disabledConditionFrom(prop.x_disabled_when);
  if (disabledWhen) field.disabledWhen = disabledWhen;
  const options = selectOptionsFrom(prop);
  if (options) field.options = options;
  return field;
}

/** Convert a handler's JSON config schema into ordered editor fields. */
export function fieldSchemasFromConfigSchema(configSchema: JsonRecord): FieldSchema[] {
  // A model-level x_widget renders the whole config with one dedicated widget
  // (flow.run's nested-flow launcher).
  if (typeof configSchema.x_widget === 'string') {
    return [
      {
        key: configSchema.x_widget.replace(/-/g, '_'),
        label: typeof configSchema.title === 'string' ? configSchema.title : 'Configuration',
        type: configSchema.x_widget as FieldType,
        colSpan: 2,
      },
    ];
  }

  const properties = isRecord(configSchema.properties) ? configSchema.properties : {};
  const requiredKeys = new Set(
    Array.isArray(configSchema.required)
      ? configSchema.required.filter((k): k is string => typeof k === 'string')
      : [],
  );

  const fields: FieldSchema[] = [];
  let evidenceOutputEmitted = false;
  for (const [key, rawProp] of Object.entries(properties)) {
    if (!isRecord(rawProp)) continue;
    if (rawProp.x_hidden === true) continue;
    // The compound evidence-output widget sets two config keys (target_role +
    // command) from one control; emit a single synthetic field for the pair.
    if (rawProp.x_widget === 'evidence-output-select') {
      if (!evidenceOutputEmitted) {
        evidenceOutputEmitted = true;
        const first = fieldSchemaFrom('_evidence_output', rawProp, true);
        first.type = 'evidence-output-select';
        fields.push(first);
      }
      continue;
    }
    fields.push(fieldSchemaFrom(key, rawProp, requiredKeys.has(key)));
  }
  return fields;
}

// ─────────────────────────────────────────────────────────────────────────────
// Targeting fields (write to target_selectors, not params/config)
// ─────────────────────────────────────────────────────────────────────────────

const DEFAULT_TARGETING: HandlerTargetingConfig = {
  roles: true,
  ips: true,
  multiRole: true,
};

function createTargetingFields(config: HandlerTargetingConfig): FieldSchema[] {
  const fields: FieldSchema[] = [];

  if (config.roles !== false) {
    fields.push({
      key: '_target_roles',
      label: 'Targets',
      type: 'role-select',
      placeholder: 'Select targets...',
      helperText:
        config.multiRole !== false
          ? 'Select one or more targets from Device target fields in the Form tab'
          : 'Select the target for this step',
      multiple: config.multiRole !== false,
      special: 'target-selectors-roles',
      colSpan: 2,
    });
  }

  if (config.ips !== false) {
    fields.push({
      key: '_target_ips',
      label: 'Additional IP Targets',
      type: 'ip-list',
      placeholder: '10.0.0.1, 10.0.0.2, 2001:db8::1',
      helperText:
        'Direct IPs in addition to selected targets — type an IP and press space, comma, or Enter',
      special: 'target-selectors-ip',
      colSpan: 2,
    });
  }

  return fields;
}

// ─────────────────────────────────────────────────────────────────────────────
// Handler type lookup
// ─────────────────────────────────────────────────────────────────────────────

function handlerSchemaFromTypeInfo(info: StepHandlerTypeInfo): HandlerSchema {
  return {
    handler: info.handler_id,
    targeting: {
      roles: info.targeting.roles !== false,
      ips: info.targeting.ips !== false,
      multiRole: info.targeting.multi_role !== false,
    },
    fields: fieldSchemasFromConfigSchema(info.config_schema as JsonRecord),
    containerBacked: info.container_backed === true,
    defaultTimeoutSeconds: info.default_timeout_seconds ?? undefined,
    runTimeout: info.run_timeout_field
      ? runTimeoutFieldFrom(
          info.run_timeout_field,
          info.run_timeout_margin_seconds,
          info.config_schema as JsonRecord,
        )
      : undefined,
  };
}

function runTimeoutFieldFrom(
  field: string,
  marginSeconds: number,
  configSchema: JsonRecord,
): RunTimeoutField {
  const runTimeout: RunTimeoutField = { field, marginSeconds };
  const properties = isRecord(configSchema.properties) ? configSchema.properties : {};
  const prop = properties[field];
  if (!isRecord(prop)) return runTimeout;
  if (Array.isArray(prop.x_legacy_keys)) {
    runTimeout.legacyKeys = prop.x_legacy_keys.filter((k): k is string => typeof k === 'string');
  }
  if (prop.default !== undefined) runTimeout.defaultValue = prop.default;
  return runTimeout;
}

/** `MAX_RUN_TIMEOUT_SECONDS` in packages/core/step_handlers/registry.py. */
export const MAX_RUN_TIMEOUT_SECONDS = 30 * 86400;

/**
 * The step timeout a step's own time limit needs (that limit plus the
 * handler's margin), or null when the handler has no such field or the step's
 * value is a template or not a positive number. A step without the field is
 * read under the field's earlier names, then gets the field's default. A
 * limit above `MAX_RUN_TIMEOUT_SECONDS` counts as that. Mirrors
 * `handler_run_timeout_seconds` in packages/core/step_handlers/registry.py,
 * which the worker applies: a container-backed handler reads its params only,
 * any other handler its config with the params over it.
 */
export function ownTimeLimitStepTimeout(
  schema: HandlerSchema | null | undefined,
  params: Record<string, unknown> | undefined,
  config?: Record<string, unknown>,
): number | null {
  const runTimeout = schema?.runTimeout;
  if (!runTimeout) return null;
  const settings = (schema.containerBacked ? params : { ...config, ...params }) ?? {};
  const value = ownTimeLimitValue(runTimeout, settings);
  let seconds: number | null = null;
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
    seconds = Math.ceil(value);
  } else if (typeof value === 'string' && /^\d+$/.test(value.trim())) {
    seconds = Number.parseInt(value.trim(), 10);
  }
  return seconds != null && seconds > 0
    ? Math.min(seconds, MAX_RUN_TIMEOUT_SECONDS) + runTimeout.marginSeconds
    : null;
}

function ownTimeLimitValue(
  runTimeout: RunTimeoutField,
  settings: Record<string, unknown>,
): unknown {
  if (settings[runTimeout.field] !== undefined) return settings[runTimeout.field];
  for (const key of runTimeout.legacyKeys ?? []) {
    if (settings[key] !== undefined) return settings[key];
  }
  return runTimeout.defaultValue;
}

/**
 * Remove from a step's `params` the earlier names (`x_legacy_keys`) of each
 * field in `changedKeys`, called when the editor sets or clears those fields.
 * The editor shows a value stored under an earlier name in its field, so once
 * the field is edited only the current name may stay: an old value left
 * behind would come back when the field is cleared, and the handler would
 * read it again.
 */
export function dropLegacyKeys(
  params: Record<string, unknown>,
  fields: FieldSchema[] | undefined,
  changedKeys: Iterable<string>,
): void {
  for (const key of changedKeys) {
    const field = fields?.find((candidate) => candidate.key === key);
    for (const legacyKey of field?.legacyKeys ?? []) {
      if (legacyKey !== key) delete params[legacyKey];
    }
  }
}

export interface HandlerTypeCatalog {
  /** Handlers offered in the add-step picker (non-hidden), in server order. */
  availableHandlers: AvailableHandler[];
  /** Picker categories, in first-appearance order. */
  categories: string[];
  /** Full schema for a handler (targeting fields prepended), or undefined if unknown. */
  getHandlerSchema: (handlerId: string) => HandlerSchema | undefined;
  /** Handlers whose installed plugin wheel ships a documentation page. */
  docsAvailable: ReadonlySet<string>;
}

export function buildHandlerTypeCatalog(items: StepHandlerTypeInfo[]): HandlerTypeCatalog {
  const schemas = new Map<string, HandlerSchema>();
  for (const item of items) {
    schemas.set(item.handler_id, handlerSchemaFromTypeInfo(item));
  }

  const availableHandlers = items
    .filter((item) => !item.hidden)
    .map((item) => ({
      value: item.handler_id,
      label: item.display_name,
      category: item.category ?? 'Other',
      description: item.description ?? undefined,
    }));

  const categories = Array.from(new Set(availableHandlers.map((h) => h.category)));

  const docsAvailable: ReadonlySet<string> = new Set(
    items.filter((item) => item.has_docs === true).map((item) => item.handler_id),
  );

  const getHandlerSchema = (handlerId: string): HandlerSchema | undefined => {
    const schema = schemas.get(handlerId);
    if (!schema) return undefined;
    const targeting = schema.targeting ?? DEFAULT_TARGETING;
    if (targeting.roles === false && targeting.ips === false) return schema;
    return { ...schema, fields: [...createTargetingFields(targeting), ...schema.fields] };
  };

  return { availableHandlers, categories, getHandlerSchema, docsAvailable };
}

const EMPTY_CATALOG: HandlerTypeCatalog = {
  availableHandlers: [],
  categories: [],
  getHandlerSchema: () => undefined,
  docsAvailable: new Set(),
};

const HANDLER_TYPES_QUERY = {
  queryKey: ['step-handler-types'],
  queryFn: fetchStepHandlerTypes,
  staleTime: 5 * 60 * 1000,
};

/**
 * Start loading the handler catalog without subscribing to it.
 *
 * The editor calls this when it opens, so the catalog is usually in the cache
 * by the time an author selects a step or opens the handler browser.
 */
export function usePrefetchHandlerTypeCatalog(): void {
  const queryClient = useQueryClient();
  useEffect(() => {
    void queryClient.prefetchQuery(HANDLER_TYPES_QUERY);
  }, [queryClient]);
}

/** Fetch step-handler types once and expose the adapted catalog. */
export function useHandlerTypeCatalog(): {
  catalog: HandlerTypeCatalog;
  isLoading: boolean;
  isError: boolean;
} {
  const { data, isLoading, isError } = useQuery(HANDLER_TYPES_QUERY);
  // Memoized so consumers keying effects/memos on the catalog reference don't
  // recompute on every render.
  const catalog = useMemo(() => (data ? buildHandlerTypeCatalog(data) : EMPTY_CATALOG), [data]);
  return { catalog, isLoading, isError };
}
