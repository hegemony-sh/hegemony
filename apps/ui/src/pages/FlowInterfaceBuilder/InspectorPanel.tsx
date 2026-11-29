// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * InspectorPanel - edits the selected form field's properties and validation.
 *
 * Split into Properties and Validation tabs because the two are asked at
 * different times: what the field is, then what a submitted value must
 * satisfy.
 */

import { Plus, StickyNote, Trash2, X } from 'lucide-react';
import { FIELD_TYPE_META } from './fieldTypeMeta';
import type { Node } from '@xyflow/react';
import type {
  InventoryObjectTypeManifest,
  FieldTypeManifest,
  OptionSourceManifest,
  ValidationProblem,
} from '../../api/contract';
import { useInventoryObjectTypes } from '../../api/hooks/inventoryObjects';
import { BooleanSegmentedControl } from '../../components/ui/boolean-segmented-control';
import { Button } from '../../components/ui/button';
import { Input } from '../../components/ui/input';
import { Label } from '../../components/ui/label';
import { MarkdownNoteEditor } from '../../components/MarkdownNoteEditor';
import { MultiSelect } from '../../components/ui/multi-select';
import {
  KNOWN_FILTER_KEYS,
  csvDelimiter,
  csvHasHeader,
  useCsvAttachmentPreview,
  type CsvPreview,
} from './optionSourceAuthoring';
import { StringInputWithPicker } from '../../components/flow/StringInputWithPicker';
import { TargetDevicePickerDialog } from '../../components/flow/TargetDevicePickerDialog';
import { normalizeDeviceIdList } from '../../lib/deviceIdList';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../../components/ui/tabs';
import { Textarea } from '../../components/ui/textarea';
import { ValidationEditor } from './ValidationEditor';
import { FileDefaultSetting, FileSourceSettings } from './FileFieldSettings';
import { countRules, readRoot, type ValidationGroup } from './validation';

export type SelectionBehavior = 'required' | 'optional_default' | 'optional';

export function getSelectionBehavior(defaultValue: unknown, required: unknown): SelectionBehavior {
  const hasDefaultValue = Array.isArray(defaultValue)
    ? defaultValue.length > 0
    : defaultValue != null && defaultValue !== '';

  return hasDefaultValue ? 'optional_default' : required ? 'required' : 'optional';
}

/** A single static option entry stored in option_source.static_options. */
interface StaticOption {
  value?: string;
  label?: string;
}

interface InspectorPanelProps {
  node: Node | null;
  fieldTypes: FieldTypeManifest[];
  problems: ValidationProblem[];
  onChange: (nodeId: string, data: Record<string, unknown>) => void;
  onClose: () => void;
  /** Flow id — enables the variable picker (secret/env/vars refs) on inputs. */
  flowId?: string;
  /** Sibling field nodes for cross-field validation operands. */
  availableFields?: { field_id: string; label: string }[];
  /** Registered option-source manifests (for the dynamic-source picker). */
  optionSources?: OptionSourceManifest[];
  /** Attachments on this flow (for the attachment.csv file picker + header preview). */
  attachments?: { id: string; filename: string }[];
  /**
   * How many condition connections of each kind point at this field. With two
   * or more of a kind, the panel asks whether all or any must hold.
   */
  conditionCounts?: Partial<Record<ConditionKind, number>>;
}

export type ConditionKind = 'visible_when' | 'enabled_when' | 'required_when';

const CONDITION_KIND_LABELS: Record<ConditionKind, string> = {
  visible_when: 'Visible when',
  enabled_when: 'Enabled when',
  required_when: 'Required when',
};

export function InspectorPanel({
  node,
  fieldTypes,
  problems,
  onChange,
  onClose,
  flowId,
  availableFields = [],
  optionSources = [],
  attachments = [],
  conditionCounts = {},
}: InspectorPanelProps) {
  if (!node) {
    return (
      <div className="flex flex-col h-full items-center justify-center p-6 text-center">
        <p className="text-sm text-muted-foreground">Select a node to inspect its properties</p>
      </div>
    );
  }

  if (node.type === 'note') {
    return (
      <NoteInspector
        node={node}
        problems={problems.filter((p) => p.node_id === node.id)}
        onChange={onChange}
        onClose={onClose}
      />
    );
  }

  const data = (node.data ?? {}) as Record<string, unknown>;
  const fieldType = data.field_type as string | undefined;
  const manifest = fieldTypes.find((ft) => ft.type === fieldType);
  const nodeProblems = problems.filter((p) => p.node_id === node.id);
  const isSection = node.type === 'section';
  const isBoolField = fieldType === 'core.bool';
  const isFileField = fieldType === 'files.repository_file';
  const isDeviceField =
    fieldType === 'inventory.device' || manifest?.capabilities?.is_target_role === true;
  const optSrc = ((data.config as Record<string, unknown>) ?? {}).option_source as
    | Record<string, unknown>
    | undefined;
  // Which option source backs this field. Defaults to the static list so
  // existing selects keep working; dynamic sources (attachment.csv, inventory.*)
  // are chosen via the Option source picker below.
  const optionSourceKind = (optSrc?.kind as string | undefined) ?? 'core.static';
  const isStaticSource = optionSourceKind === 'core.static';
  const sourceConfig = (optSrc?.config as Record<string, unknown> | undefined) ?? {};
  // Selectable option sources (from the registry manifest). Fall back to a
  // static-only list if the manifests haven't loaded, and always include the
  // field's current kind so the <select> can render it.
  const optionSourceChoices: { kind: string; label: string }[] =
    optionSources.length > 0
      ? optionSources.map((s) => ({ kind: s.kind, label: s.label }))
      : [{ kind: 'core.static', label: 'Static list' }];
  if (!optionSourceChoices.some((c) => c.kind === optionSourceKind)) {
    optionSourceChoices.unshift({ kind: optionSourceKind, label: optionSourceKind });
  }

  const update = (patch: Record<string, unknown>) => onChange(node.id, { ...data, ...patch });
  // Static-list options live under config.option_source.static_options so the
  // compiler picks them up.
  const staticOptions = (optSrc?.static_options as StaticOption[] | undefined) ?? [];
  const setStaticOptions = (next: StaticOption[]) => {
    // Reconcile default_value so it can't keep pointing at an option that was
    // removed or renamed — a stale default fails the server-side membership
    // check and would block runs.
    const validValues = new Set(
      next.map((o) => String(o.value ?? o.label ?? '')).filter((v) => v !== ''),
    );
    const current = data.default_value;
    let reconciled: unknown = current;
    if (Array.isArray(current)) {
      const kept = current.filter((v) => validValues.has(String(v)));
      reconciled = kept.length > 0 ? kept : undefined;
    } else if (current != null && current !== '' && !validValues.has(String(current))) {
      reconciled = undefined;
    }
    update({
      default_value: reconciled,
      config: {
        ...(data.config as object),
        option_source: { ...optSrc, kind: 'core.static', static_options: next },
      },
    });
  };
  const fieldConfig = (data.config as Record<string, unknown>) ?? {};
  const updateConfig = (patch: Record<string, unknown>) =>
    update({ config: { ...fieldConfig, ...patch } });
  const validationOps = manifest?.capabilities?.validation_ops ?? [];
  const setRoot = (root: ValidationGroup) => updateConfig({ validations: root });
  const ruleCount = isSection ? 0 : countRules(fieldConfig);
  const boolDefaultValue = typeof data.default_value === 'boolean' ? data.default_value : undefined;
  const deviceDefaultIds = normalizeDeviceIdList(data.default_value);

  // Option fields (select / multi-select) consolidate required + default +
  // allow_clear into a single "Selection behavior" choice so invalid
  // combinations (e.g. not-required, no default, can't clear) are
  // unrepresentable.
  const isOptionField = !!manifest?.capabilities?.supports_options && !isDeviceField;
  const isMultiOption = !!manifest?.capabilities?.supports_multiple;
  const optionItems = staticOptions
    .map((o) => ({
      value: String(o.value ?? o.label ?? ''),
      label: String(o.label ?? o.value ?? ''),
    }))
    .filter((o) => o.value !== '');
  // A present default wins over `required`: legacy / imported graphs can carry
  // both, and the runtime seeds defaults regardless of requiredness, so the
  // operator sees a pre-filled field. Any edit through setSelectionBehavior
  // then normalizes the stored combination.
  const hasDefaultValue = getSelectionBehavior(data.default_value, false) === 'optional_default';
  const selectionBehavior = getSelectionBehavior(data.default_value, data.required);
  // Switch the option source kind. Options change with the source, so clear
  // any static-value default, and drop config that belongs to the previous
  // kind so stale state never leaks into the compiled contract. Because the
  // default is cleared, a prior "Has default" state (allow_clear=false without
  // required) would become uncleareable-with-no-default — reset allow_clear
  // for non-required fields so the selection behavior stays representable.
  const setOptionSourceKind = (kind: string) => {
    const next: Record<string, unknown> = { ...optSrc, kind };
    if (kind !== 'core.static') delete next.static_options;
    // Source config is per kind (a CSV's columns, an object type): never carry it over.
    if (kind !== optionSourceKind) delete next.config;
    if (!data.required) delete next.allow_clear;
    // Fixed-filter keys are source-specific (a CSV column vs. an inventory
    // field) — drop them so a leftover key can't narrow or fail-close the new
    // source's options.
    delete next.filters;
    update({
      default_value: undefined,
      config: { ...fieldConfig, option_source: next },
    });
  };
  const setSourceConfig = (patch: Record<string, unknown>) => {
    update({
      config: {
        ...fieldConfig,
        option_source: { ...optSrc, kind: optionSourceKind, config: { ...sourceConfig, ...patch } },
      },
    });
  };
  // Author-declared static filters: always-on key/value constraints compiled
  // into the contract as OptionFilter.static_value (an empty value means
  // "explicitly unset", e.g. parent_id → root sites only).
  const staticFilters = (optSrc?.filters as Record<string, { static_value?: unknown }>) ?? {};
  const setStaticFilters = (next: Record<string, { static_value?: unknown }>) => {
    update({
      config: {
        ...fieldConfig,
        option_source: {
          ...optSrc,
          kind: optionSourceKind,
          filters: Object.keys(next).length > 0 ? next : undefined,
        },
      },
    });
  };
  // A different object type invalidates the previous type's attribute filters:
  // an attr.* key the new type has no attribute for matches nothing, so the
  // select would silently offer no options. Provider and status filters are
  // type-independent and stay. One update, because two would race on the same
  // snapshot and the second would drop the first.
  const setObjectType = (objectType: string | undefined) => {
    const filters = Object.fromEntries(
      Object.entries(staticFilters).filter(([key]) => !key.startsWith('attr.')),
    );
    update({
      config: {
        ...fieldConfig,
        option_source: {
          ...optSrc,
          kind: optionSourceKind,
          config: { ...sourceConfig, object_type: objectType, value_field: undefined },
          filters: Object.keys(filters).length > 0 ? filters : undefined,
        },
      },
    });
  };
  const setSelectionBehavior = (mode: SelectionBehavior) => {
    // Preserve the current source kind + config — selection behavior only
    // toggles requiredness / allow_clear, it must not reset a dynamic source.
    const baseOptSrc = { ...optSrc, kind: optionSourceKind };
    if (mode === 'required') {
      update({
        required: true,
        default_value: undefined,
        config: { ...fieldConfig, option_source: { ...baseOptSrc, allow_clear: false } },
      });
    } else if (mode === 'optional_default') {
      const fallback = isMultiOption
        ? optionItems[0]
          ? [optionItems[0].value]
          : []
        : (optionItems[0]?.value ?? '');
      update({
        required: false,
        default_value: hasDefaultValue ? data.default_value : fallback,
        config: { ...fieldConfig, option_source: { ...baseOptSrc, allow_clear: false } },
      });
    } else {
      update({
        required: false,
        default_value: undefined,
        config: { ...fieldConfig, option_source: { ...baseOptSrc, allow_clear: true } },
      });
    }
  };

  // The field's type icon, as on its canvas node; a type without one keeps
  // its initial.
  const headerIcon = fieldType ? FIELD_TYPE_META[fieldType] : undefined;

  return (
    <div className="flex flex-col h-full">
      {/* Header */}
      <div className="flex items-start gap-2.5 px-4 py-3 border-b border-border">
        <div className="flex h-8 w-8 items-center justify-center rounded-lg border border-border bg-muted shrink-0">
          {isSection || !headerIcon ? (
            <span className="text-xs font-mono text-muted-foreground">
              {isSection ? '§' : (fieldType?.split('.').pop()?.[0]?.toUpperCase() ?? 'F')}
            </span>
          ) : (
            <headerIcon.icon
              className={`h-4 w-4 ${headerIcon.color}`}
              aria-hidden="true"
              data-testid="inspector-field-icon"
            />
          )}
        </div>
        <div className="flex-1 min-w-0">
          <p className="text-sm font-semibold text-foreground truncate">
            {(data.label as string) || (data.field_id as string) || node.type}
          </p>
          <p className="text-xs text-muted-foreground">
            {manifest?.label ?? (isSection ? 'Section' : 'Field')}
          </p>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="p-1 rounded hover:bg-accent text-muted-foreground hover:text-foreground shrink-0"
          aria-label="Close"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      {/* Problems */}
      {nodeProblems.length > 0 && (
        <div className="px-4 py-2 border-b border-border space-y-1 bg-destructive/5">
          {nodeProblems.map((p, i) => (
            <p
              key={i}
              className={`text-xs ${p.severity === 'error' ? 'text-destructive' : 'text-warning'}`}
            >
              {p.severity === 'error' ? '✕' : '⚠'} {p.message}
            </p>
          ))}
        </div>
      )}

      {/* Tabs */}
      <Tabs defaultValue="properties" className="flex-1 flex flex-col min-h-0">
        <TabsList className="mx-4 mt-3 h-8 grid grid-cols-2 shrink-0">
          <TabsTrigger value="properties" className="text-xs">
            Properties
          </TabsTrigger>
          <TabsTrigger value="validation" className="text-xs">
            Validation
            {ruleCount > 0 && (
              <span className="ml-1.5 inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-primary/15 px-1 text-[10px] font-medium text-primary">
                {ruleCount}
              </span>
            )}
          </TabsTrigger>
        </TabsList>

        {/* Properties tab */}
        <TabsContent value="properties" className="flex-1 overflow-y-auto px-4 py-3 space-y-4 mt-0">
          <Field label="Label *">
            <Input
              className="h-8 text-sm"
              value={(data.label as string) ?? ''}
              onChange={(e) => update({ label: e.target.value })}
              placeholder={isSection ? 'Section title' : 'Field label'}
            />
          </Field>

          <Field label="Description">
            <Textarea
              className="text-sm resize-none text-[13px]"
              rows={2}
              value={(data.description as string) ?? ''}
              onChange={(e) => update({ description: e.target.value })}
              placeholder="Optional helper text shown below the field"
            />
          </Field>

          {isSection && (
            <p className="rounded-md bg-muted/50 px-3 py-2 text-[11px] text-muted-foreground">
              Layout follows the canvas: fields side-by-side share a row and split its width
              equally; drop a field lower to start a new row. Sections placed beside each other
              split the page width the same way.
            </p>
          )}

          {!isSection && (
            <>
              {!isDeviceField && (
                <Field label="Variable Name *">
                  <Input
                    className="h-8 text-sm font-mono"
                    value={(data.field_id as string) ?? ''}
                    onChange={(e) => update({ field_id: e.target.value })}
                    placeholder="snake_case_name"
                  />
                  <p className="mt-1 text-xs text-muted-foreground">
                    Exposed in the flow as{' '}
                    <code className="bg-muted px-1 rounded">
                      {`{{ inputs.${(data.field_id as string) || 'variable_name'} }}`}
                    </code>
                  </p>
                </Field>
              )}

              {/* Device-target field: target mapping + multiplicity. Routes to
                  related_targets instead of inputs. */}
              {isDeviceField && (
                <>
                  <Field label="Target name *">
                    <Input
                      className="h-8 text-sm font-mono"
                      value={(fieldConfig.role as string) ?? ''}
                      onChange={(e) => updateConfig({ role: e.target.value || undefined })}
                      placeholder="target_name"
                    />
                    <p className="mt-1 text-xs text-muted-foreground">
                      Devices selected here fill this target for step targeting. Reference it in a
                      step's target selectors.
                    </p>
                  </Field>

                  <div className="flex items-center justify-between py-1">
                    <div>
                      <p className="text-sm font-medium text-foreground">Multiple devices</p>
                      <p className="text-xs text-muted-foreground">
                        Allow selecting more than one device for this target.
                      </p>
                    </div>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={!!fieldConfig.multiple}
                      onClick={() => {
                        const nextMultiple = !fieldConfig.multiple;
                        update({
                          default_value: nextMultiple
                            ? deviceDefaultIds
                            : (deviceDefaultIds[0] ?? undefined),
                          config: { ...fieldConfig, multiple: nextMultiple },
                        });
                      }}
                      className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors focus:outline-none ${
                        fieldConfig.multiple ? 'bg-primary' : 'bg-muted-foreground/30'
                      }`}
                    >
                      <span
                        className={`inline-block h-4 w-4 rounded-full bg-background shadow-sm transition-transform ${
                          fieldConfig.multiple ? 'translate-x-6' : 'translate-x-1'
                        }`}
                      />
                    </button>
                  </div>

                  <Field label="Default devices">
                    <TargetDevicePickerDialog
                      role={{
                        role: (fieldConfig.role as string) || (data.field_id as string) || 'target',
                        description: (data.description as string | undefined) ?? null,
                        required: false,
                        multiple: !!fieldConfig.multiple,
                      }}
                      selectedDeviceIds={deviceDefaultIds}
                      onChange={(ids) =>
                        update({
                          default_value: fieldConfig.multiple
                            ? ids.length > 0
                              ? ids
                              : undefined
                            : (ids[0] ?? undefined),
                        })
                      }
                    />
                    <p className="mt-1 text-xs text-muted-foreground">
                      Defaults are selected only when the device is still available at run time.
                    </p>
                  </Field>
                </>
              )}

              {/* Repository file field: how many files and where they come
                  from (repository, folder, subfolders). */}
              {isFileField && (
                <FileSourceSettings
                  key={`${node.id}-file-source`}
                  data={data}
                  config={fieldConfig}
                  update={update}
                  updateConfig={updateConfig}
                />
              )}

              {/* Several condition connections of one kind: all or any. */}
              {(Object.keys(CONDITION_KIND_LABELS) as ConditionKind[])
                .filter((kind) => (conditionCounts[kind] ?? 0) > 1)
                .map((kind) => {
                  const logic = (fieldConfig.condition_logic ?? {}) as Partial<
                    Record<ConditionKind, string>
                  >;
                  const id = `condition-logic-${kind}`;
                  return (
                    <div key={kind} className="space-y-1.5">
                      <Label className="text-xs font-medium" htmlFor={id}>
                        {CONDITION_KIND_LABELS[kind]} ({conditionCounts[kind]} connections)
                      </Label>
                      <select
                        id={id}
                        className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
                        value={logic[kind] === 'OR' ? 'OR' : 'AND'}
                        onChange={(e) => {
                          const next = { ...logic };
                          // AND is the default, so only OR is stored.
                          if (e.target.value === 'OR') next[kind] = 'OR';
                          else delete next[kind];
                          updateConfig({
                            condition_logic: Object.keys(next).length > 0 ? next : undefined,
                          });
                        }}
                      >
                        <option value="AND">All of the conditions hold (AND)</option>
                        <option value="OR">Any of the conditions holds (OR)</option>
                      </select>
                      <p className="text-xs text-muted-foreground">
                        Several connections of this kind point at the field; this says how they
                        combine.
                      </p>
                    </div>
                  );
                })}

              {/* Required toggle — option fields use the Selection behavior
                  control in the Options section instead. */}
              {!isBoolField && !isOptionField && (
                <div className="flex items-center justify-between py-1">
                  <div>
                    <p className="text-sm font-medium text-foreground">Required</p>
                    <p className="text-xs text-muted-foreground">
                      Make this field required for form submission
                    </p>
                  </div>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={!!data.required}
                    onClick={() =>
                      update(
                        data.required
                          ? { required: false }
                          : isDeviceField
                            ? { required: true }
                            : // Enabling required clears non-target defaults — they are mutually exclusive.
                              { required: true, default_value: undefined },
                      )
                    }
                    className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors focus:outline-none ${
                      data.required ? 'bg-primary' : 'bg-muted-foreground/30'
                    }`}
                  >
                    <span
                      className={`inline-block h-4 w-4 rounded-full bg-background shadow-sm transition-transform ${
                        data.required ? 'translate-x-6' : 'translate-x-1'
                      }`}
                    />
                  </button>
                </div>
              )}

              {/* Default value — mutually exclusive with Required (not for
                  device fields; option fields use Selection behavior). */}
              {isFileField && (
                <FileDefaultSetting
                  // Its editor mode (picked file or variables) belongs to one field.
                  key={`${node.id}-file-default`}
                  data={data}
                  config={fieldConfig}
                  update={update}
                  flowId={flowId}
                />
              )}

              {!isDeviceField && !isOptionField && !isFileField && (
                <Field label="Default value">
                  {isBoolField ? (
                    <BooleanSegmentedControl
                      value={boolDefaultValue}
                      onValueChange={(next) =>
                        update({
                          default_value: boolDefaultValue === next ? undefined : next,
                          required: false,
                        })
                      }
                      trueLabel="Enabled"
                      falseLabel="Disabled"
                      ariaLabel="Toggle default value"
                    />
                  ) : (
                    <StringInputWithPicker
                      flowId={flowId}
                      context="flow"
                      value={data.default_value != null ? String(data.default_value) : ''}
                      onChange={(val) => update({ default_value: val || undefined })}
                      placeholder={
                        data.required ? 'Not allowed for required fields' : 'Optional default'
                      }
                      disabled={!!data.required}
                    />
                  )}
                  <p className="mt-1 text-xs text-muted-foreground">
                    {isBoolField
                      ? 'Sets the toggle state when the form opens.'
                      : data.required
                        ? 'Required fields cannot have a default value.'
                        : 'Used when the operator leaves this field empty. Insert secret / env / variable references with the picker.'}
                  </p>
                </Field>
              )}

              {/* Number subtype (int/float) */}
              {manifest?.capabilities?.supports_subtype && (
                <Field label="Number type">
                  <select
                    className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
                    value={(fieldConfig.subtype as string) ?? 'any'}
                    onChange={(e) =>
                      updateConfig({
                        subtype: e.target.value === 'any' ? undefined : e.target.value,
                      })
                    }
                  >
                    <option value="any">Any number</option>
                    <option value="int">Integer</option>
                    <option value="float">Float</option>
                  </select>
                </Field>
              )}

              {/* Text multiline toggle */}
              {manifest?.capabilities?.supports_multiline && (
                <div className="flex items-center justify-between py-1">
                  <div>
                    <p className="text-sm font-medium text-foreground">Multi-line</p>
                    <p className="text-xs text-muted-foreground">
                      Render a multi-line text area instead of a single-line input.
                    </p>
                  </div>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={!!fieldConfig.multiline}
                    onClick={() => updateConfig({ multiline: !fieldConfig.multiline })}
                    className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors focus:outline-none ${
                      fieldConfig.multiline ? 'bg-primary' : 'bg-muted-foreground/30'
                    }`}
                  >
                    <span
                      className={`inline-block h-4 w-4 rounded-full bg-background shadow-sm transition-transform ${
                        fieldConfig.multiline ? 'translate-x-6' : 'translate-x-1'
                      }`}
                    />
                  </button>
                </div>
              )}

              {/* Validation rules live in the Validation tab. */}

              {/* Options — the source can be a static list, a CSV attachment,
                  or inventory data. Static lists are authored here; dynamic
                  sources load options at run time and can be narrowed by another
                  field via a "Filter options" edge (cascading selects). Device
                  fields use a fixed inventory.devices source above. */}
              {manifest?.capabilities?.supports_options && !isDeviceField && (
                <div className="space-y-3 pt-1">
                  <p className="text-sm font-semibold text-foreground">Options</p>

                  <Field label="Option source">
                    <select
                      className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
                      value={optionSourceKind}
                      onChange={(e) => setOptionSourceKind(e.target.value)}
                    >
                      {optionSourceChoices.map((s) => (
                        <option key={s.kind} value={s.kind}>
                          {s.label}
                        </option>
                      ))}
                    </select>
                  </Field>

                  {isStaticSource ? (
                    <>
                      <p className="text-[11px] text-muted-foreground">
                        Choices shown in this{' '}
                        {manifest?.capabilities?.supports_multiple ? 'multi-select' : 'dropdown'}.
                        The label is shown to users; the value is submitted.
                      </p>

                      {staticOptions.length === 0 && (
                        <p className="text-xs text-muted-foreground italic">
                          No options yet. Add one below.
                        </p>
                      )}

                      {staticOptions.map((opt, i) => (
                        <div key={i} className="flex items-center gap-2">
                          <Input
                            className="h-8 text-sm"
                            value={opt.label ?? ''}
                            onChange={(e) =>
                              setStaticOptions(
                                staticOptions.map((o, j) =>
                                  j === i ? { ...o, label: e.target.value } : o,
                                ),
                              )
                            }
                            placeholder="Label"
                          />
                          <Input
                            className="h-8 text-sm font-mono"
                            value={opt.value ?? ''}
                            onChange={(e) =>
                              setStaticOptions(
                                staticOptions.map((o, j) =>
                                  j === i ? { ...o, value: e.target.value } : o,
                                ),
                              )
                            }
                            placeholder="value"
                          />
                          <button
                            type="button"
                            onClick={() =>
                              setStaticOptions(staticOptions.filter((_, j) => j !== i))
                            }
                            className="p-1 text-muted-foreground hover:text-destructive shrink-0"
                            aria-label="Remove option"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      ))}

                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="w-full gap-1.5 text-xs"
                        onClick={() =>
                          setStaticOptions([...staticOptions, { label: '', value: '' }])
                        }
                      >
                        <Plus className="h-3.5 w-3.5" />
                        Add option
                      </Button>

                      <div className="space-y-2 pt-1">
                        <p className="text-sm font-medium text-foreground">Selection behavior</p>
                        {/* At runtime a required_when edge overrides base requiredness
                            (see RuntimeFormRenderer). */}
                        <div className="grid grid-cols-3 gap-1.5">
                          {(
                            [
                              ['required', 'Required'],
                              ['optional_default', 'Has default'],
                              ['optional', 'Optional'],
                            ] as const
                          ).map(([mode, label]) => (
                            <button
                              key={mode}
                              type="button"
                              onClick={() => setSelectionBehavior(mode)}
                              className={`rounded border px-2 py-1.5 text-xs font-medium transition-colors ${
                                selectionBehavior === mode
                                  ? 'border-primary bg-primary/10 text-foreground'
                                  : 'border-border text-muted-foreground hover:bg-accent'
                              }`}
                            >
                              {label}
                            </button>
                          ))}
                        </div>
                        <p className="text-[11px] text-muted-foreground">
                          {selectionBehavior === 'required'
                            ? 'Operator must choose a value; no blank option is offered.'
                            : selectionBehavior === 'optional_default'
                              ? 'Pre-filled with a default; clearing returns to the default.'
                              : 'May be left empty; a blank option is always available.'}
                        </p>

                        {selectionBehavior === 'optional_default' &&
                          (optionItems.length === 0 ? (
                            <p className="text-xs italic text-muted-foreground">
                              Add at least one option to choose a default.
                            </p>
                          ) : isMultiOption ? (
                            <MultiSelect
                              options={optionItems}
                              selected={
                                Array.isArray(data.default_value)
                                  ? (data.default_value as unknown[]).map(String)
                                  : []
                              }
                              onChange={(vals) =>
                                update({
                                  default_value: vals.length > 0 ? vals : undefined,
                                  required: false,
                                })
                              }
                              placeholder="Pick default options"
                            />
                          ) : (
                            <select
                              className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
                              value={data.default_value != null ? String(data.default_value) : ''}
                              onChange={(e) =>
                                update({
                                  default_value: e.target.value || undefined,
                                  required: false,
                                })
                              }
                            >
                              <option value="" disabled>
                                Select a default…
                              </option>
                              {optionItems.map((o) => (
                                <option key={o.value} value={o.value}>
                                  {o.label}
                                </option>
                              ))}
                            </select>
                          ))}
                      </div>
                    </>
                  ) : (
                    <>
                      <DynamicSourceSection
                        flowId={flowId}
                        attachments={attachments}
                        optionSourceKind={optionSourceKind}
                        sourceConfig={sourceConfig}
                        setSourceConfig={setSourceConfig}
                        setObjectType={setObjectType}
                        staticFilters={staticFilters}
                        setStaticFilters={setStaticFilters}
                      />

                      <div className="space-y-2 pt-1">
                        <p className="text-sm font-medium text-foreground">Selection behavior</p>
                        <div className="grid grid-cols-2 gap-1.5">
                          {(
                            [
                              ['required', 'Required'],
                              ['optional', 'Optional'],
                            ] as const
                          ).map(([mode, label]) => {
                            const active =
                              mode === 'required' ? data.required === true : data.required !== true;
                            return (
                              <button
                                key={mode}
                                type="button"
                                onClick={() => setSelectionBehavior(mode)}
                                className={`rounded border px-2 py-1.5 text-xs font-medium transition-colors ${
                                  active
                                    ? 'border-primary bg-primary/10 text-foreground'
                                    : 'border-border text-muted-foreground hover:bg-accent'
                                }`}
                              >
                                {label}
                              </button>
                            );
                          })}
                        </div>
                        <p className="text-[11px] text-muted-foreground">
                          {data.required === true
                            ? 'Operator must choose a value; no blank option is offered.'
                            : 'May be left empty; a blank option is always available.'}
                        </p>
                      </div>
                    </>
                  )}
                </div>
              )}
            </>
          )}
        </TabsContent>

        {/* Validation tab */}
        <TabsContent value="validation" className="flex-1 overflow-y-auto px-4 py-3 space-y-4 mt-0">
          {isSection ? (
            <p className="text-sm text-muted-foreground">Sections have no validation.</p>
          ) : manifest?.capabilities?.supports_validation && validationOps.length > 0 ? (
            <ValidationEditor
              ops={validationOps}
              root={readRoot(fieldConfig)}
              availableFields={availableFields.filter(
                (f) => f.field_id !== (data.field_id as string),
              )}
              flowId={flowId}
              onChange={setRoot}
            />
          ) : (
            <p className="text-sm text-muted-foreground">
              This field type has no configurable validation.
            </p>
          )}
        </TabsContent>
      </Tabs>
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1.5">
      <Label className="text-xs font-medium">{label}</Label>
      {children}
    </div>
  );
}

const DELIMITER_PRESETS: { value: string; label: string }[] = [
  { value: ',', label: 'Comma ( , )' },
  { value: ';', label: 'Semicolon ( ; )' },
  { value: '\t', label: 'Tab' },
  { value: '|', label: 'Pipe ( | )' },
];

/** Everything below the source picker for a *dynamic* source: CSV file/column
 * configuration (when applicable), the cascading hint, and the fixed-filters
 * editor. Owns the CSV preview (columns + values) so both the column pickers
 * and the filter editor can offer real data — a child component because the
 * parent inspector renders hook-free.
 */
function DynamicSourceSection({
  flowId,
  attachments,
  optionSourceKind,
  sourceConfig,
  setSourceConfig,
  setObjectType,
  staticFilters,
  setStaticFilters,
}: {
  flowId?: string;
  attachments: { id: string; filename: string }[];
  optionSourceKind: string;
  sourceConfig: Record<string, unknown>;
  setSourceConfig: (patch: Record<string, unknown>) => void;
  setObjectType: (objectType: string | undefined) => void;
  staticFilters: Record<string, { static_value?: unknown }>;
  setStaticFilters: (next: Record<string, { static_value?: unknown }>) => void;
}) {
  const isCsv = optionSourceKind === 'attachment.csv';
  const isObjects = optionSourceKind === 'inventory.objects';
  const objectTypes = useInventoryObjectTypes();
  const objectTypeManifest = isObjects
    ? (objectTypes.data ?? []).find((type) => type.id === String(sourceConfig.object_type ?? ''))
    : undefined;
  const filename = (sourceConfig.filename as string) ?? '';
  const delimiter = csvDelimiter(sourceConfig);
  const hasHeader = csvHasHeader(sourceConfig);
  // Depend on the resolved id, not the attachments array identity, so a parent
  // re-render can't retrigger the fetch for an unchanged selection.
  const attachmentId = isCsv ? attachments.find((a) => a.filename === filename)?.id : undefined;
  const preview = useCsvAttachmentPreview(flowId, attachmentId, delimiter, hasHeader);

  // Filter-key suggestions: a CSV source accepts any of its column names;
  // inventory sources have a fixed key vocabulary.
  const keySuggestions = isCsv
    ? preview.columns
    : isObjects
      ? [
          ...(KNOWN_FILTER_KEYS[optionSourceKind] ?? []),
          ...manifestAttributeKeys(objectTypeManifest).map((key) => `attr.${key}`),
        ]
      : (KNOWN_FILTER_KEYS[optionSourceKind] ?? []);
  const valueSuggestionsFor = (key: string): string[] =>
    isCsv ? (preview.valuesByColumn[key] ?? []) : [];

  return (
    <>
      {isCsv && (
        <CsvSourceConfig
          attachments={attachments}
          sourceConfig={sourceConfig}
          setSourceConfig={setSourceConfig}
          preview={preview}
        />
      )}
      {isObjects && (
        <ObjectsSourceConfig
          types={objectTypes.data ?? []}
          sourceConfig={sourceConfig}
          setSourceConfig={setSourceConfig}
          setObjectType={setObjectType}
        />
      )}

      <p className="rounded-md bg-muted/50 px-3 py-2 text-[11px] text-muted-foreground">
        Options load at run time from <code>{optionSourceKind}</code>. To let another field narrow
        these options, connect the fields and add a <strong>Filter options</strong> relation to the
        edge.
      </p>

      <StaticFiltersEditor
        filters={staticFilters}
        onChange={setStaticFilters}
        keySuggestions={keySuggestions}
        valueSuggestionsFor={valueSuggestionsFor}
      />
    </>
  );
}

/** Attribute keys a manifest declares, for value-field and filter suggestions. */
function manifestAttributeKeys(manifest: InventoryObjectTypeManifest | undefined): string[] {
  const schema = manifest?.field_schema as { properties?: Record<string, unknown> } | undefined;
  const properties = schema?.properties;
  return properties && typeof properties === 'object' ? Object.keys(properties).sort() : [];
}

const SELECT_CLASS =
  'h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring';

/** Object type + value field configuration for the inventory.objects option source. */
function ObjectsSourceConfig({
  types,
  sourceConfig,
  setSourceConfig,
  setObjectType,
}: {
  types: InventoryObjectTypeManifest[];
  sourceConfig: Record<string, unknown>;
  setSourceConfig: (patch: Record<string, unknown>) => void;
  setObjectType: (objectType: string | undefined) => void;
}) {
  const objectType = String(sourceConfig.object_type ?? '');
  const valueField = String(sourceConfig.value_field ?? '');
  const manifest = types.find((type) => type.id === objectType);
  const typeChoices = types.map((type) => ({
    id: type.id,
    label: type.plural ?? type.display_name,
  }));
  if (objectType && !types.some((type) => type.id === objectType)) {
    typeChoices.unshift({ id: objectType, label: objectType });
  }
  const valueChoices = [
    { value: '', label: 'Object id (default)' },
    { value: 'external_id', label: 'External id' },
    { value: 'name', label: 'Name' },
    ...manifestAttributeKeys(manifest).map((key) => ({
      value: `attr.${key}`,
      label: `Attribute: ${key}`,
    })),
  ];
  if (valueField && !valueChoices.some((choice) => choice.value === valueField)) {
    valueChoices.unshift({ value: valueField, label: valueField });
  }

  return (
    <div className="space-y-2">
      <Field label="Object type *">
        {typeChoices.length > 0 ? (
          <select
            className={SELECT_CLASS}
            value={objectType}
            onChange={(e) => setObjectType(e.target.value || undefined)}
          >
            <option value="">Select an object type…</option>
            {typeChoices.map((choice) => (
              <option key={choice.id} value={choice.id}>
                {choice.label}
              </option>
            ))}
          </select>
        ) : (
          <Input
            className="h-8 text-sm font-mono"
            value={objectType}
            onChange={(e) => setObjectType(e.target.value || undefined)}
            placeholder="ip_prefix"
          />
        )}
        <p className="mt-1 text-xs text-muted-foreground">
          {types.length > 0
            ? 'A type an installed inventory provider syncs (prefixes, VLANs, …); the options are its synced rows.'
            : 'No object types are registered on this instance yet; enter the id a provider plugin will serve.'}
        </p>
      </Field>

      <Field label="Value field">
        <select
          className={SELECT_CLASS}
          value={valueField}
          onChange={(e) => setSourceConfig({ value_field: e.target.value || undefined })}
        >
          {valueChoices.map((choice) => (
            <option key={choice.value || 'id'} value={choice.value}>
              {choice.label}
            </option>
          ))}
        </select>
        <p className="mt-1 text-xs text-muted-foreground">
          What the run receives for a picked option: the object&apos;s id, or a field a step can use
          as is (a VLAN&apos;s VID, a prefix). Rows sharing a value become one option.
        </p>
      </Field>
    </div>
  );
}

/** Attachment + column configuration for the attachment.csv option source. */
function CsvSourceConfig({
  attachments,
  sourceConfig,
  setSourceConfig,
  preview,
}: {
  attachments: { id: string; filename: string }[];
  sourceConfig: Record<string, unknown>;
  setSourceConfig: (patch: Record<string, unknown>) => void;
  preview: CsvPreview;
}) {
  const filename = (sourceConfig.filename as string) ?? '';
  const delimiter = csvDelimiter(sourceConfig);
  const hasHeader = csvHasHeader(sourceConfig);
  const headerColumns = preview.columns;

  // What the operator will see: resolve the effective value/label columns the
  // same way the server does (value defaults to the first column, label to the
  // value column) and show the first few distinct options.
  const valueColumn = (sourceConfig.value_column as string) || headerColumns[0] || '';
  const labelColumn = (sourceConfig.label_column as string) || valueColumn;
  const sampleOptions: { value: string; label: string }[] = [];
  if (valueColumn && preview.rows.length > 0) {
    const seen = new Set<string>();
    for (const row of preview.rows) {
      const value = row[valueColumn] ?? '';
      if (value === '' || seen.has(value)) continue;
      seen.add(value);
      sampleOptions.push({ value, label: row[labelColumn] || value });
      if (seen.size >= 25) break;
    }
  }

  const filenames = attachments.map((a) => a.filename);
  const filenameChoices =
    filename && !filenames.includes(filename) ? [filename, ...filenames] : filenames;
  const delimiterChoices = DELIMITER_PRESETS.some((p) => p.value === delimiter)
    ? DELIMITER_PRESETS
    : [{ value: delimiter, label: `Custom ( ${delimiter} )` }, ...DELIMITER_PRESETS];

  return (
    <div className="space-y-2">
      <Field label="Attachment file *">
        {filenames.length > 0 ? (
          <select
            className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
            value={filename}
            onChange={(e) => setSourceConfig({ filename: e.target.value || undefined })}
          >
            <option value="">Select a file…</option>
            {filenameChoices.map((f) => (
              <option key={f} value={f}>
                {f}
              </option>
            ))}
          </select>
        ) : (
          <Input
            className="h-8 text-sm font-mono"
            value={filename}
            onChange={(e) => setSourceConfig({ filename: e.target.value || undefined })}
            placeholder="data/options.csv"
          />
        )}
        <p className="mt-1 text-xs text-muted-foreground">
          {filenames.length > 0
            ? "A CSV-style file on this flow's Attachments tab."
            : 'No files on this flow yet — upload one on the Files tab, then pick it here.'}
        </p>
      </Field>

      <div className="grid grid-cols-2 gap-2">
        <ColumnField
          label="Value column"
          value={(sourceConfig.value_column as string) ?? ''}
          placeholder="first column"
          columns={headerColumns}
          onChange={(v) => setSourceConfig({ value_column: v })}
        />
        <ColumnField
          label="Label column"
          value={(sourceConfig.label_column as string) ?? ''}
          placeholder="= value column"
          columns={headerColumns}
          onChange={(v) => setSourceConfig({ label_column: v })}
        />
      </div>

      <ColumnField
        label="Description column"
        value={(sourceConfig.description_column as string) ?? ''}
        placeholder="optional"
        columns={headerColumns}
        onChange={(v) => setSourceConfig({ description_column: v })}
      />

      <div className="grid grid-cols-2 gap-2 items-end">
        <Field label="Delimiter">
          <select
            className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
            value={delimiter}
            onChange={(e) => {
              const next = e.target.value;
              setSourceConfig({ delimiter: next === ',' ? undefined : next });
            }}
          >
            {delimiterChoices.map((p) => (
              <option key={p.value} value={p.value}>
                {p.label}
              </option>
            ))}
          </select>
        </Field>
        <div className="flex items-center justify-between py-1">
          <p className="text-sm font-medium text-foreground">Header row</p>
          <button
            type="button"
            role="switch"
            aria-label="Header row"
            aria-checked={hasHeader}
            onClick={() => setSourceConfig({ has_header: !hasHeader })}
            className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors focus:outline-none ${
              hasHeader ? 'bg-primary' : 'bg-muted-foreground/30'
            }`}
          >
            <span
              className={`inline-block h-4 w-4 rounded-full bg-background shadow-sm transition-transform ${
                hasHeader ? 'translate-x-6' : 'translate-x-1'
              }`}
            />
          </button>
        </div>
      </div>

      {sampleOptions.length > 0 && (
        <div className="space-y-1 pt-1">
          <p className="text-[10px] font-medium text-muted-foreground">
            Options preview — {preview.rows.length >= 500 ? '500+' : preview.rows.length} row
            {preview.rows.length === 1 ? '' : 's'} →{' '}
            {sampleOptions.length > 25 ? '25+' : sampleOptions.length} option
            {sampleOptions.length === 1 ? '' : 's'}
          </p>
          <div className="flex flex-wrap gap-1">
            {sampleOptions.slice(0, 8).map((o) => (
              <span
                key={o.value}
                className="rounded bg-muted px-1.5 py-0.5 text-[10px] text-foreground"
                title={o.label === o.value ? o.value : `${o.label} → ${o.value}`}
              >
                {o.label}
              </span>
            ))}
            {sampleOptions.length > 8 && (
              <span className="text-[10px] text-muted-foreground">
                +{sampleOptions.length - 8} more
              </span>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

/** Column picker: a dropdown when the file's header is known, free text otherwise. */
function ColumnField({
  label,
  value,
  placeholder,
  columns,
  onChange,
}: {
  label: string;
  value: string;
  placeholder: string;
  columns: string[];
  onChange: (value: string | undefined) => void;
}) {
  if (columns.length === 0) {
    return (
      <Field label={label}>
        <Input
          className="h-8 text-sm font-mono"
          value={value}
          onChange={(e) => onChange(e.target.value || undefined)}
          placeholder={placeholder}
        />
      </Field>
    );
  }
  const choices = value && !columns.includes(value) ? [value, ...columns] : columns;
  return (
    <Field label={label}>
      <select
        className="h-8 w-full rounded border border-border bg-background px-2 text-sm font-mono focus:outline-none focus:ring-1 focus:ring-ring"
        value={value}
        onChange={(e) => onChange(e.target.value || undefined)}
      >
        <option value="">{placeholder}</option>
        {choices.map((c) => (
          <option key={c} value={c}>
            {c}
          </option>
        ))}
      </select>
    </Field>
  );
}

/** Key/value rows for always-on static filters on a dynamic option source. */
function StaticFiltersEditor({
  filters,
  onChange,
  keySuggestions = [],
  valueSuggestionsFor,
}: {
  filters: Record<string, { static_value?: unknown }>;
  onChange: (next: Record<string, { static_value?: unknown }>) => void;
  /** Known filter keys for the source (inventory vocabulary / CSV columns). */
  keySuggestions?: string[];
  /** Known values for a given key (e.g. a CSV column's distinct values). */
  valueSuggestionsFor?: (key: string) => string[];
}) {
  const entries = Object.entries(filters).filter(
    ([, cfg]) => cfg && typeof cfg === 'object' && 'static_value' in cfg,
  );

  const setEntry = (index: number, key: string, value: string) => {
    const nextKey = key.trimStart();
    // Renaming a row onto another row's key would silently merge the two
    // (object keys are unique) — ignore the keystroke that would collide;
    // the compiler already flags duplicate keys authored via raw JSON.
    if (entries.some(([k], i) => i !== index && k === nextKey && nextKey !== '')) return;
    const next: Record<string, { static_value?: unknown }> = {};
    entries.forEach(([k, cfg], i) => {
      // Keep the row even while its key is still blank so a value typed first
      // isn't dropped — the compiler ignores empty keys until one is named.
      if (i === index) next[nextKey] = { static_value: value === '' ? null : value };
      else next[k] = cfg;
    });
    onChange(next);
  };

  const removeEntry = (index: number) => {
    const next: Record<string, { static_value?: unknown }> = {};
    entries.forEach(([k, cfg], i) => {
      if (i !== index) next[k] = cfg;
    });
    onChange(next);
  };

  return (
    <div className="space-y-2 pt-1">
      <p className="text-sm font-medium text-foreground">Fixed filters</p>
      <p className="text-[11px] text-muted-foreground">
        Always-on constraints for this source (e.g. <code>provider_type</code> = <code>netbox</code>
        , or <code>parent_id</code> left empty for top-level sites only).
      </p>
      {entries.map(([key, cfg], i) => {
        const valueSuggestions = valueSuggestionsFor?.(key) ?? [];
        return (
          <div key={i} className="flex items-center gap-2">
            <Input
              className="h-8 text-sm font-mono"
              aria-label="Filter key"
              value={key}
              onChange={(e) => setEntry(i, e.target.value, valueText(cfg))}
              placeholder="filter key"
              list={keySuggestions.length > 0 ? `fixed-filter-keys-${i}` : undefined}
            />
            {keySuggestions.length > 0 && (
              <datalist id={`fixed-filter-keys-${i}`}>
                {keySuggestions.map((k) => (
                  <option key={k} value={k} />
                ))}
              </datalist>
            )}
            <Input
              className="h-8 text-sm font-mono"
              aria-label="Filter value"
              value={valueText(cfg)}
              onChange={(e) => setEntry(i, key, e.target.value)}
              placeholder="empty = unset"
              list={valueSuggestions.length > 0 ? `fixed-filter-values-${i}` : undefined}
            />
            {valueSuggestions.length > 0 && (
              <datalist id={`fixed-filter-values-${i}`}>
                {valueSuggestions.map((v) => (
                  <option key={v} value={v} />
                ))}
              </datalist>
            )}
            <button
              type="button"
              onClick={() => removeEntry(i)}
              className="p-1 text-muted-foreground hover:text-destructive shrink-0"
              aria-label="Remove filter"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          </div>
        );
      })}
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="w-full gap-1.5 text-xs"
        onClick={() => {
          // One pending blank-key row at a time: overwriting it would discard
          // whatever the author already typed into its value box.
          if ('' in filters) return;
          onChange({ ...filters, '': { static_value: null } });
        }}
      >
        <Plus className="h-3.5 w-3.5" />
        Add fixed filter
      </Button>
    </div>
  );
}

function valueText(cfg: { static_value?: unknown }): string {
  const v = cfg?.static_value;
  return v == null ? '' : String(v);
}

export const NOTE_TEXT_MAX_LENGTH = 4000;

/** Inspector for a form note: an optional heading and a Markdown body. */
function NoteInspector({
  node,
  problems,
  onChange,
  onClose,
}: {
  node: Node;
  problems: ValidationProblem[];
  onChange: (nodeId: string, data: Record<string, unknown>) => void;
  onClose: () => void;
}) {
  const data = (node.data ?? {}) as Record<string, unknown>;
  const text = (data.description as string) ?? '';
  const update = (patch: Record<string, unknown>) => onChange(node.id, { ...data, ...patch });

  return (
    <div className="flex flex-col h-full">
      <div className="flex items-start gap-2.5 px-4 py-3 border-b border-border">
        <div className="flex h-8 w-8 items-center justify-center rounded-lg border border-border bg-muted shrink-0">
          <StickyNote className="h-4 w-4 text-muted-foreground" />
        </div>
        <div className="flex-1 min-w-0">
          <p className="text-sm font-semibold text-foreground truncate">
            {(data.label as string) || 'Note'}
          </p>
          <p className="text-xs text-muted-foreground">Note</p>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="p-1 rounded hover:bg-accent text-muted-foreground hover:text-foreground shrink-0"
          aria-label="Close"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      {problems.length > 0 && (
        <div className="px-4 py-2 border-b border-border space-y-1 bg-destructive/5">
          {problems.map((p, i) => (
            <p
              key={i}
              className={`text-xs ${p.severity === 'error' ? 'text-destructive' : 'text-warning'}`}
            >
              {p.severity === 'error' ? '✕' : '⚠'} {p.message}
            </p>
          ))}
        </div>
      )}

      <div className="flex-1 overflow-y-auto px-4 py-3 space-y-4">
        <Field label="Heading">
          <Input
            className="h-8 text-sm"
            value={(data.label as string) ?? ''}
            onChange={(e) => update({ label: e.target.value })}
            placeholder="Optional, e.g. Before you start"
          />
        </Field>

        <MarkdownNoteEditor
          id={`note-text-${node.id}`}
          label="Text"
          labelClassName="text-xs font-medium"
          value={text}
          maxLength={NOTE_TEXT_MAX_LENGTH}
          height={220}
          placeholder="Instructions shown to the person filling in the form"
          onChange={(value) => update({ description: value })}
        />

        <p className="rounded-md bg-muted/50 px-3 py-2 text-[11px] text-muted-foreground">
          A note shows in the run form at its place on the canvas, in a row of its own. It never
          becomes an input value. Inside a section it shows in that section; outside every section
          it shows between the sections above and below it.
        </p>
      </div>
    </div>
  );
}
