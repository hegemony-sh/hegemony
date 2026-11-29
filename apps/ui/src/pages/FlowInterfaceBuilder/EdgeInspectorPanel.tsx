// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * EdgeInspectorPanel - edits one semantic relation between two form fields.
 *
 * Edges in the interface builder are behaviour, not layout: one field filters
 * another's options, or controls whether it is visible, enabled, or required.
 * This panel is where that relation and its filter keys are configured.
 */

import type { Edge } from '@xyflow/react';
import { ArrowRight, Plus, Trash2, X } from 'lucide-react';
import { Button } from '../../components/ui/button';
import { ChipInput } from '../../components/ui/chip-input';
import { Input } from '../../components/ui/input';
import { Label } from '../../components/ui/label';
import type { EdgeRelationUI } from './mapping';
import { KNOWN_FILTER_KEYS } from './optionSourceAuthoring';

export function edgeLabelFromType(type: string | undefined): string {
  return type?.replace(/_/g, ' ') ?? '';
}

const SEMANTIC_TYPES = [
  {
    value: 'options_filter',
    label: 'Filter options',
    description: "Source field's value filters the target field's options (cascading selects)",
  },
  {
    value: 'visible_when',
    label: 'Visible when',
    description: 'Target is shown only when source condition is met',
  },
  {
    value: 'enabled_when',
    label: 'Enabled when',
    description: 'Target is editable only when source condition is met',
  },
  {
    value: 'required_when',
    label: 'Required when',
    description: 'Target becomes required when source condition is met',
  },
];

const OPERATORS = [
  { value: 'truthy', label: 'is truthy (any value)' },
  { value: 'falsy', label: 'is falsy (empty / false)' },
  { value: 'eq', label: '= equals' },
  { value: 'ne', label: '≠ not equals' },
  { value: 'in', label: 'in list' },
  { value: 'not_in', label: 'not in list' },
  { value: 'gt', label: '> greater than' },
  { value: 'lt', label: '< less than' },
  { value: 'gte', label: '≥ greater or equal' },
  { value: 'lte', label: '≤ less or equal' },
];

const CONDITION_TYPES = new Set(['visible_when', 'enabled_when', 'required_when']);

// Operators for a repository file source: they read the picked files' names.
const FILE_OPERATORS = [
  { value: 'name_matches', label: 'file name matches regex' },
  { value: 'ext_in', label: 'file extension is one of' },
];
const FILE_OPERATOR_VALUES = new Set(FILE_OPERATORS.map((op) => op.value));

const REPOSITORY_FILE = 'files.repository_file';

// Operators whose compare value is a list of values, not a single scalar.
const LIST_OPERATORS = new Set(['in', 'not_in', 'ext_in']);

// The obvious filter key for a source-kind → target-kind pairing, prefilled
// when a relation is switched to options_filter so the common cascades are
// zero-typing. The author can always override it.
const DEFAULT_FILTER_KEY: Record<string, string> = {
  'inventory.sites→inventory.devices': 'site_id',
  'inventory.providers→inventory.devices': 'provider_id',
  'inventory.providers→inventory.sites': 'provider_id',
  'inventory.sites→inventory.sites': 'parent_id',
};

interface EdgeInspectorPanelProps {
  edge: Edge | null;
  onChange: (edgeId: string, data: Record<string, unknown>) => void;
  onClose: () => void;
  /** Option-source kind of the edge's target field (drives filter-key suggestions). */
  targetSourceKind?: string;
  /** For CSV targets: the target file's header columns (any is a valid key). */
  targetCsvColumns?: string[];
  /** Option-source kind of the edge's source field (drives the default key). */
  sourceSourceKind?: string;
  /** Field type of the edge's source field (a file source offers file name operators). */
  sourceFieldType?: string;
  /** Field type of the edge's target field (a file target takes a folder / repository). */
  targetFieldType?: string;
}

export function EdgeInspectorPanel({
  edge,
  onChange,
  onClose,
  targetSourceKind,
  targetCsvColumns = [],
  sourceSourceKind,
  sourceFieldType,
  targetFieldType,
}: EdgeInspectorPanelProps) {
  const sourceIsFile = sourceFieldType === REPOSITORY_FILE;
  const targetIsFile = targetFieldType === REPOSITORY_FILE;
  // File name operators only make sense on a file source, but a stored one is
  // still listed so the select can show it.
  const operatorsFor = (current: string | undefined) =>
    sourceIsFile || (current && FILE_OPERATOR_VALUES.has(current))
      ? [...OPERATORS, ...FILE_OPERATORS]
      : OPERATORS;
  // Filter-key suggestions for options_filter relations: the built-in keys of
  // the target's source, or — for CSV targets — the file's real column names.
  const filterKeySuggestions =
    targetSourceKind === 'attachment.csv'
      ? targetCsvColumns
      : (targetSourceKind && KNOWN_FILTER_KEYS[targetSourceKind]) || [];

  if (!edge) {
    return (
      <div className="flex flex-col h-full items-center justify-center p-6 text-center">
        <ArrowRight className="h-8 w-8 text-muted-foreground mb-2" />
        <p className="text-sm text-muted-foreground">Select a connection to configure it</p>
      </div>
    );
  }

  const data = (edge.data ?? {}) as Record<string, unknown>;
  const relations: EdgeRelationUI[] = (data.relations as EdgeRelationUI[]) ?? [];

  const updateRelation = (idx: number, patch: Partial<EdgeRelationUI>) => {
    const next = relations.map((r, i) => (i === idx ? { ...r, ...patch } : r));
    onChange(edge.id, { ...data, relations: next });
  };

  const addRelation = () => {
    onChange(edge.id, { ...data, relations: [...relations, { semanticType: 'visible_when' }] });
  };

  const removeRelation = (idx: number) => {
    const next = relations.filter((_, i) => i !== idx);
    onChange(edge.id, { ...data, relations: next });
  };

  return (
    <div className="flex flex-col h-full">
      {/* Header */}
      <div className="flex items-center gap-2.5 px-4 py-3 border-b border-border">
        <div className="flex h-8 w-8 items-center justify-center rounded-lg border border-border bg-muted shrink-0">
          <ArrowRight className="h-4 w-4 text-muted-foreground" />
        </div>
        <div className="flex-1 min-w-0">
          <p className="text-sm font-semibold text-foreground">Connection</p>
          <p className="text-xs text-muted-foreground">
            {relations.length} relation{relations.length !== 1 ? 's' : ''}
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

      <div className="flex-1 overflow-y-auto px-4 py-4 space-y-4">
        {relations.length === 0 && (
          <p className="text-xs text-muted-foreground italic">No relations. Add one below.</p>
        )}

        {relations.map((rel, idx) => {
          const isCondition = CONDITION_TYPES.has(rel.semanticType);
          const isOptionsFilter = rel.semanticType === 'options_filter';
          const needsValue = rel.operator && rel.operator !== 'truthy' && rel.operator !== 'falsy';
          const isListOp = rel.operator ? LIST_OPERATORS.has(rel.operator) : false;
          const valueText = Array.isArray(rel.value)
            ? (rel.value as unknown[]).join(', ')
            : rel.value != null
              ? String(rel.value)
              : '';
          return (
            <div key={idx} className="rounded-lg border border-border bg-muted/20 p-3 space-y-3">
              <div className="flex items-center justify-between">
                <p className="text-xs font-semibold text-foreground">Relation {idx + 1}</p>
                {relations.length > 1 && (
                  <button
                    type="button"
                    onClick={() => removeRelation(idx)}
                    className="p-1 text-muted-foreground hover:text-destructive"
                    aria-label="Remove relation"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>

              {/* Type */}
              <div className="space-y-1.5">
                <Label className="text-xs">Type</Label>
                <select
                  className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
                  value={rel.semanticType}
                  onChange={(e) =>
                    updateRelation(idx, {
                      semanticType: e.target.value,
                      operator: undefined,
                      // Options filter: prefill the obvious key for this
                      // source/target source pairing (e.g. sites → devices
                      // cascade via site_id).
                      value:
                        e.target.value === 'options_filter'
                          ? targetIsFile
                            ? 'folder'
                            : DEFAULT_FILTER_KEY[`${sourceSourceKind}→${targetSourceKind}`]
                          : undefined,
                    })
                  }
                >
                  {SEMANTIC_TYPES.map((t) => (
                    <option key={t.value} value={t.value}>
                      {t.label}
                    </option>
                  ))}
                </select>
                <p className="text-[11px] text-muted-foreground">
                  {SEMANTIC_TYPES.find((t) => t.value === rel.semanticType)?.description}
                </p>
              </div>

              {/* Operator + value (condition types only) */}
              {isCondition && (
                <>
                  <div className="space-y-1.5">
                    <Label className="text-xs">Operator</Label>
                    <select
                      className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
                      value={rel.operator ?? 'truthy'}
                      onChange={(e) =>
                        updateRelation(idx, { operator: e.target.value, value: undefined })
                      }
                    >
                      {operatorsFor(rel.operator).map((op) => (
                        <option key={op.value} value={op.value}>
                          {op.label}
                        </option>
                      ))}
                    </select>
                  </div>

                  <p className="text-[11px] text-muted-foreground">
                    A field can have several connections of this type. They all must hold, unless
                    the target field&apos;s Properties say any of them is enough.
                  </p>

                  {needsValue && (
                    <div className="space-y-1.5">
                      <Label className="text-xs">
                        {rel.operator === 'ext_in'
                          ? 'Extensions'
                          : rel.operator === 'name_matches'
                            ? 'Pattern'
                            : isListOp
                              ? 'Compare values'
                              : 'Compare value'}
                      </Label>
                      {isListOp ? (
                        <>
                          <ChipInput
                            aria-label={rel.operator === 'ext_in' ? 'Extensions' : 'Compare values'}
                            values={Array.isArray(rel.value) ? (rel.value as string[]) : []}
                            onChange={(next) =>
                              updateRelation(idx, {
                                value: next.length > 0 ? next : undefined,
                              })
                            }
                            separators={[',']}
                            placeholder={
                              rel.operator === 'ext_in'
                                ? 'e.g. bin, pkg'
                                : 'e.g. prod, staging, dev'
                            }
                          />
                          <p className="text-[11px] text-muted-foreground">
                            {rel.operator === 'ext_in'
                              ? 'Matches when a picked file ends with any of these extensions.'
                              : 'Matches when the field value is any of these.'}
                          </p>
                        </>
                      ) : (
                        <Input
                          className="h-8 text-sm"
                          aria-label={rel.operator === 'name_matches' ? 'Pattern' : undefined}
                          placeholder={
                            rel.operator === 'name_matches' ? 'e.g. ^cat9k_' : 'e.g. true  or  prod'
                          }
                          value={valueText}
                          onChange={(e) =>
                            updateRelation(idx, {
                              value: e.target.value || undefined,
                            })
                          }
                        />
                      )}
                    </div>
                  )}
                </>
              )}

              {/* Options filter (cascading): the filter key the target source
                  receives the source field's value under. */}
              {isOptionsFilter && targetIsFile && (
                <div className="space-y-1.5">
                  <Label className="text-xs" htmlFor={`file-link-${idx}`}>
                    Sets the file field's
                  </Label>
                  <select
                    id={`file-link-${idx}`}
                    className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
                    value={rel.value === 'repository' ? 'repository' : 'folder'}
                    onChange={(e) => updateRelation(idx, { value: e.target.value })}
                  >
                    <option value="folder">Folder (below the field's Folder setting)</option>
                    <option value="repository">Repository</option>
                  </select>
                  <p className="text-[11px] text-muted-foreground">
                    The source field's value limits which files can be picked. For a folder, a value
                    of <code>cat9k</code> with the Folder setting <code>firmware</code> allows{' '}
                    <code>firmware/cat9k</code>. An empty value adds no limit.
                  </p>
                </div>
              )}

              {isOptionsFilter && !targetIsFile && (
                <div className="space-y-1.5">
                  <Label className="text-xs">Filter key</Label>
                  <Input
                    className="h-8 text-sm font-mono"
                    aria-label="Filter key"
                    placeholder="e.g. site_id  or a CSV column name"
                    value={typeof rel.value === 'string' ? rel.value : ''}
                    onChange={(e) => updateRelation(idx, { value: e.target.value || undefined })}
                    list={filterKeySuggestions.length > 0 ? `filter-keys-${idx}` : undefined}
                  />
                  {filterKeySuggestions.length > 0 && (
                    <datalist id={`filter-keys-${idx}`}>
                      {filterKeySuggestions.map((k) => (
                        <option key={k} value={k} />
                      ))}
                    </datalist>
                  )}
                  <p className="text-[11px] text-muted-foreground">
                    The target source's filter key that receives the source field's value. Inventory
                    devices accept <code>site_id</code>, <code>provider_id</code>,{' '}
                    <code>platform</code>, <code>tag.*</code>; a CSV source accepts any column name.
                    Leave blank to use the source field's id.
                  </p>
                </div>
              )}
            </div>
          );
        })}

        <Button
          type="button"
          variant="outline"
          size="sm"
          className="w-full gap-1.5 text-xs"
          onClick={addRelation}
        >
          <Plus className="h-3.5 w-3.5" />
          Add relation
        </Button>

        <div className="rounded-lg bg-muted px-3 py-2 text-[11px] text-muted-foreground space-y-0.5">
          <p className="font-medium">How to use:</p>
          <p>
            Connect any two fields. Each connection can carry multiple semantic relations (e.g.
            filter options AND control visibility).
          </p>
        </div>
      </div>
    </div>
  );
}
