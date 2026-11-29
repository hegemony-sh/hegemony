// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Pure-logic coverage for the obstacle-avoiding edge router on large graphs:
 * close side-by-side steps take the plain Bézier, backward routes stay clear
 * of nodes, repeated renders hit the route cache, and a whole large flow
 * routes well inside one frame budget instead of freezing the page.
 */
import { Position } from '@xyflow/react';

import { test, expect } from './fixtures/base';
import {
  buildObstacles,
  clearRouteCache,
  findObstacleAvoidingPath,
  getSmartEdgePath,
  isBackwardEdge,
  type ObstacleRect,
  type Pt,
} from '../src/pages/FlowGraphEditor/smartEdgeRouting';

/** Does segment a→b pass through the inside of r (1px grace, as the router allows)? */
function crosses(a: Pt, b: Pt, r: ObstacleRect): boolean {
  const steps = 200;
  for (let i = 1; i < steps; i++) {
    const x = a[0] + ((b[0] - a[0]) * i) / steps;
    const y = a[1] + ((b[1] - a[1]) * i) / steps;
    if (x > r.x + 2 && x < r.x + r.w - 2 && y > r.y + 2 && y < r.y + r.h - 2) return true;
  }
  return false;
}

/**
 * The layout of a real 36-step test flow: three rows of steps 260px apart
 * (so neighbours are only 40px apart), every step joined to the next by a
 * success and a failure edge, plus the two long edges back to a row start.
 */
function largeFlow(): {
  nodes: { type: string; position: { x: number; y: number } }[];
  edges: { sx: number; sy: number; tx: number; ty: number }[];
} {
  const nodes: { type: string; position: { x: number; y: number } }[] = [
    { type: 'startNode', position: { x: 0, y: 0 } },
  ];
  for (let x = 260; x <= 2340; x += 260) nodes.push({ type: 'stepNode', position: { x, y: 0 } });
  nodes.push({ type: 'branchNode', position: { x: 2600, y: 0 } });
  for (let x = 260; x <= 2600; x += 260) nodes.push({ type: 'stepNode', position: { x, y: 300 } });
  for (let x = 260; x <= 2340; x += 260) nodes.push({ type: 'stepNode', position: { x, y: 600 } });
  nodes.push({ type: 'terminalNode', position: { x: 2860, y: 300 } });

  const edges: { sx: number; sy: number; tx: number; ty: number }[] = [];
  for (const { position } of nodes) {
    for (let k = 0; k < 2; k++) {
      edges.push({
        sx: position.x + 220,
        sy: position.y + 60,
        tx: position.x + 260,
        ty: position.y + 60,
      });
    }
  }
  // Row B end → row C start, branch → row B start: genuinely backward.
  edges.push({ sx: 2820, sy: 360, tx: 260, ty: 660 });
  edges.push({ sx: 2820, sy: 60, tx: 260, ty: 360 });
  return { nodes, edges };
}

test.describe('@smoke Edge routing on large graphs', () => {
  test('steps 40px apart get the plain forward curve', () => {
    expect(isBackwardEdge(480, 520)).toBe(false);
    expect(isBackwardEdge(480, 485)).toBe(true);
    expect(isBackwardEdge(480, 260)).toBe(true);
  });

  test('a backward route stays clear of every node', () => {
    clearRouteCache();
    const { nodes } = largeFlow();
    const obstacles = buildObstacles(nodes);
    // Branch (row A end) back to the first step of row B.
    const src: Pt = [2855, 60];
    const dst: Pt = [225, 360];
    const route = findObstacleAvoidingPath(src, dst, obstacles);
    expect(route[0]).toEqual(src);
    expect(route[route.length - 1]).toEqual(dst);
    expect(route.length).toBeGreaterThan(2);
    for (let i = 1; i < route.length; i++) {
      for (const r of obstacles) expect(crosses(route[i - 1], route[i], r)).toBe(false);
    }
  });

  test('the search widens when the near area has no way through', () => {
    clearRouteCache();
    // A wall far taller than the first search box, open only above y = -1800.
    // The pieces overlap: rects that merely touch leave a seam routes may use.
    const obstacles: ObstacleRect[] = [];
    for (let y = -1800; y < 2000; y += 200) obstacles.push({ x: 0, y, w: 100, h: 210 });
    const route = findObstacleAvoidingPath([200, 0], [-100, 0], obstacles);
    expect(route.length).toBeGreaterThan(2);
    expect(Math.min(...route.map((p) => p[1]))).toBeLessThanOrEqual(-1800);
    for (let i = 1; i < route.length; i++) {
      for (const r of obstacles) expect(crosses(route[i - 1], route[i], r)).toBe(false);
    }
  });

  test('a re-render with no node moved reuses the route', () => {
    clearRouteCache();
    const obstacles = buildObstacles(largeFlow().nodes);
    const first = findObstacleAvoidingPath([2855, 60], [225, 360], obstacles);
    const again = findObstacleAvoidingPath([2855, 60], [225, 360], obstacles);
    expect(again).toBe(first);
  });

  test('the whole large flow routes within a frame budget', () => {
    clearRouteCache();
    const { nodes, edges } = largeFlow();
    const obstacles = buildObstacles(nodes);
    const route = () => {
      for (const e of edges) {
        getSmartEdgePath({
          sourceX: e.sx,
          sourceY: e.sy,
          targetX: e.tx,
          targetY: e.ty,
          sourcePosition: Position.Right,
          targetPosition: Position.Left,
          obstacles,
        });
      }
    };
    const t0 = performance.now();
    route();
    const cold = performance.now() - t0;
    const t1 = performance.now();
    route();
    const warm = performance.now() - t1;
    // Before the fix this took ~3 seconds; generous bounds keep slow CI green.
    expect(cold).toBeLessThan(250);
    expect(warm).toBeLessThan(25);
  });

  test('a pathological canvas gives up instead of freezing', () => {
    clearRouteCache();
    // 2,500 scattered nodes, nothing reachable inside the budget.
    const obstacles: ObstacleRect[] = [];
    for (let i = 0; i < 50; i++) {
      for (let j = 0; j < 50; j++) obstacles.push({ x: i * 90, y: j * 90, w: 80, h: 80 });
    }
    const t0 = performance.now();
    const route = findObstacleAvoidingPath([4600, 2250], [-100, 2250], obstacles);
    expect(performance.now() - t0).toBeLessThan(1000);
    expect(route[0]).toEqual([4600, 2250]);
    expect(route[route.length - 1]).toEqual([-100, 2250]);
  });

  test('a corner-to-corner route over the whole grid stays within the budget', () => {
    clearRouteCache();
    // Opposite corners pull every node into the search: dropping candidate
    // points inside nodes alone would be ~50 million rect tests uncapped.
    const obstacles: ObstacleRect[] = [];
    for (let i = 0; i < 50; i++) {
      for (let j = 0; j < 50; j++) obstacles.push({ x: i * 90, y: j * 90, w: 80, h: 80 });
    }
    const t0 = performance.now();
    const route = findObstacleAvoidingPath([-100, -100], [4600, 4600], obstacles);
    expect(performance.now() - t0).toBeLessThan(100);
    expect(route).toEqual([
      [-100, -100],
      [4600, 4600],
    ]);
  });
});
