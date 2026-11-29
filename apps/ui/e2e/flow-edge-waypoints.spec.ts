// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Pure-logic coverage for user-editable edge waypoints: path geometry,
 * insert-segment lookup, and the mapping round-trip (including the
 * null/[]-to-absent normalization the dirty-state hash relies on).
 */
import { test, expect } from './fixtures/base';
import { apiToReactFlow, edgeKey, reactFlowToApi } from '../src/pages/FlowGraphEditor/mapping';
import {
  findNearestSegmentIndex,
  getWaypointEdgePath,
  type Pt,
} from '../src/pages/FlowGraphEditor/smartEdgeRouting';
import type { FlowGraphDefinition } from '../src/pages/FlowGraphEditor/types';

test.describe('@smoke Edge waypoint routing', () => {
  test('waypoint path is a smooth curve through the points', () => {
    const [path, labelX, labelY] = getWaypointEdgePath({
      sourceX: 0,
      sourceY: 0,
      targetX: 0,
      targetY: 300,
      waypoints: [
        { x: 300, y: 0 },
        { x: 300, y: 300 },
      ],
    });

    // Catmull-Rom cubic segments: every waypoint is an on-curve endpoint,
    // and the joins are smooth (no polyline corners).
    expect(path).toBe('M 0,0 C 50,0 250,-50 300,0 C 350,50 350,250 300,300 C 250,350 50,300 0,300');
    // Label sits at the arc-length midpoint of the control polyline.
    expect(labelX).toBe(300);
    expect(labelY).toBe(150);
  });

  test('collinear waypoints produce a straight curve through the point', () => {
    const [path] = getWaypointEdgePath({
      sourceX: 0,
      sourceY: 0,
      targetX: 600,
      targetY: 0,
      waypoints: [{ x: 300, y: 0 }],
    });
    expect(path).toBe('M 0,0 C 50,0 200,0 300,0 C 400,0 550,0 600,0');
  });

  test('findNearestSegmentIndex picks the grabbed segment', () => {
    const polyline: Pt[] = [
      [0, 0],
      [100, 0],
      [100, 100],
    ];
    expect(findNearestSegmentIndex(polyline, [50, -10])).toBe(0);
    expect(findNearestSegmentIndex(polyline, [110, 50])).toBe(1);
    expect(findNearestSegmentIndex(polyline, [10, 5])).toBe(0);
    // Degenerate single-segment polyline
    expect(
      findNearestSegmentIndex(
        [
          [0, 0],
          [10, 0],
        ],
        [5, 3],
      ),
    ).toBe(0);
  });

  test('apiToReactFlow lifts waypoints into edge data and normalizes null/[]', () => {
    const definition: FlowGraphDefinition = {
      nodes: [
        { id: 'a', type: 'start', name: 'A', position_x: 0, position_y: 0 },
        { id: 'b', type: 'terminal', name: 'B', position_x: 400, position_y: 0 },
        { id: 'c', type: 'terminal', name: 'C', position_x: 400, position_y: 200 },
      ],
      edges: [
        {
          source: 'a',
          source_outcome: 'start',
          target: 'b',
          waypoints: [
            { x: 150, y: 90 },
            { x: 300, y: 90 },
          ],
        },
        { source: 'a', source_outcome: 'start', target: 'c', waypoints: null },
      ],
    };

    const { edges } = apiToReactFlow(definition);
    expect(edges[0].data?.waypoints).toEqual([
      { x: 150, y: 90 },
      { x: 300, y: 90 },
    ]);
    // null (and []) normalize to absent so loaded and freshly-drawn edges hash alike
    expect(edges[1].data).not.toHaveProperty('waypoints');

    const emptied = apiToReactFlow({
      ...definition,
      edges: [{ source: 'a', source_outcome: 'start', target: 'b', waypoints: [] }],
    });
    expect(emptied.edges[0].data).not.toHaveProperty('waypoints');
  });

  test('reactFlowToApi emits waypoints only when present', () => {
    const definition: FlowGraphDefinition = {
      nodes: [
        { id: 'a', type: 'start', name: 'A', position_x: 0, position_y: 0 },
        { id: 'b', type: 'terminal', name: 'B', position_x: 400, position_y: 0 },
      ],
      edges: [{ source: 'a', source_outcome: 'start', target: 'b' }],
    };

    const rf = apiToReactFlow(definition);
    const plain = reactFlowToApi(rf.nodes, rf.edges);
    expect(plain.edges[0]).not.toHaveProperty('waypoints');

    const routed = rf.edges.map((e) => ({
      ...e,
      data: { ...e.data, waypoints: [{ x: 210, y: 45 }] },
    }));
    const saved = reactFlowToApi(rf.nodes, routed);
    expect(saved.edges[0].waypoints).toEqual([{ x: 210, y: 45 }]);
  });

  test('termination edges keep waypoint order across the visual swap', () => {
    const definition: FlowGraphDefinition = {
      nodes: [
        { id: 'monitor1', type: 'step', name: 'Monitor', position_x: 100, position_y: 100 },
        { id: 'join1', type: 'join', name: 'Join', position_x: 500, position_y: 100 },
      ],
      edges: [
        {
          source: 'monitor1',
          source_outcome: 'joined',
          target: 'join1',
          type: 'termination',
          waypoints: [
            { x: 400, y: 30 },
            { x: 250, y: 30 },
          ],
        },
      ],
    };

    const rf = apiToReactFlow(definition);
    // Rendered swapped (join -> monitor) but data passes through untouched.
    expect(rf.edges[0].source).toBe('join1');
    expect(rf.edges[0].data?.waypoints).toEqual([
      { x: 400, y: 30 },
      { x: 250, y: 30 },
    ]);

    const roundTripped = reactFlowToApi(rf.nodes, rf.edges);
    expect(roundTripped.edges[0]).toEqual(
      expect.objectContaining({
        source: 'monitor1',
        target: 'join1',
        type: 'termination',
        waypoints: [
          { x: 400, y: 30 },
          { x: 250, y: 30 },
        ],
      }),
    );
  });

  test('edgeKey ignores waypoints — routing edits keep edge identity', () => {
    const bare = { source: 'a', source_outcome: 'start', target: 'b' };
    expect(edgeKey({ ...bare })).toBe(edgeKey({ ...bare }));
    expect(edgeKey(bare)).toBe('x|a|start|b');
    expect(edgeKey({ ...bare, type: 'termination' })).toBe('t|a|start|b');
  });
});
