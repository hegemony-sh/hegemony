// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { reparentToContainer } from '../src/pages/FlowGraphEditor/containers';
import { layerFlowGraph } from '../src/pages/FlowGraphEditor/layers';
import type { FlowGraphNode, FlowGraphEdge } from '../src/pages/FlowGraphEditor/types';

function frame(id: string, x: number, y: number, parentId?: string): FlowGraphNode {
  return {
    id,
    type: 'groupNode',
    data: { type: 'group', name: id, collapsed: false },
    position: { x, y },
    parentId,
    style: { width: 400, height: 300 },
  };
}
function step(x: number, y: number, parentId?: string): FlowGraphNode {
  return {
    id: 'step',
    type: 'stepNode',
    data: { type: 'step', name: 'Step' },
    position: { x, y },
    parentId,
  };
}

test('unmeasured palette nodes use the drop point inside nested frames and keep canvas position', () => {
  const outer = frame('outer', 300, 150);
  const inner = frame('inner', 60, 90, 'outer');
  const source = step(420, 300);
  const child = reparentToContainer(source, [inner, outer], source.position);
  expect(child).toMatchObject({ parentId: 'inner', position: { x: 60, y: 60 } });
  expect(source.parentId).toBeUndefined();
  expect(source.position).toEqual({ x: 420, y: 300 });
  // A point at the inner frame's edge is still a palette drop into it, even
  // if a guessed size would put the new node's centre outside the frame.
  expect(reparentToContainer(step(750, 530), [inner, outer], { x: 750, y: 530 }).parentId).toBe(
    'inner',
  );
});

test('existing children detach in canvas coordinates and frames cannot parent themselves or ancestors', () => {
  const outer = frame('outer', 300, 150);
  const inner = frame('inner', 60, 90, 'outer');
  const child = step(-300, 0, 'inner');
  expect(reparentToContainer(child, [outer, inner, child])).toMatchObject({
    parentId: undefined,
    position: { x: 60, y: 240 },
  });
  expect(reparentToContainer(outer, [inner, outer], { x: 420, y: 300 })).toBe(outer);
  const start = { ...step(420, 300), data: { type: 'start', name: 'Start' } } as FlowGraphNode;
  expect(reparentToContainer(start, [outer, inner], start.position)).toBe(start);
});

test('layering puts every nested frame below notes, edges and ordinary nodes without mutating state', () => {
  const outer = frame('outer', 300, 150);
  const inner = frame('inner', 60, 90, 'outer');
  const child = step(60, 60, 'inner');
  const note = {
    ...step(30, 30, 'inner'),
    id: 'note',
    data: { type: 'annotation', text: 'Note', color: 'yellow' },
  } as FlowGraphNode;
  const nodes = [child, { ...inner, selected: true }, { ...note, selected: true }, outer];
  const edges = [
    { id: 'edge', source: 'outer', target: 'step', selected: true },
  ] as FlowGraphEdge[];
  const before = structuredClone({ nodes, edges });
  const layered = layerFlowGraph(nodes, edges);
  const z = (id: string) => layered.nodes.find((n) => n.id === id)!.zIndex!;
  expect(z('outer')).toBeLessThan(z('inner'));
  expect(z('inner')).toBeLessThan(z('note'));
  expect(z('note')).toBeLessThan(layered.edges[0].zIndex!);
  expect(layered.edges[0].zIndex!).toBeLessThan(z('step'));
  expect({ nodes, edges }).toEqual(before);
});
