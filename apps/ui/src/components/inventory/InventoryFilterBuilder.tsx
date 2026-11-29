// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useEffect, useMemo, useRef } from 'react';
import { Plus, Trash2 } from 'lucide-react';

import type { InventoryObjectTypeManifest } from '@/api/contract';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

type ScopeLookup =
  | 'exact'
  | 'not'
  | 'contains'
  | 'not_contains'
  | 'starts_with'
  | 'ends_with'
  | 'gt'
  | 'gte'
  | 'lt'
  | 'lte'
  | 'empty';

interface ScopeClause {
  field: string;
  lookup: ScopeLookup;
  value: string | string[];
  schema_validation?: 'required' | 'legacy';
}

interface InventoryFilter {
  tenant_slug?: string | null;
  queries: Record<string, ScopeClause[]>;
  tenant_scope_exemptions: string[];
}

interface QueryField {
  name: string;
  schema: Record<string, unknown>;
}

interface InventoryFilterBuilderProps {
  config: Record<string, unknown>;
  onChange: (next: Record<string, unknown>) => void;
  manifests: InventoryObjectTypeManifest[];
  servedObjectTypes: string[];
  selectedObjectTypes: string[] | null;
  /** Reports the current rule errors, keyed by config path; empty when every rule is sound. */
  onValidityChange?: (errors: Record<string, string>) => void;
}

const LOOKUPS: { value: ScopeLookup; label: string }[] = [
  { value: 'exact', label: 'equals' },
  { value: 'not', label: 'does not equal' },
  { value: 'contains', label: 'contains' },
  { value: 'not_contains', label: 'does not contain' },
  { value: 'starts_with', label: 'starts with' },
  { value: 'ends_with', label: 'ends with' },
  { value: 'gt', label: 'greater than' },
  { value: 'gte', label: 'at least' },
  { value: 'lt', label: 'less than' },
  { value: 'lte', label: 'at most' },
  { value: 'empty', label: 'is empty' },
];

const LOOKUP_SUFFIX: Record<ScopeLookup, string> = {
  exact: '',
  not: '__n',
  contains: '__ic',
  not_contains: '__nic',
  starts_with: '__isw',
  ends_with: '__iew',
  gt: '__gt',
  gte: '__gte',
  lt: '__lt',
  lte: '__lte',
  empty: '__empty',
};

function lookupsFor(field: QueryField | undefined, fields: QueryField[]): typeof LOOKUPS {
  if (!field) return [];
  const advertised = new Set(fields.map((entry) => entry.name));
  return LOOKUPS.filter((lookup) => advertised.has(`${field.name}${LOOKUP_SUFFIX[lookup.value]}`));
}

function enumValuesFor(schema: Record<string, unknown>): (string | number)[] {
  const nestedItems = isRecord(schema.items) ? schema.items : {};
  const declared = Array.isArray(schema.enum)
    ? schema.enum
    : Array.isArray(nestedItems.enum)
      ? nestedItems.enum
      : [];
  return declared.filter(
    (value): value is string | number => typeof value === 'string' || typeof value === 'number',
  );
}

function defaultValueFor(field: QueryField | undefined): string {
  if (!field) return '';
  const enumValues = enumValuesFor(field.schema);
  if (enumValues.length > 0) return String(enumValues[0]);
  if (field.schema.type === 'boolean') return 'true';
  return '';
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

// The plugin's own limits, mirrored so a rule it would reject never reaches it.
const TENANT_SLUG_PATTERN = /^[a-z0-9][a-z0-9_-]*$/;
const TENANT_SLUG_MAX_LENGTH = 100;
const CLAUSE_VALUE_MAX_LENGTH = 2048;
const TENANT_SLUG_SHAPE =
  'Use lowercase letters and digits, with - or _ after the first character.';

/** The scalar JSON type a query-schema property declares, looking inside arrays. */
function scalarTypeOf(schema: Record<string, unknown>): string | undefined {
  const declared = Array.isArray(schema.type)
    ? schema.type.find((type) => type !== 'null')
    : schema.type;
  if (declared === 'array') {
    return isRecord(schema.items) ? scalarTypeOf(schema.items) : undefined;
  }
  return typeof declared === 'string' ? declared : undefined;
}

/** Why the plugin would reject this tenant slug, or null when it would not. */
function tenantSlugError(slug: string | null | undefined): string | null {
  if (!slug) return null;
  if (slug.length > TENANT_SLUG_MAX_LENGTH) {
    return `Use at most ${TENANT_SLUG_MAX_LENGTH} characters.`;
  }
  return TENANT_SLUG_PATTERN.test(slug) ? null : TENANT_SLUG_SHAPE;
}

/**
 * Why the plugin would reject this rule, or null when it would not.
 *
 * Mirrors what the NetBox plugin checks on save (a field, no blank value, 2048
 * characters at most) and at sync (the field and lookup must be one the family
 * advertises), plus the type the advertised parameter declares. A rule migrated
 * from a legacy query string is exempt from the schema checks, as it is there.
 * The server stays authoritative; this only keeps a rule it would reject from
 * reaching it, and explains a saved one it already did.
 */
function clauseError(clause: ScopeClause, fields: QueryField[]): string | null {
  const raw = Array.isArray(clause.value) ? clause.value : [clause.value];
  const values = raw.map((value) => (value == null ? '' : String(value)));
  const legacy = clause.schema_validation === 'legacy';
  if (!String(clause.field ?? '').trim()) return 'Choose a field.';
  if (!(clause.lookup in LOOKUP_SUFFIX)) return 'Choose an operator.';
  if (clause.lookup === 'empty') {
    return values.length === 1 && (values[0] === 'true' || values[0] === 'false')
      ? null
      : 'Choose true or false.';
  }
  if (values.length === 0) return 'Enter a value.';
  if (values.some((value) => value.length > CLAUSE_VALUE_MAX_LENGTH)) {
    return `Values are limited to ${CLAUSE_VALUE_MAX_LENGTH} characters.`;
  }
  if (!legacy && values.some((value) => !value.trim())) {
    return Array.isArray(clause.value)
      ? 'Every line needs a value; remove the blank ones.'
      : 'Enter a value.';
  }
  if (legacy || fields.length === 0) return null;
  const parameter = `${clause.field}${LOOKUP_SUFFIX[clause.lookup]}`;
  const advertised = fields.find((field) => field.name === parameter);
  if (!advertised) return `This provider does not advertise the filter ${parameter}.`;
  const trimmed = values.map((value) => value.trim());
  const allowed = enumValuesFor(advertised.schema).map(String);
  if (allowed.length > 0 && trimmed.some((value) => !allowed.includes(value))) {
    return 'Choose one of the listed values.';
  }
  const type = scalarTypeOf(advertised.schema);
  if (type === 'integer' && trimmed.some((value) => !/^-?\d+$/.test(value))) {
    return 'Enter a whole number.';
  }
  if (type === 'number' && trimmed.some((value) => !Number.isFinite(Number(value)))) {
    return 'Enter a number.';
  }
  if (type === 'boolean' && trimmed.some((value) => value !== 'true' && value !== 'false')) {
    return 'Choose true or false.';
  }
  return null;
}

function filterFrom(config: Record<string, unknown>): InventoryFilter {
  const item = isRecord(config.inventory_filter) ? config.inventory_filter : {};
  return {
    tenant_slug: typeof item.tenant_slug === 'string' ? item.tenant_slug : null,
    tenant_scope_exemptions: Array.isArray(item.tenant_scope_exemptions)
      ? item.tenant_scope_exemptions.filter((v): v is string => typeof v === 'string')
      : [],
    queries: isRecord(item.queries) ? (item.queries as InventoryFilter['queries']) : {},
  };
}

function schemaProperties(schema: unknown): Record<string, Record<string, unknown>> {
  if (!isRecord(schema) || !isRecord(schema.properties)) return {};
  return Object.fromEntries(
    Object.entries(schema.properties).filter((entry): entry is [string, Record<string, unknown>] =>
      isRecord(entry[1]),
    ),
  );
}

export function InventoryFilterBuilder({
  config,
  onChange,
  manifests,
  servedObjectTypes,
  selectedObjectTypes,
  onValidityChange,
}: InventoryFilterBuilderProps) {
  const active = filterFrom(config);
  const manifestsById = new Map(manifests.map((manifest) => [manifest.id, manifest]));

  const selected = selectedObjectTypes ?? servedObjectTypes;
  const siteTreeSource = typeof config.site_tree_source === 'string' ? config.site_tree_source : '';
  const activeFamilies = [
    ...new Set([
      'device',
      'site',
      ...selected,
      ...(siteTreeSource === 'region' || siteTreeSource === 'site_group' ? [siteTreeSource] : []),
    ]),
  ];

  const queryFields = (objectType: string): QueryField[] => {
    const manifest = manifestsById.get(objectType);
    const properties = schemaProperties(
      (manifest as (InventoryObjectTypeManifest & { query_schema?: unknown }) | undefined)
        ?.query_schema,
    );
    return Object.entries(properties)
      .map(([name, schema]) => ({ name, schema }))
      .sort((a, b) => a.name.localeCompare(b.name));
  };

  const objectTypeLabel = (objectType: string) => {
    const manifest = manifestsById.get(objectType);
    return manifest?.plural ?? manifest?.display_name ?? objectType;
  };

  const filterableFamilies = activeFamilies
    .filter((objectType) => queryFields(objectType).length > 0)
    .sort((a, b) => objectTypeLabel(a).localeCompare(objectTypeLabel(b)));

  const replaceActive = (next: InventoryFilter) => onChange({ ...config, inventory_filter: next });

  const slugError = tenantSlugError(active.tenant_slug);
  const errors: Record<string, string> = {};
  if (slugError) errors['inventory_filter.tenant_slug'] = slugError;
  for (const [objectType, clauses] of Object.entries(active.queries)) {
    const fields = queryFields(objectType);
    clauses.forEach((clause, index) => {
      const error = clauseError(clause, fields);
      if (error) errors[`inventory_filter.queries.${objectType}.${index}`] = error;
    });
  }
  // Reported only when the verdict changes, so a parent keeping it in state is not
  // re-rendered by every keystroke that leaves it alone.
  const serializedErrors = JSON.stringify(errors);
  const reportedErrors = useMemo(
    () => JSON.parse(serializedErrors) as Record<string, string>,
    [serializedErrors],
  );
  useEffect(() => {
    onValidityChange?.(reportedErrors);
  }, [onValidityChange, reportedErrors]);
  // The rules leave the page with this builder, and so do their errors.
  const latestOnValidityChange = useRef(onValidityChange);
  useEffect(() => {
    latestOnValidityChange.current = onValidityChange;
  }, [onValidityChange]);
  useEffect(() => () => latestOnValidityChange.current?.({}), []);

  const updateClause = (
    objectType: string,
    index: number,
    nextObjectType: string,
    clause: ScopeClause,
  ) => {
    if (!active) return;
    const queries = Object.fromEntries(
      Object.entries(active.queries).map(([family, clauses]) => [family, [...clauses]]),
    );
    const oldClauses = [...(queries[objectType] ?? [])];
    oldClauses.splice(index, 1);
    if (oldClauses.length) queries[objectType] = oldClauses;
    else delete queries[objectType];
    if (nextObjectType === objectType) {
      const sameFamily = queries[objectType] ?? [];
      sameFamily.splice(index, 0, clause);
      queries[objectType] = sameFamily;
    } else {
      queries[nextObjectType] = [...(queries[nextObjectType] ?? []), clause];
    }
    replaceActive({ ...active, queries });
  };

  const removeClause = (objectType: string, index: number) => {
    if (!active) return;
    const queries = Object.fromEntries(
      Object.entries(active.queries).map(([family, clauses]) => [family, [...clauses]]),
    );
    const clauses = [...(queries[objectType] ?? [])];
    clauses.splice(index, 1);
    if (clauses.length) queries[objectType] = clauses;
    else delete queries[objectType];
    replaceActive({ ...active, queries });
  };

  const addClause = () => {
    if (!active || filterableFamilies.length === 0) return;
    const objectType = filterableFamilies[0];
    const field = queryFields(objectType)[0];
    if (!field) return;
    replaceActive({
      ...active,
      queries: {
        ...active.queries,
        [objectType]: [
          ...(active.queries[objectType] ?? []),
          { field: field.name, lookup: 'exact', value: defaultValueFor(field) },
        ],
      },
    });
  };

  const unscopedFamilies = active?.tenant_slug
    ? activeFamilies.filter((objectType) => {
        const fields = queryFields(objectType);
        return !(
          (objectType === 'tenant' && fields.some((field) => field.name === 'slug')) ||
          fields.some((field) => field.name === 'tenant')
        );
      })
    : [];
  const tenantExemptions = new Set(active?.tenant_scope_exemptions ?? []);
  const blockedFamilies = unscopedFamilies.filter((family) => !tenantExemptions.has(family));

  const setTenantExemption = (objectType: string, allowed: boolean) => {
    if (!active) return;
    const next = new Set(active.tenant_scope_exemptions);
    if (allowed) next.add(objectType);
    else next.delete(objectType);
    replaceActive({
      ...active,
      tenant_scope_exemptions: [...next].sort(),
    });
  };

  return (
    <div className="space-y-4 rounded-md border border-border bg-muted/20 p-4">
      <div>
        <p className="text-sm font-medium">Inventory filters</p>
        <p className="text-xs text-muted-foreground">
          These rules define what this provider imports. Saving changes triggers a full sync;
          records outside the new filters become stale. Use separate providers for different
          inventories.
        </p>
      </div>
      <>
        <div className="grid gap-4 md:grid-cols-2">
          <div className="space-y-2">
            <Label htmlFor="inventory-scope-tenant">NetBox tenant slug</Label>
            <Input
              id="inventory-scope-tenant"
              value={active.tenant_slug ?? ''}
              placeholder="tenant-a"
              aria-invalid={slugError ? true : undefined}
              onChange={(event) =>
                replaceActive({
                  ...active,
                  tenant_slug: event.target.value || null,
                })
              }
            />
            {slugError && <p className="text-xs text-destructive">{slugError}</p>}
            <p className="text-xs text-muted-foreground">
              Applies tenant=&lt;slug&gt; to every selected family advertising that filter and
              slug=&lt;slug&gt; to the tenant family.
            </p>
          </div>
        </div>

        {active.tenant_slug && unscopedFamilies.length > 0 && (
          <div
            className={
              blockedFamilies.length
                ? 'rounded-md border border-warning/40 bg-warning/10 p-3 text-xs'
                : 'rounded-md border border-success/40 bg-success/10 p-3 text-xs'
            }
          >
            <p>
              {blockedFamilies.length
                ? 'Unchecked families are suppressed because this NetBox did not advertise a tenant filter for them.'
                : 'Every family without a tenant filter has been explicitly allowed.'}
            </p>
            <div className="mt-2 grid gap-2 md:grid-cols-2">
              {unscopedFamilies.map((family) => (
                <label key={family} className="flex items-start gap-2">
                  <Checkbox
                    checked={tenantExemptions.has(family)}
                    onCheckedChange={(checked) => setTenantExemption(family, checked === true)}
                  />
                  <span>Allow {objectTypeLabel(family)} as shared or source-authorized data</span>
                </label>
              ))}
            </div>
            <p className="mt-2 text-muted-foreground">
              Additional rules narrow data but do not prove tenant ownership. Allow a family only
              when it is intentionally shared or the NetBox token enforces the boundary.
            </p>
          </div>
        )}

        <div className="space-y-3">
          <div className="flex items-center justify-between gap-3">
            <div>
              <p className="text-sm font-medium">Additional family rules</p>
              <p className="text-xs text-muted-foreground">
                Fields come from this provider's discovered query schema.
              </p>
            </div>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={filterableFamilies.length === 0}
              onClick={addClause}
            >
              <Plus className="mr-1 h-4 w-4" />
              Add rule
            </Button>
          </div>

          {Object.entries(active.queries).flatMap(([objectType, clauses]) =>
            clauses.map((clause, index) => {
              const fields = queryFields(objectType);
              const fieldSchema = fields.find((field) => field.name === clause.field)?.schema ?? {};
              const enumValues = enumValuesFor(fieldSchema);
              const error = clauseError(clause, fields);
              return (
                <div
                  key={`${objectType}:${index}`}
                  className="grid gap-2 rounded-md border border-border p-3 md:grid-cols-[1fr_1fr_1fr_1fr_auto]"
                >
                  <Select
                    value={objectType}
                    onValueChange={(nextObjectType) => {
                      const nextField = queryFields(nextObjectType)[0];
                      updateClause(objectType, index, nextObjectType, {
                        ...clause,
                        schema_validation: 'required',
                        field: nextField?.name ?? '',
                        value: defaultValueFor(nextField),
                        lookup: lookupsFor(nextField, queryFields(nextObjectType)).some(
                          (lookup) => lookup.value === clause.lookup,
                        )
                          ? clause.lookup
                          : 'exact',
                      });
                    }}
                  >
                    <SelectTrigger aria-label="Object family">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {[...new Set([objectType, ...filterableFamilies])].map((family) => (
                        <SelectItem key={family} value={family}>
                          {objectTypeLabel(family)}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>

                  <Select
                    value={clause.field}
                    onValueChange={(field) => {
                      const nextField = fields.find((candidate) => candidate.name === field);
                      updateClause(objectType, index, objectType, {
                        ...clause,
                        schema_validation: 'required',
                        field,
                        value: defaultValueFor(nextField),
                        lookup: lookupsFor(nextField, fields).some(
                          (lookup) => lookup.value === clause.lookup,
                        )
                          ? clause.lookup
                          : 'exact',
                      });
                    }}
                  >
                    <SelectTrigger aria-label="Filter field">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {!fields.some((field) => field.name === clause.field) && (
                        <SelectItem value={clause.field}>{clause.field}</SelectItem>
                      )}
                      {fields.map((field) => (
                        <SelectItem key={field.name} value={field.name}>
                          {field.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>

                  <Select
                    value={clause.lookup}
                    onValueChange={(lookup) => {
                      const nextLookup = lookup as ScopeLookup;
                      updateClause(objectType, index, objectType, {
                        ...clause,
                        lookup: nextLookup,
                        value:
                          nextLookup === 'empty' &&
                          !['true', 'false'].includes(String(clause.value))
                            ? 'true'
                            : clause.value,
                      });
                    }}
                  >
                    <SelectTrigger aria-label="Filter operator">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {LOOKUPS.filter(
                        (lookup) =>
                          lookup.value === clause.lookup ||
                          lookupsFor(
                            fields.find((field) => field.name === clause.field),
                            fields,
                          ).some((available) => available.value === lookup.value),
                      ).map((lookup) => (
                        <SelectItem key={lookup.value} value={lookup.value}>
                          {lookup.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>

                  {Array.isArray(clause.value) ? (
                    <Textarea
                      aria-label="Filter values (one per line)"
                      aria-invalid={error ? true : undefined}
                      value={clause.value.join('\n')}
                      onChange={(event) =>
                        updateClause(objectType, index, objectType, {
                          ...clause,
                          value: event.target.value.split('\n'),
                        })
                      }
                    />
                  ) : clause.lookup === 'empty' || fieldSchema.type === 'boolean' ? (
                    <Select
                      value={Array.isArray(clause.value) ? clause.value.join(',') : clause.value}
                      onValueChange={(value) =>
                        updateClause(objectType, index, objectType, { ...clause, value })
                      }
                    >
                      <SelectTrigger aria-label="Filter value">
                        <SelectValue placeholder="true or false" />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="true">true</SelectItem>
                        <SelectItem value="false">false</SelectItem>
                      </SelectContent>
                    </Select>
                  ) : enumValues.length > 0 ? (
                    <Select
                      value={Array.isArray(clause.value) ? clause.value.join(',') : clause.value}
                      onValueChange={(value) =>
                        updateClause(objectType, index, objectType, { ...clause, value })
                      }
                    >
                      <SelectTrigger aria-label="Filter value">
                        <SelectValue placeholder="Value" />
                      </SelectTrigger>
                      <SelectContent>
                        {enumValues.map((value) => (
                          <SelectItem key={String(value)} value={String(value)}>
                            {String(value)}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  ) : (
                    <Input
                      aria-label="Filter value"
                      aria-invalid={error ? true : undefined}
                      type={
                        fieldSchema.type === 'integer' || fieldSchema.type === 'number'
                          ? 'number'
                          : 'text'
                      }
                      value={Array.isArray(clause.value) ? clause.value.join(',') : clause.value}
                      placeholder="Value"
                      onChange={(event) =>
                        updateClause(objectType, index, objectType, {
                          ...clause,
                          value: event.target.value,
                        })
                      }
                    />
                  )}

                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label="Remove filter rule"
                    onClick={() => removeClause(objectType, index)}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                  {error && <p className="text-xs text-destructive md:col-span-5">{error}</p>}
                </div>
              );
            }),
          )}
        </div>
      </>
    </div>
  );
}
