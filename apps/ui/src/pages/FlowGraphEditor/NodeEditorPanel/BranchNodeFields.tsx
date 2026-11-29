// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Branch node editor fields.
 *
 * An ordered, drag-sortable case list (if/elif chain — order is semantic:
 * first matching case wins) with per-case condition expressions, plus a
 * rules/value mode toggle. Case IDs are stable (edges reference
 * `case:<id>`), so reordering or relabeling never breaks wiring.
 */
import { useCallback, useMemo } from 'react';
import {
  DndContext,
  KeyboardSensor,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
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
import { GripVertical, Plus, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { ExpressionInput } from '@/components/flow/ExpressionInput';
import type { BranchCase, BranchMode, BranchNodeData, FlowGraphNodeData } from '../types';
import {
  AdvancedOptionsSection,
  NodeIdOverrideField,
  NodeNameField,
  useAutoNodeIdState,
} from './shared';
import {
  EmptyValue,
  FieldLabel,
  ReadOnlyMono,
  ReadOnlySelectValue,
  useReadOnlyMode,
} from './readOnly';

// Labelled once so the editor's dropdown and the read-only badge agree.
const BRANCH_MODE_LABELS = [
  { value: 'rules', label: 'Rules (if / elif / else)' },
  { value: 'value', label: 'Value match (switch)' },
] as const;

function nextCaseId(cases: BranchCase[]): string {
  const taken = new Set(cases.map((c) => c.id));
  let index = cases.length + 1;
  while (taken.has(`c${index}`)) {
    index += 1;
  }
  return `c${index}`;
}

/** A branch case as it reads on a view-only panel: label, then what it tests. */
function ReadOnlyCaseRow({
  branchCase,
  isValueMode,
}: {
  branchCase: BranchCase;
  isValueMode: boolean;
}) {
  return (
    <div className="rounded-md border border-border bg-muted/20 p-2 space-y-1.5">
      <p className="text-xs font-medium">{branchCase.label || <EmptyValue />}</p>
      <ReadOnlyMono>{(isValueMode ? branchCase.equals : branchCase.when) || '\u2014'}</ReadOnlyMono>
    </div>
  );
}

function SortableCaseRow({
  branchCase,
  isValueMode,
  flowId,
  nodeId,
  definitionOverride,
  onChangeCase,
  onDeleteCase,
  canDelete,
}: {
  branchCase: BranchCase;
  isValueMode: boolean;
  flowId?: string;
  nodeId: string;
  definitionOverride?: Record<string, unknown>;
  onChangeCase: (caseId: string, updates: Partial<BranchCase>) => void;
  onDeleteCase: (caseId: string) => void;
  canDelete: boolean;
}) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id: branchCase.id,
  });

  return (
    <div
      ref={setNodeRef}
      style={{ transform: CSS.Transform.toString(transform), transition }}
      className={`rounded-md border border-border bg-muted/20 p-2 space-y-1.5 ${isDragging ? 'opacity-60' : ''}`}
    >
      <div className="flex items-center gap-1.5">
        <button
          type="button"
          className="cursor-grab text-muted-foreground hover:text-foreground"
          aria-label="Reorder case"
          {...attributes}
          {...listeners}
        >
          <GripVertical className="w-3.5 h-3.5" />
        </button>
        <Input
          value={branchCase.label}
          onChange={(e) => onChangeCase(branchCase.id, { label: e.target.value })}
          placeholder="Case label"
          className="h-7 text-xs"
          aria-label="Case label"
        />
        <Button
          variant="ghost"
          size="icon"
          className="h-7 w-7 shrink-0 text-muted-foreground hover:text-destructive"
          onClick={() => onDeleteCase(branchCase.id)}
          disabled={!canDelete}
          aria-label="Delete case"
          title={canDelete ? 'Delete case' : 'A branch needs at least one case'}
        >
          <Trash2 className="w-3.5 h-3.5" />
        </Button>
      </div>
      {isValueMode ? (
        <Input
          value={branchCase.equals ?? ''}
          onChange={(e) => onChangeCase(branchCase.id, { equals: e.target.value })}
          placeholder="Value to match, e.g. iosxe"
          className="h-7 font-mono text-xs"
          aria-label="Case match value"
        />
      ) : (
        <ExpressionInput
          flowId={flowId}
          nodeId={nodeId}
          definitionOverride={definitionOverride}
          value={branchCase.when ?? ''}
          onChange={(val) => onChangeCase(branchCase.id, { when: val })}
          placeholder="steps.check.output.free_gb | int < 10"
          ariaLabel="Case condition"
        />
      )}
    </div>
  );
}

export function BranchNodeFields({
  nodeId,
  data,
  allNodeIds,
  flowId,
  definitionOverride,
  onUpdate,
  onRenameNode,
}: {
  nodeId: string;
  data: BranchNodeData;
  allNodeIds: string[];
  flowId?: string;
  /** In-memory flow definition for picker overrides (unsaved graph). Caller must memoize. */
  definitionOverride?: Record<string, unknown>;
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  onRenameNode: (nodeId: string, newNodeId: string, updates?: Partial<FlowGraphNodeData>) => void;
}) {
  const readOnly = useReadOnlyMode();
  const {
    autoNodeIdPreview,
    nodeIdOverrideDraft,
    setNodeIdOverrideDraft,
    commitNodeIdOverride,
    resetNodeIdOverrideDraft,
    autoRenameForName,
  } = useAutoNodeIdState({
    nodeId,
    nodeType: 'branch',
    name: data.name,
    allNodeIds,
    onRenameNode,
  });

  // Keyboard sensor makes case reordering accessible: focus the grip, press
  // Space/Enter to lift, arrows to move, Space/Enter to drop.
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 4 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const cases = data.cases ?? [];
  const isValueMode = data.branch_mode === 'value';

  // Soft inline warnings for authoring mistakes commit validation would later
  // reject (empty conditions/values) or that make cases unreachable
  // (duplicate match values — only the first can ever win).
  const caseWarnings = useMemo(() => {
    const warnings: string[] = [];
    const labelCounts = new Map<string, number>();
    const equalsCounts = new Map<string, number>();
    for (const c of cases) {
      const label = c.label.trim().toLowerCase();
      if (label) labelCounts.set(label, (labelCounts.get(label) ?? 0) + 1);
      if (isValueMode) {
        const eq = (c.equals ?? '').trim();
        if (!eq) warnings.push(`Case "${c.label}" has no match value`);
        else equalsCounts.set(eq, (equalsCounts.get(eq) ?? 0) + 1);
      } else if (!(c.when ?? '').trim()) {
        warnings.push(`Case "${c.label}" has no condition`);
      }
    }
    for (const [label, n] of labelCounts) {
      if (n > 1) warnings.push(`Duplicate case label "${label}"`);
    }
    for (const [eq, n] of equalsCounts) {
      if (n > 1) warnings.push(`Duplicate match value "${eq}" — only the first case can win`);
    }
    return warnings;
  }, [cases, isValueMode]);

  const handleNameChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const nextName = e.target.value;
    onUpdate(nodeId, { name: nextName });
    autoRenameForName(nextName);
  };

  const handleChangeCase = useCallback(
    (caseId: string, updates: Partial<BranchCase>) => {
      onUpdate(nodeId, {
        cases: cases.map((c) => (c.id === caseId ? { ...c, ...updates } : c)),
      });
    },
    [cases, nodeId, onUpdate],
  );

  const handleDeleteCase = useCallback(
    (caseId: string) => {
      onUpdate(nodeId, { cases: cases.filter((c) => c.id !== caseId) });
    },
    [cases, nodeId, onUpdate],
  );

  const handleAddCase = useCallback(() => {
    const id = nextCaseId(cases);
    const newCase: BranchCase = isValueMode
      ? { id, label: `Case ${cases.length + 1}`, equals: '' }
      : { id, label: `Case ${cases.length + 1}`, when: '' };
    onUpdate(nodeId, { cases: [...cases, newCase] });
  }, [cases, isValueMode, nodeId, onUpdate]);

  const handleDragEnd = useCallback(
    (event: DragEndEvent) => {
      const { active, over } = event;
      if (!over || active.id === over.id) {
        return;
      }
      const from = cases.findIndex((c) => c.id === active.id);
      const to = cases.findIndex((c) => c.id === over.id);
      if (from < 0 || to < 0) {
        return;
      }
      onUpdate(nodeId, { cases: arrayMove(cases, from, to) });
    },
    [cases, nodeId, onUpdate],
  );

  return (
    <>
      <NodeNameField
        id="branch-name"
        nodeId={nodeId}
        name={data.name}
        onChange={handleNameChange}
      />

      {/* Mode toggle */}
      <div className="space-y-1.5">
        <FieldLabel id="branch-mode-label" htmlFor="branch-mode">
          Mode
        </FieldLabel>
        {readOnly ? (
          <ReadOnlySelectValue value={data.branch_mode || 'rules'} options={BRANCH_MODE_LABELS} />
        ) : (
          <Select
            value={data.branch_mode || 'rules'}
            onValueChange={(value) => onUpdate(nodeId, { branch_mode: value as BranchMode })}
          >
            <SelectTrigger id="branch-mode" aria-labelledby="branch-mode-label">
              <SelectValue placeholder="Select mode" />
            </SelectTrigger>
            <SelectContent>
              {BRANCH_MODE_LABELS.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <p className="text-xs text-muted-foreground">
          {isValueMode
            ? 'One expression is evaluated once; the first case whose value matches wins.'
            : 'Conditions are checked in order; the first true case wins. No match → Else.'}
        </p>
      </div>

      {/* Value expression (value mode only) */}
      {isValueMode && (
        <div className="space-y-1.5">
          <FieldLabel>Switch expression</FieldLabel>
          {readOnly ? (
            <ReadOnlyMono>{data.value_expr || '\u2014'}</ReadOnlyMono>
          ) : (
            <ExpressionInput
              flowId={flowId}
              nodeId={nodeId}
              definitionOverride={definitionOverride}
              value={data.value_expr ?? ''}
              onChange={(val) => onUpdate(nodeId, { value_expr: val })}
              placeholder="steps.detect.output.platform"
              ariaLabel="Switch expression"
            />
          )}
        </div>
      )}

      {/* Ordered case list */}
      <div className="space-y-1.5">
        <div className="flex items-center justify-between">
          <FieldLabel>Cases (in order)</FieldLabel>
          {!readOnly && (
            <Button variant="outline" size="sm" className="h-7 gap-1" onClick={handleAddCase}>
              <Plus className="w-3.5 h-3.5" />
              Add case
            </Button>
          )}
        </div>
        {readOnly ? (
          <div className="space-y-1.5">
            {cases.map((branchCase) => (
              <ReadOnlyCaseRow
                key={branchCase.id}
                branchCase={branchCase}
                isValueMode={isValueMode}
              />
            ))}
            {cases.length === 0 && (
              <p className="text-xs text-muted-foreground italic px-1">No cases.</p>
            )}
          </div>
        ) : (
          <DndContext
            sensors={sensors}
            collisionDetection={closestCenter}
            onDragEnd={handleDragEnd}
          >
            <SortableContext items={cases.map((c) => c.id)} strategy={verticalListSortingStrategy}>
              <div className="space-y-1.5">
                {cases.map((branchCase) => (
                  <SortableCaseRow
                    key={branchCase.id}
                    branchCase={branchCase}
                    isValueMode={isValueMode}
                    flowId={flowId}
                    nodeId={nodeId}
                    definitionOverride={definitionOverride}
                    onChangeCase={handleChangeCase}
                    onDeleteCase={handleDeleteCase}
                    canDelete={cases.length > 1}
                  />
                ))}
              </div>
            </SortableContext>
          </DndContext>
        )}
        {!readOnly && caseWarnings.length > 0 && (
          <div role="status" aria-live="polite" className="space-y-0.5">
            {caseWarnings.map((warning, i) => (
              <p key={`${i}-${warning}`} className="text-xs text-warning">
                {warning}
              </p>
            ))}
          </div>
        )}
        <p className="text-xs text-muted-foreground">
          Every case and the Else outcome must be wired to a next node. Deleting a case also removes
          the edge connected to it.
        </p>
      </div>

      <AdvancedOptionsSection>
        <NodeIdOverrideField
          nodeIdOverrideDraft={nodeIdOverrideDraft}
          setNodeIdOverrideDraft={setNodeIdOverrideDraft}
          autoNodeIdPreview={autoNodeIdPreview}
          commitNodeIdOverride={commitNodeIdOverride}
          resetNodeIdOverrideDraft={resetNodeIdOverrideDraft}
        />

        <div className="space-y-1.5">
          <FieldLabel htmlFor="branch-trigger-limit">Trigger limit</FieldLabel>
          {readOnly ? (
            <p className="text-sm">
              {data.trigger_limit === 0 ? 'Unlimited' : (data.trigger_limit ?? '1 (default)')}
            </p>
          ) : (
            <Input
              id="branch-trigger-limit"
              type="number"
              min={0}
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
              placeholder="1 (default)"
            />
          )}
          <p className="text-xs text-muted-foreground">
            Max times this branch may fire. Default 1 = first-arrival-wins. Set 0 (unlimited) for
            loop patterns with a back-edge.
          </p>
        </div>
      </AdvancedOptionsSection>

      <div className="text-sm text-muted-foreground space-y-1.5">
        <p>
          A <strong>Branch</strong> node routes execution based on Jinja expressions over step
          outputs, inputs, and variables.
        </p>
        <p className="text-xs">
          Conditions are bare expressions (no {'{{ }}'}), e.g.{' '}
          <code className="font-mono">steps.check.output.ok</code>. The evaluated values are
          recorded in the run history as evidence.
        </p>
      </div>
    </>
  );
}
