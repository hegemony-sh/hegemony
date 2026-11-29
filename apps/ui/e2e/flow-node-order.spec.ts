// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { orderParentsFirst } from '../src/pages/FlowGraphEditor/nodeOrder';

test('orders nested parents before children without changing positions or source objects', () => {
  const nodes = [
    { id: 'child', parentId: 'inner', position: { x: 30, y: 45 } },
    { id: 'start', position: { x: 0, y: 0 } },
    { id: 'inner', parentId: 'outer', position: { x: 60, y: 90 } },
    { id: 'outer', position: { x: 300, y: 150 } },
    { id: 'sibling', parentId: 'outer', position: { x: 15, y: 30 } },
  ];
  const original = structuredClone(nodes);
  const ordered = orderParentsFirst(nodes);
  expect(ordered.map((n) => n.id)).toEqual(['outer', 'inner', 'child', 'start', 'sibling']);
  expect(nodes).toEqual(original);
  for (const n of ordered) expect(n).toBe(nodes.find((source) => source.id === n.id));
  expect(orderParentsFirst(ordered)).toEqual(ordered);
});

test('retains every node when saved parents are missing or cyclic', () => {
  const nodes = [
    { id: 'orphan', parentId: 'missing' },
    { id: 'a', parentId: 'b' },
    { id: 'b', parentId: 'a' },
    { id: 'self', parentId: 'self' },
  ];
  const ordered = orderParentsFirst(nodes);
  expect(ordered).toHaveLength(nodes.length);
  expect(new Set(ordered)).toEqual(new Set(nodes));
  expect(orderParentsFirst([])).toEqual([]);
});
