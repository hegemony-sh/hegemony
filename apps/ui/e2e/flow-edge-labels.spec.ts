// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Pure-logic coverage for edge labels: default labels on branch and decision
 * edges (shown, never saved), the label offset round-trip, what an edit
 * stores, and what a label becomes when its case
 * or option is renamed.
 */
import { test, expect } from './fixtures/base';
import { apiToReactFlow, edgeKey, reactFlowToApi } from '../src/pages/FlowGraphEditor/mapping';
import {
  clampOffset,
  defaultEdgeLabel,
  labelAfterCaseRename,
  labelAfterEdit,
  namesByHandle,
  shownEdgeLabel,
} from '../src/pages/FlowGraphEditor/edgeLabels';
import type { FlowGraphDefinition, FlowGraphEdgeData } from '../src/pages/FlowGraphEditor/types';

function definition(edges: FlowGraphDefinition['edges']): FlowGraphDefinition {
  return {
    nodes: [
      { id: 'start', type: 'start', name: 'Start', position_x: 0, position_y: 0 },
      {
        id: 'env',
        type: 'branch',
        name: 'Env',
        cases: [{ id: 'prod', label: 'Production', when: '' }],
        position_x: 200,
        position_y: 0,
      },
      {
        id: 'pick',
        type: 'decision',
        name: 'Pick',
        handler: 'control.decision',
        options: [{ id: 'go', label: 'Go ahead' }],
        position_x: 400,
        position_y: 0,
      },
      {
        id: 'end',
        type: 'terminal',
        name: 'End',
        terminal_status: 'success',
        position_x: 600,
        position_y: 0,
      },
    ] as FlowGraphDefinition['nodes'],
    edges,
  };
}

function edgeOf(def: FlowGraphDefinition, source: string, outcome: string, target = 'end') {
  const { edges } = apiToReactFlow(def);
  return edges.find((e) => e.id === edgeKey({ source, source_outcome: outcome, target }));
}

/** What the canvas shows for an edge: stored label, else its default. */
function shownOf(def: FlowGraphDefinition, source: string, outcome: string, target = 'end') {
  const edge = edgeOf(def, source, outcome, target);
  const stored = typeof edge?.label === 'string' ? edge.label : undefined;
  return shownEdgeLabel(stored, (edge?.data as FlowGraphEdgeData | undefined)?.default_label);
}

test.describe('@smoke Edge labels', () => {
  test('branch and decision edges show their case or option name by default', () => {
    const def = definition([
      { source: 'start', source_outcome: 'start', target: 'env' },
      { source: 'env', source_outcome: 'case:prod', target: 'pick' },
      { source: 'env', source_outcome: 'else', target: 'end' },
      { source: 'pick', source_outcome: 'case:go', target: 'end' },
      { source: 'pick', source_outcome: 'expired', target: 'end' },
    ]);
    expect(shownOf(def, 'start', 'start', 'env')).toBeUndefined();
    expect(shownOf(def, 'env', 'case:prod', 'pick')).toBe('Production');
    expect(shownOf(def, 'env', 'else')).toBe('Else');
    expect(shownOf(def, 'pick', 'case:go')).toBe('Go ahead');
    expect(shownOf(def, 'pick', 'expired')).toBe('Expired');
  });

  test('default labels are never saved: an unchanged flow round-trips without labels', () => {
    const def = definition([
      { source: 'env', source_outcome: 'case:prod', target: 'pick' },
      { source: 'env', source_outcome: 'else', target: 'end' },
      { source: 'pick', source_outcome: 'case:go', target: 'end' },
      { source: 'pick', source_outcome: 'expired', target: 'end' },
    ]);
    const { nodes, edges } = apiToReactFlow(def);
    for (const edge of reactFlowToApi(nodes, edges).edges) {
      expect(edge.label).toBeUndefined();
    }
  });

  test('defaults cover only case outcomes, a branch else and a decision expired', () => {
    const branch = { type: 'branch', cases: [{ id: 'p', label: 'Prod' }] };
    const decision = { type: 'decision', options: [{ id: 'go', label: 'Go' }] };
    expect(defaultEdgeLabel(branch, 'case:p')).toBe('Prod');
    expect(defaultEdgeLabel(branch, 'case:missing')).toBe('missing');
    expect(defaultEdgeLabel(branch, 'else')).toBe('Else');
    expect(defaultEdgeLabel(branch, 'error')).toBeUndefined();
    expect(defaultEdgeLabel(decision, 'case:go')).toBe('Go');
    expect(defaultEdgeLabel(decision, 'expired')).toBe('Expired');
    expect(defaultEdgeLabel(decision, 'error')).toBeUndefined();
    expect(defaultEdgeLabel({ type: 'step' }, 'success')).toBeUndefined();
    expect(defaultEdgeLabel(undefined, 'case:p')).toBeUndefined();
  });

  test('a stored label wins over the default, and an empty one hides it', () => {
    const def = definition([
      { source: 'env', source_outcome: 'case:prod', target: 'end', label: 'Prod\n(EU)' },
      { source: 'env', source_outcome: 'else', target: 'end', label: '' },
    ]);
    expect(shownOf(def, 'env', 'case:prod')).toBe('Prod\n(EU)');
    expect(shownOf(def, 'env', 'else')).toBe('');
  });

  test('label_offset round-trips and is absent when not set', () => {
    const def = definition([
      {
        source: 'start',
        source_outcome: 'start',
        target: 'end',
        label: 'Nightly',
        label_offset: { x: -70, y: 10 },
      },
      { source: 'env', source_outcome: 'else', target: 'end' },
    ]);
    const { nodes, edges } = apiToReactFlow(def);
    const moved = edges.find((e) => e.source === 'start');
    expect((moved?.data as FlowGraphEdgeData | undefined)?.label_offset).toEqual({
      x: -70,
      y: 10,
    });

    const back = reactFlowToApi(nodes, edges);
    const [first, second] = back.edges;
    expect(first.label).toBe('Nightly');
    expect(first.label_offset).toEqual({ x: -70, y: 10 });
    expect(second).not.toHaveProperty('label_offset');
    expect(second).not.toHaveProperty('default_label');
  });

  test('an edit stores only what the user changed', () => {
    // Unchanged text is no edit.
    expect(labelAfterEdit('Else', 'Else', 'Else')).toEqual({ changed: false });
    expect(labelAfterEdit('', undefined, undefined)).toEqual({ changed: false });
    expect(labelAfterEdit('Nightly  ', 'Nightly', undefined)).toEqual({ changed: false });
    // A stored label ending in whitespace is kept as-is when confirmed untouched.
    expect(labelAfterEdit('Nightly\n', 'Nightly\n', undefined)).toEqual({ changed: false });
    // New text is stored.
    expect(labelAfterEdit('Nightly', undefined, undefined)).toEqual({
      changed: true,
      label: 'Nightly',
    });
    // Clearing a plain edge stores nothing; clearing a default stores "".
    expect(labelAfterEdit('', 'Nightly', undefined)).toEqual({ changed: true, label: undefined });
    expect(labelAfterEdit('', 'Else', 'Else')).toEqual({ changed: true, label: '' });
    // Typing the default back stores nothing, so the default follows renames.
    expect(labelAfterEdit('Else', 'Skip', 'Else')).toEqual({ changed: true, label: undefined });
  });

  test('renaming a case drops a stored copy of the old name and keeps typed labels', () => {
    // Older flows stored the case name: drop it so the new default shows.
    expect(labelAfterCaseRename('Case 1', 'Case 1', 'Production')).toBeUndefined();
    // No stored label: the default already follows the rename.
    expect(labelAfterCaseRename(undefined, 'Case 1', 'Production')).toBeUndefined();
    // Typed by hand, or cleared on purpose: keep it.
    expect(labelAfterCaseRename('Prod (EU only)', 'Case 1', 'Production')).toBe('Prod (EU only)');
    expect(labelAfterCaseRename('', 'Case 1', 'Production')).toBe('');
    // Name unchanged (another field of the case was edited): keep everything.
    expect(labelAfterCaseRename('Case 1', 'Case 1', 'Case 1')).toBe('Case 1');
  });

  test('dragged label offsets stay within the range the API accepts', () => {
    expect(clampOffset(250)).toBe(250);
    expect(clampOffset(-250)).toBe(-250);
    expect(clampOffset(100_004)).toBe(100_000);
    expect(clampOffset(-100_004)).toBe(-100_000);
  });

  test('namesByHandle keys names by their case handle', () => {
    const names = namesByHandle([
      { id: 'a', label: 'Option A' },
      { id: 'b', label: 'Option B' },
    ]);
    expect(names.get('case:a')).toBe('Option A');
    expect(names.get('case:b')).toBe('Option B');
    expect(namesByHandle(undefined).size).toBe(0);
  });
});
