// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ValidationEditor — per-field validation rule editor shown in the inspector.
 *
 * Rules are organised into an AND/OR/NOT group tree (stored verbatim in
 * `config.validations`). Operators are driven by the field type's manifest
 * (`capabilities.validation_ops`). Each rule compares the field value against a
 * literal, another field, or a global variable (`vars.*`). The backend resolver
 * is authoritative; this only authors the tree.
 *
 * Groups and conditions can be reordered (and moved between groups) by drag and
 * drop; the root group is fixed. Nesting is capped at {@link MAX_GROUP_DEPTH}.
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import {
  DndContext,
  KeyboardSensor,
  MeasuringStrategy,
  PointerSensor,
  closestCenter,
  pointerWithin,
  useDroppable,
  useSensor,
  useSensors,
  type CollisionDetection,
  type DragEndEvent,
} from '@dnd-kit/core';
import {
  SortableContext,
  arrayMove,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { Copy, GripVertical, Plus, Trash2 } from 'lucide-react';

import type { ValidationOpSpec } from '../../api/contract';
import { Input } from '../../components/ui/input';
import { StringInputWithPicker } from '../../components/flow/StringInputWithPicker';
import {
  MAX_GROUP_DEPTH,
  isGroup,
  type ValidationCombinator,
  type ValidationGroup,
  type ValidationOperand,
  type ValidationOperandKind,
  type ValidationRule,
} from './validation';
import {
  canAddGroup,
  canMoveInto,
  duplicateNode,
  emptyGroup,
  findParentId,
  getNode,
  insertChild,
  isDescendant,
  newRule,
  removeNode,
  updateNode,
} from './validationTree';

const COMBINATORS: ValidationCombinator[] = ['AND', 'OR', 'NOT'];
const CONTAINER_PREFIX = 'container:';

interface ValidationEditorProps {
  ops: ValidationOpSpec[];
  root: ValidationGroup;
  /** Sibling fields available for cross-field comparison. */
  availableFields: { field_id: string; label: string }[];
  flowId?: string;
  onChange: (root: ValidationGroup) => void;
}

/** Shared editor context so deeply nested rows avoid prop drilling. */
interface EditorContextValue {
  ops: ValidationOpSpec[];
  opByName: Map<string, ValidationOpSpec>;
  availableFields: { field_id: string; label: string }[];
  flowId?: string;
  root: ValidationGroup;
  setCombinator: (id: string, combinator: ValidationCombinator) => void;
  updateRule: (id: string, patch: Partial<ValidationRule>) => void;
  remove: (id: string) => void;
  duplicate: (id: string) => void;
  addRule: (parentId: string) => void;
  addGroup: (parentId: string) => void;
}

const EditorContext = createContext<EditorContextValue | null>(null);

function useEditor(): EditorContextValue {
  const ctx = useContext(EditorContext);
  if (!ctx) throw new Error('ValidationEditor context missing');
  return ctx;
}

export function ValidationEditor({
  ops,
  root,
  availableFields,
  flowId,
  onChange,
}: ValidationEditorProps) {
  const opByName = useMemo(() => new Map(ops.map((o) => [o.op, o])), [ops]);

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );

  // Nested groups are both sortable rows and droppable containers, so naive
  // collision detection is ambiguous. Drop the dragged node's own subtree from
  // the candidate set (you can't drop a group into itself) and prefer the
  // pointer-precise hit, falling back to closest-center for keyboard drags.
  const collisionDetection = useCallback<CollisionDetection>(
    (args) => {
      const activeId = String(args.active.id);
      const containers = args.droppableContainers.filter((c) => {
        const raw = String(c.id);
        const nodeId = raw.startsWith(CONTAINER_PREFIX) ? raw.slice(CONTAINER_PREFIX.length) : raw;
        return nodeId !== activeId && !isDescendant(root, activeId, nodeId);
      });
      const pointer = pointerWithin({ ...args, droppableContainers: containers });
      if (pointer.length > 0) return pointer;
      return closestCenter({ ...args, droppableContainers: containers });
    },
    [root],
  );

  const ctx: EditorContextValue = useMemo(
    () => ({
      ops,
      opByName,
      availableFields,
      flowId,
      root,
      setCombinator: (id, combinator) =>
        onChange(updateNode(root, id, (n) => ({ ...(n as ValidationGroup), combinator }))),
      updateRule: (id, patch) => onChange(updateNode(root, id, (n) => ({ ...n, ...patch }))),
      remove: (id) => onChange(removeNode(root, id).root),
      duplicate: (id) => onChange(duplicateNode(root, id)),
      addRule: (parentId) => {
        const first = ops[0];
        if (!first) return;
        onChange(insertChild(root, parentId, newRule(first.op)));
      },
      addGroup: (parentId) => onChange(insertChild(root, parentId, emptyGroup('AND'))),
    }),
    [ops, opByName, availableFields, flowId, root, onChange],
  );

  const handleDragEnd = (event: DragEndEvent) => {
    const { active, over } = event;
    if (!over) return;
    const activeId = String(active.id);
    const overId = String(over.id);
    if (activeId === overId) return;

    const sourceParentId = findParentId(root, activeId);

    // Dropped onto a group's container drop zone → append into that group.
    if (overId.startsWith(CONTAINER_PREFIX)) {
      const targetParentId = overId.slice(CONTAINER_PREFIX.length);
      if (targetParentId === sourceParentId) return;
      if (!canMoveInto(root, activeId, targetParentId)) return;
      const { root: stripped, removed } = removeNode(root, activeId);
      if (removed) onChange(insertChild(stripped, targetParentId, removed));
      return;
    }

    // Dropped onto another row.
    const targetParentId = findParentId(root, overId);
    if (!targetParentId) return;

    if (targetParentId === sourceParentId) {
      // Reorder within the same group.
      onChange(
        updateNode(root, targetParentId, (group) => {
          if (!isGroup(group)) return group;
          const from = group.children.findIndex((c) => c.id === activeId);
          const to = group.children.findIndex((c) => c.id === overId);
          if (from < 0 || to < 0) return group;
          return { ...group, children: arrayMove(group.children, from, to) };
        }),
      );
      return;
    }

    // Move into the target row's group, before that row.
    if (!canMoveInto(root, activeId, targetParentId)) return;
    const { root: stripped, removed } = removeNode(root, activeId);
    if (!removed) return;
    const parent = getNode(stripped, targetParentId);
    const pos = isGroup(parent) ? parent.children.findIndex((c) => c.id === overId) : -1;
    onChange(insertChild(stripped, targetParentId, removed, pos < 0 ? undefined : pos));
  };

  return (
    <div className="space-y-3 pt-1">
      <p className="text-sm font-semibold text-foreground">Validation</p>
      <EditorContext.Provider value={ctx}>
        <DndContext
          sensors={sensors}
          collisionDetection={collisionDetection}
          measuring={{ droppable: { strategy: MeasuringStrategy.Always } }}
          onDragEnd={handleDragEnd}
        >
          <GroupEditor group={root} isRoot />
        </DndContext>
      </EditorContext.Provider>
    </div>
  );
}

function GroupEditor({ group, isRoot }: { group: ValidationGroup; isRoot: boolean }) {
  const { root, setCombinator, addRule, addGroup } = useEditor();
  const childIds = group.children.map((c) => c.id);
  const allowGroup = canAddGroup(root, group.id);
  const { setNodeRef: setDropRef, isOver } = useDroppable({ id: `${CONTAINER_PREFIX}${group.id}` });

  return (
    <div
      className={isRoot ? 'space-y-2' : 'space-y-2 rounded-md border border-border bg-muted/20 p-2'}
    >
      <div className="flex items-center gap-1.5">
        {!isRoot && <DragHandle id={group.id} label="Reorder group" />}
        <CombinatorSwitch value={group.combinator} onChange={(c) => setCombinator(group.id, c)} />
        {!isRoot && (
          <div className="ml-auto flex items-center gap-0.5">
            <RowActions id={group.id} />
          </div>
        )}
      </div>

      <div
        ref={setDropRef}
        className={`space-y-2 rounded ${isOver ? 'ring-1 ring-primary/50' : ''}`}
      >
        <SortableContext items={childIds} strategy={verticalListSortingStrategy}>
          {group.children.map((child) => (
            <SortableRow key={child.id} id={child.id}>
              {isGroup(child) ? (
                <GroupEditor group={child} isRoot={false} />
              ) : (
                <RuleEditor rule={child} />
              )}
            </SortableRow>
          ))}
        </SortableContext>

        {group.children.length === 0 && (
          <p className="rounded border border-dashed border-border px-2 py-1.5 text-[11px] text-muted-foreground">
            Empty group — add a condition or drag one here.
          </p>
        )}
      </div>

      <div className="flex items-center gap-2 pt-0.5">
        <button
          type="button"
          onClick={() => addRule(group.id)}
          className="flex items-center gap-1 rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground"
        >
          <Plus className="h-3 w-3" />
          Add condition
        </button>
        <button
          type="button"
          onClick={() => allowGroup && addGroup(group.id)}
          disabled={!allowGroup}
          title={allowGroup ? undefined : `Max nesting depth is ${MAX_GROUP_DEPTH}`}
          className="flex items-center gap-1 rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent"
        >
          <Plus className="h-3 w-3" />
          Add group
        </button>
      </div>
    </div>
  );
}

function CombinatorSwitch({
  value,
  onChange,
}: {
  value: ValidationCombinator;
  onChange: (combinator: ValidationCombinator) => void;
}) {
  return (
    <div className="flex overflow-hidden rounded border border-border">
      {COMBINATORS.map((c) => (
        <button
          key={c}
          type="button"
          onClick={() => onChange(c)}
          aria-pressed={value === c}
          className={`px-1.5 py-0.5 text-[11px] font-medium transition-colors ${
            value === c
              ? 'bg-primary text-primary-foreground'
              : 'text-muted-foreground hover:bg-accent hover:text-foreground'
          }`}
        >
          {c}
        </button>
      ))}
    </div>
  );
}

function RowActions({ id }: { id: string }) {
  const { duplicate, remove } = useEditor();
  return (
    <>
      <button
        type="button"
        onClick={() => duplicate(id)}
        className="rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground"
        aria-label="Duplicate"
      >
        <Copy className="h-3.5 w-3.5" />
      </button>
      <button
        type="button"
        onClick={() => remove(id)}
        className="rounded p-1 text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
        aria-label="Remove"
      >
        <Trash2 className="h-3.5 w-3.5" />
      </button>
    </>
  );
}

interface DragHandleContextValue {
  id: string;
  attributes: React.HTMLAttributes<HTMLElement>;
  listeners: Record<string, unknown> | undefined;
  setActivatorNodeRef: (el: HTMLElement | null) => void;
}
const DragHandleContext = createContext<DragHandleContextValue | null>(null);

/** Drag handle wired to the enclosing row's sortable listeners. */
function DragHandle({ id, label }: { id: string; label: string }) {
  const handle = useContext(DragHandleContext);
  const active = handle?.id === id ? handle : null;
  return (
    <button
      type="button"
      ref={active?.setActivatorNodeRef}
      {...(active?.attributes ?? {})}
      {...(active?.listeners ?? {})}
      aria-label={label}
      className="cursor-grab rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground active:cursor-grabbing"
    >
      <GripVertical className="h-3.5 w-3.5" />
    </button>
  );
}

function SortableRow({ id, children }: { id: string; children: React.ReactNode }) {
  const {
    attributes,
    listeners,
    setNodeRef,
    setActivatorNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id });
  const style: React.CSSProperties = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : undefined,
  };
  const handleValue: DragHandleContextValue = {
    id,
    attributes: attributes as React.HTMLAttributes<HTMLElement>,
    listeners: listeners as Record<string, unknown> | undefined,
    setActivatorNodeRef,
  };
  return (
    <div ref={setNodeRef} style={style}>
      <DragHandleContext.Provider value={handleValue}>{children}</DragHandleContext.Provider>
    </div>
  );
}

function RuleEditor({ rule }: { rule: ValidationRule }) {
  const { ops, opByName, availableFields, flowId, updateRule } = useEditor();
  const spec = opByName.get(rule.op);
  const arity = spec?.arity ?? 'binary';

  return (
    <div className="space-y-2 rounded-md border border-border bg-background p-2">
      <div className="flex items-center gap-1.5">
        <DragHandle id={rule.id} label="Reorder condition" />
        <select
          className="h-7 flex-1 rounded border border-border bg-background px-1.5 text-xs focus:outline-none focus:ring-1 focus:ring-ring"
          value={rule.op}
          onChange={(e) => {
            const nextOp = e.target.value;
            const nextSpec = opByName.get(nextOp);
            const nextArity = nextSpec?.arity ?? 'binary';
            const patch: Partial<ValidationRule> = { op: nextOp };
            if (nextArity === 'unary') {
              patch.operand = undefined;
              patch.operand2 = undefined;
            } else if (nextArity === 'binary') {
              patch.operand2 = undefined;
            }
            updateRule(rule.id, patch);
          }}
        >
          {ops.map((o) => (
            <option key={o.op} value={o.op}>
              {o.label}
            </option>
          ))}
        </select>
        <RowActions id={rule.id} />
      </div>

      {arity !== 'unary' && (
        <OperandEditor
          label={spec?.operand_label ?? (arity === 'ternary' ? 'Divisor' : 'Compare to')}
          operand={rule.operand}
          operandKind={spec?.operand_kind ?? 'text'}
          availableFields={availableFields}
          flowId={flowId}
          onChange={(operand) => updateRule(rule.id, { operand })}
        />
      )}

      {arity === 'ternary' && (
        <OperandEditor
          label={spec?.operand2_label ?? 'Remainder'}
          operand={rule.operand2}
          operandKind={spec?.operand2_kind ?? 'number'}
          availableFields={availableFields}
          flowId={flowId}
          onChange={(operand2) => updateRule(rule.id, { operand2 })}
        />
      )}

      <Input
        className="h-7 text-xs"
        value={rule.message ?? ''}
        onChange={(e) => updateRule(rule.id, { message: e.target.value || undefined })}
        placeholder="Custom error message (optional)"
      />
    </div>
  );
}

function OperandEditor({
  label,
  operand,
  operandKind,
  availableFields,
  flowId,
  onChange,
}: {
  label: string;
  operand: ValidationOperand | undefined;
  operandKind: ValidationOpSpec['operand_kind'];
  availableFields: { field_id: string; label: string }[];
  flowId?: string;
  onChange: (operand: ValidationOperand) => void;
}) {
  const kind: ValidationOperandKind = operand?.kind ?? 'value';
  const isNumericValueOperand = kind === 'value' && operandKind === 'number';
  const [valueDraft, setValueDraft] = useState(() =>
    operand?.value != null ? String(operand.value) : '',
  );

  useEffect(() => {
    setValueDraft(operand?.value != null ? String(operand.value) : '');
  }, [operand?.value, isNumericValueOperand]);

  const setKind = (next: ValidationOperandKind) => {
    if (next === 'value') {
      onChange({ kind: 'value', value: '' });
    } else if (next === 'field') {
      onChange({ kind: 'field', field_id: availableFields[0]?.field_id });
    } else {
      onChange({ kind: 'variable', ref: '' });
    }
  };

  const commitNumberDraft = () => {
    const trimmed = valueDraft.trim();
    if (trimmed === '') {
      onChange({ kind: 'value', value: '' });
      return;
    }

    const parsed = Number(trimmed);
    onChange({
      kind: 'value',
      value: Number.isFinite(parsed) ? parsed : '',
    });
  };

  return (
    <div className="space-y-1">
      <div className="flex items-center gap-1.5">
        <span className="w-16 shrink-0 text-[11px] text-muted-foreground">{label}</span>
        <select
          className="h-7 w-24 shrink-0 rounded border border-border bg-background px-1 text-xs focus:outline-none focus:ring-1 focus:ring-ring"
          value={kind}
          onChange={(e) => setKind(e.target.value as ValidationOperandKind)}
        >
          <option value="value">Value</option>
          <option value="field">Field</option>
          <option value="variable">Variable</option>
        </select>

        {kind === 'value' && (
          <Input
            className="h-7 flex-1 text-xs"
            type={operandKind === 'number' ? 'number' : 'text'}
            value={
              isNumericValueOperand
                ? valueDraft
                : operand?.value != null
                  ? String(operand.value)
                  : ''
            }
            onChange={(e) => {
              if (operandKind === 'number') {
                setValueDraft(e.target.value);
                return;
              }

              onChange({
                kind: 'value',
                value: e.target.value,
              });
            }}
            onBlur={() => {
              if (isNumericValueOperand) {
                commitNumberDraft();
              }
            }}
            onKeyDown={(e) => {
              if (isNumericValueOperand && e.key === 'Enter') {
                commitNumberDraft();
              }
            }}
            placeholder={
              operandKind === 'charset'
                ? 'e.g. abc-0123'
                : operandKind === 'regex'
                  ? 'e.g. ^cat9k_'
                  : 'value'
            }
          />
        )}

        {kind === 'field' && (
          <select
            className="h-7 flex-1 rounded border border-border bg-background px-1 text-xs focus:outline-none focus:ring-1 focus:ring-ring"
            value={operand?.field_id ?? ''}
            onChange={(e) => onChange({ kind: 'field', field_id: e.target.value })}
          >
            {availableFields.length === 0 && <option value="">No other fields</option>}
            {availableFields.map((f) => (
              <option key={f.field_id} value={f.field_id}>
                {f.label || f.field_id}
              </option>
            ))}
          </select>
        )}
      </div>

      {kind === 'variable' && (
        <StringInputWithPicker
          flowId={flowId}
          context="flow"
          value={operand?.ref ?? ''}
          onChange={(val) => onChange({ kind: 'variable', ref: val })}
          placeholder="{{ vars.NAME }}"
        />
      )}
    </div>
  );
}
