// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Schema-driven form for a flat config object, rendered from a JSON Schema
 * (as produced by a pydantic model's `model_json_schema()`).
 *
 * Picks a typed control per property: secret-ref fields use {@link SecretInput},
 * reference fields ({@code x_reference}) render a select populated by the caller,
 * enums/consts render a select, booleans a checkbox, numbers/strings their inputs,
 * and anything structural (objects/arrays) falls back to a per-field JSON editor.
 * Field labels/descriptions and required/min/max validation come from the schema.
 */
import { type ReactNode, useEffect, useMemo, useRef, useState } from 'react';

import { SecretInput } from '@/components/SecretInput';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Textarea } from '@/components/ui/textarea';

export type JsonSchema = Record<string, unknown>;
export interface ReferenceOption {
  value: string;
  label: string;
}
export interface ReferenceState {
  loading?: boolean;
  error?: string;
}

type ControlKind =
  | 'secret'
  | 'reference'
  | 'enum'
  | 'const'
  | 'boolean'
  | 'number'
  | 'string'
  | 'json';

interface FieldDescriptor {
  name: string;
  title: string;
  description?: string;
  required: boolean;
  control: ControlKind;
  enumValues: (string | number)[];
  constValue?: unknown;
  referenceKind?: string;
  integer: boolean;
  minimum?: number;
  maximum?: number;
  exclusiveMinimum?: number;
  exclusiveMaximum?: number;
  default?: unknown;
  /** What an unset value reads as in the JSON editor: null, [] or {} (json control). */
  jsonEmpty: unknown;
  /** Name of the base field this field overrides when set (schema key x_fallback_of). */
  fallbackOf?: string;
}

// ── small typed accessors over the untyped schema blob ────────────────────────
function asRecord(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}
function asString(value: unknown): string | undefined {
  return typeof value === 'string' ? value : undefined;
}
function asNumber(value: unknown): number | undefined {
  return typeof value === 'number' ? value : undefined;
}
function asArray(value: unknown): unknown[] | undefined {
  return Array.isArray(value) ? value : undefined;
}

function resolveRef(ref: string, root: JsonSchema): JsonSchema {
  const parts = ref.replace(/^#\//, '').split('/');
  let current: unknown = root;
  for (const part of parts) {
    current = asRecord(current)?.[decodeURIComponent(part)];
  }
  return asRecord(current) ?? {};
}

interface Structural {
  type?: string;
  /** The schema admits null as well as `type` (a pydantic `list[str] | None`). */
  nullable?: boolean;
  enumValues: (string | number)[];
  constValue?: unknown;
  minimum?: number;
  maximum?: number;
  exclusiveMinimum?: number;
  exclusiveMaximum?: number;
}

/** Drill through $ref / allOf / anyOf(non-null) to the underlying scalar shape. */
function resolveStructural(node: unknown, root: JsonSchema, depth = 0): Structural {
  const record = asRecord(node) ?? {};
  if (depth > 10) return { enumValues: [] };

  const ref = asString(record['$ref']);
  if (ref) return resolveStructural(resolveRef(ref, root), root, depth + 1);

  const allOf = asArray(record['allOf']);
  if (allOf && allOf.length === 1) return resolveStructural(allOf[0], root, depth + 1);

  const variants = asArray(record['anyOf']) ?? asArray(record['oneOf']);
  if (variants) {
    const nonNull = variants.filter((entry) => asRecord(entry)?.['type'] !== 'null');
    if (nonNull.length > 0) {
      const resolved = resolveStructural(nonNull[0], root, depth + 1);
      // Drilling to the non-null variant is what picks the control; remember that the
      // null was there, because for a JSON field null and an empty value are different
      // answers -- a nullable list left null usually means "no opinion", while [] means
      // "none of them".
      return nonNull.length < variants.length ? { ...resolved, nullable: true } : resolved;
    }
  }

  const enumValues = (asArray(record['enum']) ?? []).filter(
    (entry): entry is string | number => typeof entry === 'string' || typeof entry === 'number',
  );
  return {
    type: asString(record['type']),
    enumValues,
    constValue: 'const' in record ? record['const'] : undefined,
    minimum: asNumber(record['minimum']),
    maximum: asNumber(record['maximum']),
    exclusiveMinimum: asNumber(record['exclusiveMinimum']),
    exclusiveMaximum: asNumber(record['exclusiveMaximum']),
  };
}

function looksLikeSecret(name: string): boolean {
  // A *_file field names a PATH to a credential, never the credential. It has to hold a
  // literal like /run/secrets/hegemony_vault_api_secret_id, so offering the secret
  // picker asks for a {{ }} placeholder the field cannot use -- and the host agrees:
  // SENSITIVE_FIELDS_BASELINE lists no *_file field. Checked before the keyword test,
  // which would otherwise catch api_secret_id_file on "secret" while leaving its
  // api_role_id_file sibling a plain box: same kind of value, two different controls.
  if (/_file$/i.test(name)) {
    return false;
  }
  return /(_ref$|secret|token|password)/i.test(name);
}

function describeField(
  name: string,
  fieldSchema: JsonSchema,
  root: JsonSchema,
  required: boolean,
  providerDefault: unknown,
): FieldDescriptor {
  const structural = resolveStructural(fieldSchema, root);
  const referenceKind = asString(fieldSchema['x_reference']);
  // x_secret_ref is tri-state on purpose: true means "is a credential", false means
  // "is definitely not" and suppresses the name guess, absent means "no opinion, guess
  // from the name". Without the false case a schema had no way to correct a wrong guess.
  const declaredSecret = fieldSchema['x_secret_ref'];
  const isSecret =
    declaredSecret === true ||
    (declaredSecret !== false &&
      structural.type === 'string' &&
      !referenceKind &&
      looksLikeSecret(name));

  let control: ControlKind;
  if (isSecret) {
    control = 'secret';
  } else if (referenceKind) {
    control = 'reference';
  } else if (structural.enumValues.length > 0) {
    control = 'enum';
  } else if (structural.constValue !== undefined) {
    control = 'const';
  } else if (structural.type === 'boolean') {
    control = 'boolean';
  } else if (structural.type === 'integer' || structural.type === 'number') {
    control = 'number';
  } else if (structural.type === 'string') {
    control = 'string';
  } else {
    control = 'json';
  }

  return {
    name,
    title: asString(fieldSchema['title']) ?? name,
    description: asString(fieldSchema['description']),
    required,
    control,
    enumValues: structural.enumValues,
    constValue: structural.constValue,
    referenceKind,
    integer: structural.type === 'integer',
    minimum: structural.minimum,
    maximum: structural.maximum,
    exclusiveMinimum: structural.exclusiveMinimum,
    exclusiveMaximum: structural.exclusiveMaximum,
    jsonEmpty: structural.nullable ? null : structural.type === 'array' ? [] : {},
    default: 'default' in fieldSchema ? fieldSchema['default'] : providerDefault,
    fallbackOf: asString(fieldSchema['x_fallback_of']),
  };
}

export function describeFields(
  schema: JsonSchema,
  providerDefault: Record<string, unknown> = {},
): FieldDescriptor[] {
  const properties = asRecord(schema['properties']) ?? {};
  const required = new Set(
    (asArray(schema['required']) ?? []).filter((v): v is string => typeof v === 'string'),
  );
  return Object.entries(properties).map(([name, sub]) =>
    describeField(name, asRecord(sub) ?? {}, schema, required.has(name), providerDefault[name]),
  );
}

/** Build an initial config: schema defaults overlaid with the provider's curated defaults. */
export function buildInitialConfig(
  schema: JsonSchema,
  providerDefault: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const field of describeFields(schema, providerDefault)) {
    if (field.default !== undefined) {
      out[field.name] = field.default;
    } else if (field.constValue !== undefined) {
      out[field.name] = field.constValue;
    }
  }
  return out;
}

function mergeConfigValue(defaultValue: unknown, currentValue: unknown): unknown {
  const defaultRecord = asRecord(defaultValue);
  const currentRecord = asRecord(currentValue);

  if (defaultRecord && currentRecord) {
    const merged: Record<string, unknown> = { ...defaultRecord };
    for (const [key, value] of Object.entries(currentRecord)) {
      merged[key] = mergeConfigValue(defaultRecord[key], value);
    }
    return merged;
  }

  return currentValue;
}

/** Hydrate an existing config with schema/provider defaults for edit-mode rendering. */
export function hydrateConfig(
  schema: JsonSchema,
  providerDefault: Record<string, unknown>,
  currentValue: Record<string, unknown>,
): Record<string, unknown> {
  const defaults = buildInitialConfig(schema, providerDefault);
  const merged: Record<string, unknown> = { ...defaults };

  for (const [key, value] of Object.entries(currentValue)) {
    merged[key] = mergeConfigValue(defaults[key], value);
  }

  return merged;
}

function isEmpty(value: unknown): boolean {
  return value === undefined || value === null || value === '';
}

/** Required + numeric-range validation derived from the schema. Server stays the backstop. */
export function validateConfig(
  schema: JsonSchema,
  value: Record<string, unknown>,
): Record<string, string> {
  const errors: Record<string, string> = {};
  for (const field of describeFields(schema)) {
    const current = value[field.name];
    if (field.required && isEmpty(current)) {
      errors[field.name] = `${field.title} is required.`;
      continue;
    }
    if (field.control === 'number') {
      if (isEmpty(current)) continue;
      if (typeof current !== 'number' || !Number.isFinite(current)) {
        errors[field.name] = `${field.title} must be a number.`;
        continue;
      }
      if (field.integer && !Number.isInteger(current)) {
        errors[field.name] = `${field.title} must be a whole number.`;
      } else if (field.exclusiveMinimum !== undefined && current <= field.exclusiveMinimum) {
        errors[field.name] = `${field.title} must be greater than ${field.exclusiveMinimum}.`;
      } else if (field.minimum !== undefined && current < field.minimum) {
        errors[field.name] = `${field.title} must be at least ${field.minimum}.`;
      } else if (field.exclusiveMaximum !== undefined && current >= field.exclusiveMaximum) {
        errors[field.name] = `${field.title} must be less than ${field.exclusiveMaximum}.`;
      } else if (field.maximum !== undefined && current > field.maximum) {
        errors[field.name] = `${field.title} must be at most ${field.maximum}.`;
      }
    }
  }
  return errors;
}

interface SchemaFormProps {
  schema: JsonSchema;
  value: Record<string, unknown>;
  onChange: (next: Record<string, unknown>) => void;
  providerDefaults?: Record<string, unknown>;
  references?: Record<string, ReferenceOption[]>;
  referenceStates?: Record<string, ReferenceState>;
  disabled?: boolean;
  /** Fields rendered by a provider-specific editor beside this generic form. */
  omitFields?: readonly string[];
  /** Reports the current field error map (required/range + JSON parse errors). */
  onValidityChange?: (errors: Record<string, string>) => void;
  /** Platform configuration forms only: secret fields may use {{ env() }} / {{ file() }}. */
  allowEnvAndFile?: boolean;
}

const EMPTY_OMIT_FIELDS: readonly string[] = [];

export function SchemaForm({
  schema,
  value,
  onChange,
  providerDefaults = {},
  references = {},
  referenceStates = {},
  disabled = false,
  omitFields = EMPTY_OMIT_FIELDS,
  onValidityChange,
  allowEnvAndFile = false,
}: SchemaFormProps) {
  const omitted = useMemo(() => new Set(omitFields), [omitFields]);
  const fields = useMemo(
    () => describeFields(schema, providerDefaults).filter((field) => !omitted.has(field.name)),
    [omitted, providerDefaults, schema],
  );
  // x_fallback_of wiring: an override field inherits its base field's value when empty,
  // and a base field can be legitimately empty when overrides cover every component.
  const fieldsByName = useMemo(() => new Map(fields.map((field) => [field.name, field])), [fields]);
  const overridesByBase = useMemo(() => {
    const map = new Map<string, FieldDescriptor[]>();
    for (const field of fields) {
      if (!field.fallbackOf) continue;
      map.set(field.fallbackOf, [...(map.get(field.fallbackOf) ?? []), field]);
    }
    return map;
  }, [fields]);
  const [touched, setTouched] = useState<Set<string>>(new Set());
  const [jsonErrors, setJsonErrors] = useState<Record<string, string>>({});

  const schemaErrors = useMemo(() => validateConfig(schema, value), [schema, value]);
  const allErrors = useMemo(() => ({ ...schemaErrors, ...jsonErrors }), [schemaErrors, jsonErrors]);

  const reportedRef = useRef<string>('');
  useEffect(() => {
    const serialized = JSON.stringify(allErrors);
    if (serialized !== reportedRef.current) {
      reportedRef.current = serialized;
      onValidityChange?.(allErrors);
    }
  }, [allErrors, onValidityChange]);

  const setField = (name: string, next: unknown) => {
    const updated = { ...value };
    if (next === undefined) {
      delete updated[name];
    } else {
      updated[name] = next;
    }
    onChange(updated);
  };
  const markTouched = (name: string) =>
    setTouched((prev) => (prev.has(name) ? prev : new Set(prev).add(name)));
  const setJsonError = (name: string, message: string | null) =>
    setJsonErrors((prev) => {
      if (message === null) {
        if (!(name in prev)) return prev;
        const next = { ...prev };
        delete next[name];
        return next;
      }
      if (prev[name] === message) return prev;
      return { ...prev, [name]: message };
    });

  const primary = fields.filter((field) => field.required || field.default === undefined);
  const advanced = fields.filter((field) => !field.required && field.default !== undefined);
  const [showAdvanced, setShowAdvanced] = useState(false);

  const renderField = (field: FieldDescriptor) => {
    const error = touched.has(field.name) ? allErrors[field.name] : undefined;
    const refOptions = field.referenceKind ? (references[field.referenceKind] ?? []) : [];
    const referenceState = field.referenceKind ? referenceStates[field.referenceKind] : undefined;
    const referenceMessage = referenceState?.error;

    // Fallback-relationship hints track the CURRENT form values, so an override field
    // shows what it inherits right now and a base field shows when overrides cover it.
    // (SecretInput's helpText takes precedence over its own hint props, so the full
    // string is computed here.)
    const secretHelpText = (): string | undefined => {
      if (!isEmpty(value[field.name])) {
        return field.description;
      }

      if (field.fallbackOf) {
        const baseTitle = fieldsByName.get(field.fallbackOf)?.title ?? field.fallbackOf;
        const baseValue = value[field.fallbackOf];
        // Never echo the base field's value: fallback bases are secret fields, so the
        // help text would print a just-typed credential in the clear.
        return isEmpty(baseValue)
          ? `Inherits ${baseTitle} (not set)`
          : `Inherits ${baseTitle} — set a value to override for this component`;
      }

      const overrides = overridesByBase.get(field.name) ?? [];
      if (overrides.length > 0 && overrides.every((override) => !isEmpty(value[override.name]))) {
        return `Not set directly — covered by ${overrides.map((override) => override.title).join(' and ')}`;
      }

      return field.description;
    };

    // SecretInput renders its own label/help, so handle it before the shared wrapper.
    if (field.control === 'secret') {
      return (
        <SecretInput
          key={field.name}
          containerTestId={`schema-secret-field-${field.name}`}
          label={field.title}
          required={field.required}
          value={String(value[field.name] ?? '')}
          onChange={(next) => {
            markTouched(field.name);
            setField(field.name, next === '' ? undefined : next);
          }}
          helpText={secretHelpText()}
          allowEnvAndFile={allowEnvAndFile}
        />
      );
    }

    let control: ReactNode;
    switch (field.control) {
      case 'reference':
        control = (
          <Select
            value={String(value[field.name] ?? '')}
            onValueChange={(next) => {
              markTouched(field.name);
              setField(field.name, next === '' ? undefined : next);
            }}
            disabled={disabled || referenceState?.loading === true || !!referenceMessage}
          >
            <SelectTrigger id={field.name}>
              <SelectValue
                placeholder={
                  referenceState?.loading
                    ? 'Loading options...'
                    : referenceMessage
                      ? 'Options unavailable'
                      : refOptions.length === 0
                        ? 'No options available'
                        : 'Select...'
                }
              />
            </SelectTrigger>
            <SelectContent>
              {refOptions.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        );
        break;
      case 'enum':
        control = (
          <Select
            value={String(value[field.name] ?? '')}
            onValueChange={(next) => {
              markTouched(field.name);
              const original = field.enumValues.find((entry) => String(entry) === next);
              setField(field.name, original ?? next);
            }}
            disabled={disabled}
          >
            <SelectTrigger id={field.name}>
              <SelectValue placeholder="Select…" />
            </SelectTrigger>
            <SelectContent>
              {field.enumValues.map((entry) => (
                <SelectItem key={String(entry)} value={String(entry)}>
                  {String(entry)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        );
        break;
      case 'const':
        control = (
          <Input id={field.name} value={String(field.constValue ?? '')} disabled readOnly />
        );
        break;
      case 'boolean':
        control = (
          <label className="flex items-center gap-2 text-sm">
            <Checkbox
              checked={value[field.name] === true}
              disabled={disabled}
              onCheckedChange={(checked) => {
                markTouched(field.name);
                setField(field.name, checked === true);
              }}
            />
            {field.title}
          </label>
        );
        break;
      case 'number':
        control = (
          <Input
            id={field.name}
            type="number"
            value={typeof value[field.name] === 'number' ? String(value[field.name]) : ''}
            min={field.minimum ?? field.exclusiveMinimum}
            max={field.maximum ?? field.exclusiveMaximum}
            disabled={disabled}
            onChange={(event) => {
              markTouched(field.name);
              const raw = event.target.value;
              if (raw === '') {
                setField(field.name, undefined);
                return;
              }
              const parsed = Number(raw);
              setField(field.name, Number.isFinite(parsed) ? parsed : raw);
            }}
          />
        );
        break;
      case 'json':
        control = (
          <JsonField
            name={field.name}
            value={value[field.name]}
            emptyValue={field.jsonEmpty}
            disabled={disabled}
            onChange={(next) => setField(field.name, next)}
            onTouched={() => markTouched(field.name)}
            onParseError={(message) => setJsonError(field.name, message)}
          />
        );
        break;
      default:
        control = (
          <Input
            id={field.name}
            value={String(value[field.name] ?? '')}
            disabled={disabled}
            onChange={(event) => {
              markTouched(field.name);
              setField(field.name, event.target.value === '' ? undefined : event.target.value);
            }}
          />
        );
    }

    return (
      <div key={field.name} className="space-y-2">
        {field.control !== 'boolean' && (
          <Label htmlFor={field.name}>
            {field.title}
            {field.required && <span className="text-destructive"> *</span>}
          </Label>
        )}
        {control}
        {error || referenceMessage ? (
          <p className="text-xs text-destructive">{error ?? referenceMessage}</p>
        ) : field.description ? (
          <p className="text-xs text-muted-foreground">{field.description}</p>
        ) : null}
      </div>
    );
  };

  return (
    <div className="space-y-4">
      {primary.map(renderField)}
      {advanced.length > 0 && (
        <div className="rounded-md border border-border">
          <button
            type="button"
            className="flex w-full items-center justify-between px-3 py-2 text-sm font-medium"
            onClick={() => setShowAdvanced((prev) => !prev)}
          >
            <span>Advanced options ({advanced.length})</span>
            <span className="text-muted-foreground">{showAdvanced ? '▲' : '▼'}</span>
          </button>
          {showAdvanced && (
            <div className="space-y-4 border-t border-border px-3 py-4">
              {advanced.map(renderField)}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

interface JsonFieldProps {
  name: string;
  value: unknown;
  /** What to show for an unset value: `null` for a nullable field, else `[]` or `{}`. */
  emptyValue: unknown;
  disabled?: boolean;
  onChange: (next: unknown) => void;
  onTouched: () => void;
  onParseError: (message: string | null) => void;
}

/** Per-field JSON editor for object/array config values (advanced escape hatch). */
function JsonField({
  name,
  value,
  emptyValue,
  disabled,
  onChange,
  onTouched,
  onParseError,
}: JsonFieldProps) {
  // An unset field showed `{}` whatever its schema said, which reads as "an empty
  // object is the value" -- wrong for a list, and actively misleading for a nullable
  // one, where null and [] mean opposite things.
  const serializedValue = useMemo(
    () => JSON.stringify(value ?? emptyValue, null, 2),
    [emptyValue, value],
  );
  const lastSyncedValue = useRef(serializedValue);
  const [text, setText] = useState(serializedValue);
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    if (serializedValue === lastSyncedValue.current) return;
    lastSyncedValue.current = serializedValue;
    setText(serializedValue);
    setLocalError(null);
    onParseError(null);
  }, [onParseError, serializedValue]);

  return (
    <>
      <Textarea
        id={name}
        rows={4}
        className="font-mono text-xs"
        value={text}
        disabled={disabled}
        onChange={(event) => {
          onTouched();
          const next = event.target.value;
          setText(next);
          try {
            const parsed = JSON.parse(next || 'null');
            // Emptying the box means "no value", which for a non-nullable field is its
            // empty shape, not null. Storing the raw parse would submit null against a
            // schema that forbids it, while the box went on showing {} -- the display
            // and the value would disagree about what was cleared.
            const normalized = parsed ?? emptyValue;
            lastSyncedValue.current = JSON.stringify(normalized, null, 2);
            setLocalError(null);
            onParseError(null);
            onChange(normalized);
          } catch {
            const message = 'Invalid JSON.';
            setLocalError(message);
            onParseError(message);
          }
        }}
      />
      {localError && <p className="text-xs text-destructive">{localError}</p>}
    </>
  );
}
