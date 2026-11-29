// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Loop head editor fields: mode selection (while/until/count/for_each), the
 * mode-relevant expression/count, a max-iterations cap, and an optional
 * collect expression.
 */
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { ExpressionInput } from '@/components/flow/ExpressionInput';
import type {
  FlowGraphNodeData,
  LoopMode,
  LoopNodeData,
  ParallelIterationFailurePolicy,
} from '../types';
import {
  AdvancedOptionsSection,
  NodeIdOverrideField,
  NodeNameField,
  useAutoNodeIdState,
} from './shared';
import {
  FieldLabel,
  ReadOnlyMono,
  ReadOnlySelectValue,
  ReadOnlyText,
  useReadOnlyMode,
} from './readOnly';

/** Clamp a number-input value to a non-negative integer (or undefined). */
function parseIntBounded(raw: string, valueAsNumber: number, min: number): number | undefined {
  if (raw === '' || Number.isNaN(valueAsNumber)) return undefined;
  return Math.max(min, Math.floor(valueAsNumber));
}

// Labelled once so the editor's dropdown and the read-only badge agree.
const LOOP_MODE_LABELS = [
  { value: 'while', label: 'While (check before)' },
  { value: 'until', label: 'Until (do-while, check after)' },
  { value: 'count', label: 'Count (fixed number)' },
  { value: 'for_each', label: 'For each (over a list)' },
] as const;

const PARALLEL_FAILURE_POLICY_LABELS = [
  { value: 'drain', label: 'Finish running iterations, then fail' },
  { value: 'cancel', label: 'Cancel running iterations and fail' },
  { value: 'continue', label: 'Run every iteration, then fail' },
] as const;

export function LoopNodeFields({
  nodeId,
  data,
  allNodeIds,
  flowId,
  definitionOverride,
  onUpdate,
  onRenameNode,
}: {
  nodeId: string;
  data: LoopNodeData;
  allNodeIds: string[];
  flowId?: string;
  definitionOverride?: Record<string, unknown>;
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  onRenameNode: (nodeId: string, newNodeId: string, updates?: Partial<FlowGraphNodeData>) => void;
}) {
  const {
    autoNodeIdPreview,
    nodeIdOverrideDraft,
    setNodeIdOverrideDraft,
    commitNodeIdOverride,
    resetNodeIdOverrideDraft,
    autoRenameForName,
  } = useAutoNodeIdState({ nodeId, nodeType: 'loop', name: data.name, allNodeIds, onRenameNode });

  const readOnly = useReadOnlyMode();
  const mode = data.loop_mode || 'while';
  // Only count/for_each know their iteration set up front, so only they can
  // dispatch iterations ahead of completion.
  const supportsParallel = mode === 'count' || mode === 'for_each';
  const isParallel = supportsParallel && (data.max_parallel_iterations ?? 1) > 1;

  const handleNameChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const nextName = e.target.value;
    onUpdate(nodeId, { name: nextName });
    autoRenameForName(nextName);
  };

  return (
    <>
      <NodeNameField id="loop-name" nodeId={nodeId} name={data.name} onChange={handleNameChange} />

      <div className="space-y-1.5">
        <FieldLabel id="loop-mode-label" htmlFor="loop-mode">
          Mode
        </FieldLabel>
        {readOnly ? (
          <ReadOnlySelectValue value={mode} options={LOOP_MODE_LABELS} />
        ) : (
          <Select
            value={mode}
            onValueChange={(value) => {
              const nextMode = value as LoopMode;
              const nextSupportsParallel = nextMode === 'count' || nextMode === 'for_each';
              // Drop settings the new mode hides: leaving them set would fail
              // commit validation over a field the panel no longer shows.
              onUpdate(nodeId, {
                loop_mode: nextMode,
                ...(!nextSupportsParallel && {
                  max_parallel_iterations: undefined,
                  parallel_failure_policy: undefined,
                }),
              });
            }}
          >
            <SelectTrigger id="loop-mode" aria-labelledby="loop-mode-label">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {LOOP_MODE_LABELS.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
      </div>

      {(mode === 'while' || mode === 'until') && (
        <div className="space-y-1.5">
          <FieldLabel>Condition</FieldLabel>
          {readOnly ? (
            <ReadOnlyMono>{data.condition || '\u2014'}</ReadOnlyMono>
          ) : (
            <ExpressionInput
              flowId={flowId}
              nodeId={nodeId}
              definitionOverride={definitionOverride}
              value={data.condition ?? ''}
              onChange={(val) => onUpdate(nodeId, { condition: val })}
              placeholder="run.vars.attempts | int < 5"
              ariaLabel="Loop condition"
            />
          )}
          <p className="text-xs text-muted-foreground">
            {mode === 'while'
              ? 'Checked before each iteration — the body may run zero times.'
              : 'Checked after each iteration — the body always runs at least once.'}
          </p>
        </div>
      )}

      {mode === 'count' && (
        <div className="space-y-1.5">
          <FieldLabel htmlFor="loop-count">Iterations</FieldLabel>
          {readOnly ? (
            <ReadOnlyText value={data.count} />
          ) : (
            <Input
              id="loop-count"
              type="number"
              min={0}
              step={1}
              value={data.count ?? ''}
              onChange={(e) =>
                onUpdate(nodeId, {
                  count: parseIntBounded(e.target.value, e.target.valueAsNumber, 0),
                })
              }
              placeholder="3"
            />
          )}
        </div>
      )}

      {mode === 'for_each' && (
        <div className="space-y-1.5">
          <FieldLabel>Items expression</FieldLabel>
          {readOnly ? (
            <ReadOnlyMono>{data.items_expr || '\u2014'}</ReadOnlyMono>
          ) : (
            <ExpressionInput
              flowId={flowId}
              nodeId={nodeId}
              definitionOverride={definitionOverride}
              value={data.items_expr ?? ''}
              onChange={(val) => onUpdate(nodeId, { items_expr: val })}
              placeholder="steps.scan.output.devices"
              ariaLabel="Items expression"
            />
          )}
          <p className="text-xs text-muted-foreground">
            Each iteration exposes <code className="font-mono">{'{{ loop.item }}'}</code> and{' '}
            <code className="font-mono">{'{{ loop.index }}'}</code>.
          </p>
        </div>
      )}

      <div className="space-y-1.5">
        <FieldLabel htmlFor="loop-max">Max iterations</FieldLabel>
        {readOnly ? (
          <p className="text-sm">
            {data.max_iterations ??
              (mode === 'count' || mode === 'for_each' ? 'Natural bound' : '100 (default)')}
          </p>
        ) : (
          <Input
            id="loop-max"
            type="number"
            min={1}
            max={100000}
            step={1}
            value={data.max_iterations ?? ''}
            onChange={(e) => {
              const parsed = parseIntBounded(e.target.value, e.target.valueAsNumber, 1);
              onUpdate(nodeId, {
                max_iterations: parsed != null ? Math.min(100000, parsed) : undefined,
              });
            }}
            placeholder={mode === 'count' || mode === 'for_each' ? 'natural bound' : '100'}
          />
        )}
        <p className="text-xs text-muted-foreground">
          Safety cap. Wire the <strong>Max Iterations</strong> handle to handle overrun, or leave it
          unwired to fail the run.
          {(mode === 'count' || mode === 'for_each') &&
            ' Defaults to the count / item total for this mode.'}
        </p>
      </div>

      {supportsParallel && (
        <div className="space-y-1.5">
          <FieldLabel htmlFor="loop-parallel">Max parallel iterations</FieldLabel>
          {readOnly ? (
            <p className="text-sm">{data.max_parallel_iterations ?? '1 (one at a time)'}</p>
          ) : (
            <Input
              id="loop-parallel"
              type="number"
              min={1}
              max={100000}
              step={1}
              value={data.max_parallel_iterations ?? ''}
              onChange={(e) => {
                const parsed = parseIntBounded(e.target.value, e.target.valueAsNumber, 1);
                const nextParallel = parsed != null && parsed > 1;
                onUpdate(nodeId, {
                  max_parallel_iterations: parsed != null ? Math.min(100000, parsed) : undefined,
                  // Concurrency and the inter-iteration delay are mutually
                  // exclusive; clear the one this change hides.
                  ...(nextParallel && { iteration_delay_sec: undefined }),
                  // The policy only means something with concurrency.
                  ...(nextParallel ? {} : { parallel_failure_policy: undefined }),
                });
              }}
              placeholder="1"
            />
          )}
          <p className="text-xs text-muted-foreground">
            How many iterations may run at once.{' '}
            <strong>1 (default) runs them one at a time</strong>; set it to the{' '}
            {mode === 'count' ? 'iteration count' : 'item total'} to run them all together. The body
            may not contain forks, joins, nested loops, set-variables nodes, or edges leaving the
            loop.
          </p>
          <p className="text-xs text-muted-foreground">
            Iterations still start at most <strong>Max parallel steps</strong> at a time (Settings →
            General → Advanced Options → Engine Concurrency, default 20), a window they share with
            any forks in this flow.
          </p>
        </div>
      )}

      {isParallel && (
        <div className="space-y-1.5">
          <FieldLabel id="loop-parallel-failure-label" htmlFor="loop-parallel-failure">
            When an iteration fails
          </FieldLabel>
          {readOnly ? (
            <ReadOnlySelectValue
              value={data.parallel_failure_policy || 'drain'}
              options={PARALLEL_FAILURE_POLICY_LABELS}
            />
          ) : (
            <Select
              value={data.parallel_failure_policy || 'drain'}
              onValueChange={(value) =>
                onUpdate(nodeId, {
                  parallel_failure_policy: value as ParallelIterationFailurePolicy,
                })
              }
            >
              <SelectTrigger
                id="loop-parallel-failure"
                aria-labelledby="loop-parallel-failure-label"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {PARALLEL_FAILURE_POLICY_LABELS.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          )}
          <p className="text-xs text-muted-foreground">
            Applies to an iteration that fails with no failure edge wired inside the body. The loop
            fails the run either way.
          </p>
        </div>
      )}

      {!isParallel && (
        <div className="space-y-1.5">
          <FieldLabel htmlFor="loop-delay">Delay between iterations (s)</FieldLabel>
          {readOnly ? (
            <p className="text-sm">{data.iteration_delay_sec ?? 0}s</p>
          ) : (
            <Input
              id="loop-delay"
              type="number"
              min={0}
              max={3600}
              step={1}
              value={data.iteration_delay_sec ?? ''}
              onChange={(e) => {
                const parsed = parseIntBounded(e.target.value, e.target.valueAsNumber, 0);
                onUpdate(nodeId, {
                  iteration_delay_sec: parsed != null ? Math.min(3600, parsed) : undefined,
                });
              }}
              placeholder="0"
            />
          )}
          <p className="text-xs text-muted-foreground">
            Wait before each repeat — pace polling loops instead of hammering devices. No delay
            before the first iteration.
          </p>
        </div>
      )}

      <AdvancedOptionsSection>
        <NodeIdOverrideField
          nodeIdOverrideDraft={nodeIdOverrideDraft}
          setNodeIdOverrideDraft={setNodeIdOverrideDraft}
          autoNodeIdPreview={autoNodeIdPreview}
          commitNodeIdOverride={commitNodeIdOverride}
          resetNodeIdOverrideDraft={resetNodeIdOverrideDraft}
        />
        <div className="space-y-1.5">
          <FieldLabel>Collect (optional)</FieldLabel>
          {readOnly ? (
            <ReadOnlyMono>{data.collect || '\u2014'}</ReadOnlyMono>
          ) : (
            <ExpressionInput
              flowId={flowId}
              nodeId={nodeId}
              definitionOverride={definitionOverride}
              value={data.collect ?? ''}
              onChange={(val) => onUpdate(nodeId, { collect: val })}
              placeholder="steps.apply.output.result"
              ariaLabel="Collect expression"
            />
          )}
          <p className="text-xs text-muted-foreground">
            Evaluated each iteration and gathered into{' '}
            <code className="font-mono">{'{{ steps.' + nodeId + '.output.results }}'}</code>.
          </p>
        </div>
      </AdvancedOptionsSection>

      <div className="text-sm text-muted-foreground space-y-1.5">
        <p>
          A <strong>Loop</strong> repeats its body. Wire <strong>Iterate</strong> into the body, end
          the body with a <strong>Loop End</strong> node (referencing this loop), and wire{' '}
          <strong>Done</strong> to what comes next.
        </p>
      </div>
    </>
  );
}
