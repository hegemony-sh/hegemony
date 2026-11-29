// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Set-variables editor fields: an ordered list of name = expression rows.
 * Later rows can reference earlier ones. Values are exposed as
 * {{ run.vars.NAME }} for the rest of the run.
 */
import { useCallback, useMemo, useRef } from 'react';
import { Plus, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { ExpressionInput } from '@/components/flow/ExpressionInput';
import type { FlowGraphNodeData, SetVarAssignment, SetVarsNodeData } from '../types';
import {
  AdvancedOptionsSection,
  NodeIdOverrideField,
  NodeNameField,
  useAutoNodeIdState,
} from './shared';
import { EmptyValue, FieldLabel, ReadOnlyMono, useReadOnlyMode } from './readOnly';

export function SetVarsNodeFields({
  nodeId,
  data,
  allNodeIds,
  flowId,
  definitionOverride,
  onUpdate,
  onRenameNode,
}: {
  nodeId: string;
  data: SetVarsNodeData;
  allNodeIds: string[];
  flowId?: string;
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
    nodeType: 'set_vars',
    name: data.name,
    allNodeIds,
    onRenameNode,
  });

  const assignments = data.assignments ?? [];

  // Stable per-row React keys (names may be empty/duplicated while typing, and
  // index keys would re-attach a row's transient lint/cursor state to the
  // wrong row after a middle delete). add/remove keep the array aligned; the
  // resync below covers external changes (initial load, undo).
  const rowKeysRef = useRef<string[]>([]);
  const nextKeyRef = useRef(0);
  if (rowKeysRef.current.length < assignments.length) {
    while (rowKeysRef.current.length < assignments.length) {
      rowKeysRef.current.push(`row-${nextKeyRef.current++}`);
    }
  } else if (rowKeysRef.current.length > assignments.length) {
    rowKeysRef.current.length = assignments.length;
  }

  const handleNameChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const nextName = e.target.value;
    onUpdate(nodeId, { name: nextName });
    autoRenameForName(nextName);
  };

  const updateAssignment = useCallback(
    (index: number, patch: Partial<SetVarAssignment>) => {
      onUpdate(nodeId, {
        assignments: assignments.map((a, i) => (i === index ? { ...a, ...patch } : a)),
      });
    },
    [assignments, nodeId, onUpdate],
  );

  const removeAssignment = useCallback(
    (index: number) => {
      rowKeysRef.current.splice(index, 1);
      onUpdate(nodeId, { assignments: assignments.filter((_, i) => i !== index) });
    },
    [assignments, nodeId, onUpdate],
  );

  const addAssignment = useCallback(() => {
    rowKeysRef.current.push(`row-${nextKeyRef.current++}`);
    onUpdate(nodeId, { assignments: [...assignments, { name: '', expr: '' }] });
  }, [assignments, nodeId, onUpdate]);

  // Soft warnings mirroring BranchNodeFields' caseWarnings: surface name
  // problems while editing without blocking input (commit validation is the
  // hard gate).
  const nameWarnings = useMemo(() => {
    const out: string[] = [];
    const seen = new Map<string, number>();
    assignments.forEach((a, i) => {
      const n = a.name.trim();
      if (!n) out.push(`Row ${i + 1} has no variable name`);
      else if (!/^[A-Za-z][A-Za-z0-9_]{0,99}$/.test(n))
        out.push(`Row ${i + 1}: "${n}" is not a valid variable name`);
      else seen.set(n, (seen.get(n) ?? 0) + 1);
    });
    for (const [n, c] of seen) if (c > 1) out.push(`Duplicate variable "${n}" — the last row wins`);
    return out;
  }, [assignments]);

  return (
    <>
      <NodeNameField
        id="setvars-name"
        nodeId={nodeId}
        name={data.name}
        onChange={handleNameChange}
      />

      <div className="space-y-1.5">
        <div className="flex items-center justify-between">
          <FieldLabel>Assignments (in order)</FieldLabel>
          {!readOnly && (
            <Button variant="outline" size="sm" className="h-7 gap-1" onClick={addAssignment}>
              <Plus className="w-3.5 h-3.5" />
              Add
            </Button>
          )}
        </div>
        <div className="space-y-2">
          {assignments.map((assignment, index) => (
            <div
              key={rowKeysRef.current[index]}
              className="rounded-md border border-border bg-muted/20 p-2 space-y-1.5"
            >
              {readOnly ? (
                <>
                  <p className="text-xs font-mono">{assignment.name || <EmptyValue />}</p>
                  <ReadOnlyMono>{assignment.expr || '—'}</ReadOnlyMono>
                </>
              ) : (
                <>
                  <div className="flex items-center gap-1.5">
                    <Input
                      value={assignment.name}
                      onChange={(e) => updateAssignment(index, { name: e.target.value })}
                      placeholder="variable_name"
                      className="h-7 text-xs font-mono"
                      aria-label="Variable name"
                    />
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-7 w-7 shrink-0 text-muted-foreground hover:text-destructive"
                      onClick={() => removeAssignment(index)}
                      aria-label="Delete assignment"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </Button>
                  </div>
                  <ExpressionInput
                    flowId={flowId}
                    nodeId={nodeId}
                    definitionOverride={definitionOverride}
                    value={assignment.expr}
                    onChange={(val) => updateAssignment(index, { expr: val })}
                    placeholder="(run.vars.counter | default(0) | int) + 1"
                    ariaLabel="Assignment expression"
                  />
                </>
              )}
            </div>
          ))}
          {assignments.length === 0 && (
            <p className="text-xs text-muted-foreground italic px-1">
              {readOnly ? 'No assignments.' : 'No assignments yet — add one above.'}
            </p>
          )}
        </div>{' '}
        {!readOnly && nameWarnings.length > 0 && (
          <div role="status" aria-live="polite" className="space-y-0.5">
            {nameWarnings.map((warning, i) => (
              <p key={`${i}-${warning}`} className="text-xs text-warning">
                {warning}
              </p>
            ))}
          </div>
        )}
        <p className="text-xs text-muted-foreground">
          Assigned in order (later rows see earlier ones). Read anywhere as{' '}
          <code className="font-mono">{'{{ run.vars.NAME }}'}</code>.
        </p>
      </div>

      {!readOnly && (
        <AdvancedOptionsSection>
          <NodeIdOverrideField
            nodeIdOverrideDraft={nodeIdOverrideDraft}
            setNodeIdOverrideDraft={setNodeIdOverrideDraft}
            autoNodeIdPreview={autoNodeIdPreview}
            commitNodeIdOverride={commitNodeIdOverride}
            resetNodeIdOverrideDraft={resetNodeIdOverrideDraft}
          />
        </AdvancedOptionsSection>
      )}
    </>
  );
}
