// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Pure-logic coverage for moved ports (each port can sit on one of the 32
 * compass points on its node's outline): anchor geometry on each outline,
 * port names and the ports that never move, nearest-anchor snapping (skipping
 * points other ports hold), routing out of a moved port, the mapping
 * round-trip, and waypoints following nodes that are dragged together.
 */
import { test, expect } from './fixtures/base';
import {
  absoluteDragDeltas,
  createWaypointDragSnapshot,
  waypointsAfterDrag,
} from '../src/pages/FlowGraphEditor/dragWaypoints';
import {
  allAnchorPoints,
  anchorPoint,
  canMovePort,
  COMPASS_POINTS,
  nearestAnchor,
  portAnchorOf,
  portName,
  shapeForNodeType,
  type NodeBox,
  type NodeShape,
} from '../src/pages/FlowGraphEditor/portAnchors';
import { apiToReactFlow, reactFlowToApi } from '../src/pages/FlowGraphEditor/mapping';
import {
  getAnchoredEdgePath,
  getWaypointEdgePath,
  isAnchoredEdgeForward,
} from '../src/pages/FlowGraphEditor/smartEdgeRouting';
import type { FlowGraphDefinition, PortAnchor } from '../src/pages/FlowGraphEditor/types';

const BOX: NodeBox = { x: 100, y: 50, w: 160, h: 80 };
const SHARP: NodeShape = { kind: 'rounded', radius: 0 };
const R = Math.SQRT1_2;

function expectPoint(
  actual: { x: number; y: number; dir: [number, number] },
  x: number,
  y: number,
  dir?: [number, number],
) {
  expect(actual.x).toBeCloseTo(x, 3);
  expect(actual.y).toBeCloseTo(y, 3);
  if (dir) {
    expect(actual.dir[0]).toBeCloseTo(dir[0], 3);
    expect(actual.dir[1]).toBeCloseTo(dir[1], 3);
  }
}

/** Numbers of an SVG path, in order. */
function pathNumbers(d: string): number[] {
  return (d.match(/-?\d+(\.\d+)?(e-?\d+)?/g) ?? []).map(Number);
}

test.describe('@smoke Port anchors', () => {
  test('the compass is the 32 points clockwise from N', () => {
    expect(COMPASS_POINTS).toEqual([
      'N',
      'NbE',
      'NNE',
      'NEbN',
      'NE',
      'NEbE',
      'ENE',
      'EbN',
      'E',
      'EbS',
      'ESE',
      'SEbE',
      'SE',
      'SEbS',
      'SSE',
      'SbE',
      'S',
      'SbW',
      'SSW',
      'SWbS',
      'SW',
      'SWbW',
      'WSW',
      'WbS',
      'W',
      'WbN',
      'WNW',
      'NWbW',
      'NW',
      'NWbN',
      'NNW',
      'NbW',
    ]);
  });

  test('sharp rectangle: side middles, diagonal corners, even spacing between', () => {
    expectPoint(anchorPoint(BOX, SHARP, 'N'), 180, 50, [0, -1]);
    expectPoint(anchorPoint(BOX, SHARP, 'E'), 260, 90, [1, 0]);
    expectPoint(anchorPoint(BOX, SHARP, 'S'), 180, 130, [0, 1]);
    expectPoint(anchorPoint(BOX, SHARP, 'W'), 100, 90, [-1, 0]);
    expectPoint(anchorPoint(BOX, SHARP, 'NE'), 260, 50, [R, -R]);
    expectPoint(anchorPoint(BOX, SHARP, 'SW'), 100, 130, [-R, R]);
    // Eighths of each side, walked clockwise from the corner before it.
    expectPoint(anchorPoint(BOX, SHARP, 'NWbN'), 120, 50, [0, -1]);
    expectPoint(anchorPoint(BOX, SHARP, 'NEbN'), 240, 50, [0, -1]);
    expectPoint(anchorPoint(BOX, SHARP, 'NEbE'), 260, 60, [1, 0]);
    expectPoint(anchorPoint(BOX, SHARP, 'SEbS'), 240, 130, [0, 1]);
    expectPoint(anchorPoint(BOX, SHARP, 'SWbW'), 100, 120, [-1, 0]);
  });

  test('rounded corners put the corner anchors on the arc', () => {
    const shape = shapeForNodeType('stepNode', BOX);
    expect(shape).toEqual({ kind: 'rounded', radius: 8 });
    // Arc centre (252, 58), radius 8, at 45°.
    expectPoint(anchorPoint(BOX, shape, 'NE'), 252 + 8 * R, 58 - 8 * R, [R, -R]);
    // The straight parts of the sides are unchanged.
    expectPoint(anchorPoint(BOX, shape, 'N'), 180, 50, [0, -1]);
    expectPoint(anchorPoint(BOX, shape, 'W'), 100, 90, [-1, 0]);
  });

  test('pill ends follow the semicircle at the compass angles', () => {
    const pill: NodeBox = { x: 0, y: 0, w: 140, h: 40 };
    const shape = shapeForNodeType('terminalNode', pill);
    expect(shape).toEqual({ kind: 'rounded', radius: 20 });
    expectPoint(anchorPoint(pill, shape, 'W'), 0, 20, [-1, 0]);
    expectPoint(anchorPoint(pill, shape, 'NW'), 20 - 20 * R, 20 - 20 * R, [-R, -R]);
    // WbN is 11.25° above west on the left semicircle.
    const a = (11.25 * Math.PI) / 180;
    expectPoint(anchorPoint(pill, shape, 'WbN'), 20 - 20 * Math.cos(a), 20 - 20 * Math.sin(a), [
      -Math.cos(a),
      -Math.sin(a),
    ]);
    for (const anchor of ['SWbW', 'WSW', 'WbS', 'W', 'WbN', 'WNW', 'NWbW'] as PortAnchor[]) {
      const p = anchorPoint(pill, shape, anchor);
      expect(Math.hypot(p.x - 20, p.y - 20)).toBeCloseTo(20, 3);
    }
  });

  test('diamond: N/E/S/W on the tips, the corners mid-edge', () => {
    const square: NodeBox = { x: 0, y: 0, w: 40, h: 40 };
    const shape = shapeForNodeType('forkNode', square);
    expect(shape).toEqual({ kind: 'diamond' });
    const tip = 20 * Math.SQRT2; // half the rotated square's diagonal
    expectPoint(anchorPoint(square, shape, 'N'), 20, 20 - tip, [0, -1]);
    expectPoint(anchorPoint(square, shape, 'E'), 20 + tip, 20, [1, 0]);
    expectPoint(anchorPoint(square, shape, 'NE'), 20 + tip / 2, 20 - tip / 2, [R, -R]);
    // NbE: a quarter of the way from the N tip to the NE mid-edge point.
    expectPoint(anchorPoint(square, shape, 'NbE'), 20 + tip / 8, 20 - tip + tip / 8, [R, -R]);
  });

  test('anchors run once clockwise round every outline', () => {
    const cases: Array<[NodeBox, NodeShape]> = [
      [BOX, SHARP],
      [BOX, shapeForNodeType('stepNode', BOX)],
      [{ x: 0, y: 0, w: 140, h: 40 }, shapeForNodeType('startNode', { x: 0, y: 0, w: 140, h: 40 })],
      [{ x: 0, y: 0, w: 48, h: 48 }, { kind: 'diamond' }],
    ];
    for (const [box, shape] of cases) {
      const cx = box.x + box.w / 2;
      const cy = box.y + box.h / 2;
      const points = allAnchorPoints(box, shape);
      expect(points.map((p) => p.anchor)).toEqual(COMPASS_POINTS);
      // Screen angle (y down) grows clockwise: every step moves forward a
      // little (a step backwards would unwrap to nearly a full turn), and
      // the 31 steps together stay within one turn.
      let previous = Math.atan2(points[0].y - cy, points[0].x - cx);
      let sweep = 0;
      for (const p of points.slice(1)) {
        let angle = Math.atan2(p.y - cy, p.x - cx);
        while (angle <= previous) angle += 2 * Math.PI;
        expect(angle - previous).toBeLessThan(Math.PI / 2);
        sweep += angle - previous;
        previous = angle;
      }
      expect(sweep).toBeLessThan(2 * Math.PI);
    }
  });

  test('ports are named by handle id, the unnamed input is "in"', () => {
    expect(portName('target', null)).toBe('in');
    expect(portName('target', undefined)).toBe('in');
    expect(portName('target', 'termination')).toBe('termination');
    expect(portName('source', 'failure')).toBe('failure');
    expect(portName('source', 'case:reboot')).toBe('case:reboot');
  });

  test("a loop's iterate port and the start's trigger input never move", () => {
    for (const fixed of ['iterate', 'trigger-in', '']) expect(canMovePort(fixed)).toBe(false);
    for (const port of ['in', 'success', 'failure', 'start', 'fork', 'joined', 'done']) {
      expect(canMovePort(port)).toBe(true);
    }
    // An anchor stored for a fixed port (an import, an API call) is ignored,
    // and so is anything that is not a compass point.
    const anchors = { iterate: 'S', failure: 'S', in: 'top' } as unknown as Record<
      string,
      PortAnchor
    >;
    expect(portAnchorOf(anchors, 'iterate')).toBeUndefined();
    expect(portAnchorOf(anchors, 'failure')).toBe('S');
    expect(portAnchorOf(anchors, 'in')).toBeUndefined();
    expect(portAnchorOf(anchors, 'constructor')).toBeUndefined();
    expect(portAnchorOf(undefined, 'failure')).toBeUndefined();
  });

  test('nearestAnchor snaps to the closest point, or back to the usual place', () => {
    expect(nearestAnchor(BOX, SHARP, [182, 44], [92, 90])).toBe('N');
    expect(nearestAnchor(BOX, SHARP, [262, 52], [92, 90])).toBe('NE');
    // Near the port's usual place: no anchor.
    expect(nearestAnchor(BOX, SHARP, [93, 90], [92, 90])).toBeNull();
    // Right on an anchor beats a usual place 8px away.
    expect(nearestAnchor(BOX, SHARP, [100, 90], [92, 90])).toBe('W');
  });

  test("nearestAnchor skips points the node's other ports hold", () => {
    // Right on N, but another port sits there: the next point along wins.
    const next = nearestAnchor(BOX, SHARP, [180, 50], [92, 90], new Set<PortAnchor>(['N']));
    expect(['NbW', 'NbE']).toContain(next);
  });

  test('the anchored forward test generalises left-to-right to any direction', () => {
    const right = { x: 0, y: 0, dir: [1, 0] as [number, number] };
    expect(isAnchoredEdgeForward(right, { x: 100, y: 0, dir: [-1, 0] })).toBe(true);
    expect(isAnchoredEdgeForward(right, { x: 5, y: 0, dir: [-1, 0] })).toBe(false);
    const down = { x: 0, y: 0, dir: [0, 1] as [number, number] };
    expect(isAnchoredEdgeForward(down, { x: 0, y: 200, dir: [0, -1] })).toBe(true);
    expect(isAnchoredEdgeForward(down, { x: 0, y: -200, dir: [0, -1] })).toBe(false);
  });

  test('a forward anchored edge leaves and enters along the anchor directions', () => {
    const [path, labelX, labelY] = getAnchoredEdgePath({
      source: { x: 0, y: 0, dir: [0, 1] },
      target: { x: 0, y: 200, dir: [0, -1] },
    });
    expect(path).toBe('M0,0 C0,100 0,100 0,200');
    expect(labelX).toBe(0);
    expect(labelY).toBe(100);

    const [diagonal] = getAnchoredEdgePath({
      source: { x: 0, y: 0, dir: [R, -R] },
      target: { x: 200, y: -200, dir: [-R, R] },
    });
    const n = pathNumbers(diagonal);
    // Both control points sit on the diagonal, halfway along it.
    [0, 0, 100, -100, 100, -100, 200, -200].forEach((v, i) => expect(n[i]).toBeCloseTo(v, 6));
  });

  test('a backward anchored edge starts straight out of the anchor, clear of obstacles', () => {
    const source = { x: 100, y: 100, dir: [0, 1] as [number, number] };
    const target = { x: 100, y: 0, dir: [0, -1] as [number, number] };
    // The anchor's own (padded) node reaches 120px down: the stub clears it.
    const [shallow] = getAnchoredEdgePath({
      source,
      target,
      obstacles: [{ x: 40, y: 20, w: 120, h: 100 }],
    });
    let n = pathNumbers(shallow);
    expect(n.slice(0, 2)).toEqual([100, 100]);
    expect(n[2]).toBe(100); // first segment runs straight down
    expect(n[3]).toBeGreaterThan(100);

    // A canonical obstacle deeper than the 35px stub: pushed out past it.
    const [deep] = getAnchoredEdgePath({
      source,
      target,
      obstacles: [{ x: 40, y: 20, w: 120, h: 200 }],
    });
    n = pathNumbers(deep);
    expect(n[2]).toBe(100);
    expect(n[3]).toBeGreaterThan(200);
  });

  test('waypoint routes get a lead-out on anchored ends only', () => {
    const base = {
      sourceX: 0,
      sourceY: 0,
      targetX: 600,
      targetY: 0,
      waypoints: [{ x: 300, y: 0 }],
    };
    // Unanchored: the route is exactly as before.
    expect(getWaypointEdgePath(base)[0]).toBe('M 0,0 C 50,0 200,0 300,0 C 400,0 550,0 600,0');
    // Anchored source leaving downwards: the curve passes 24px straight below it.
    const [led] = getWaypointEdgePath({ ...base, sourceDir: [0, 1] });
    expect(led.startsWith('M 0,0 C ')).toBe(true);
    expect(led).toContain(' 0,24 C ');
  });

  test('mapping round-trips moved ports on their nodes', () => {
    const definition: FlowGraphDefinition = {
      nodes: [
        {
          id: 'step1',
          type: 'step',
          name: 'Step',
          position_x: 0,
          position_y: 0,
          port_anchors: { failure: 'S', in: 'NW' },
        },
        {
          id: 'join1',
          type: 'join',
          name: 'Join',
          position_x: 500,
          position_y: 100,
          port_anchors: null,
        },
        { id: 'end1', type: 'terminal', name: 'End', position_x: 900, position_y: 0 },
      ],
      edges: [{ source: 'step1', source_outcome: 'success', target: 'end1' }],
    };

    const rf = apiToReactFlow(definition);
    expect(rf.nodes[0].data.port_anchors).toEqual({ failure: 'S', in: 'NW' });
    // null and absent both mean every port in its usual place.
    expect('port_anchors' in rf.nodes[1].data).toBe(false);
    expect('port_anchors' in rf.nodes[2].data).toBe(false);
    // Edges carry no anchors of their own.
    expect(Object.keys(rf.edges[0].data ?? {}).some((k) => k.includes('anchor'))).toBe(false);

    const saved = reactFlowToApi(rf.nodes, rf.edges);
    expect(saved.nodes[0].port_anchors).toEqual({ failure: 'S', in: 'NW' });
    expect('port_anchors' in saved.nodes[1]).toBe(false);

    // A node whose ports all went back stores nothing.
    rf.nodes[0].data = { ...rf.nodes[0].data, port_anchors: {} };
    expect('port_anchors' in reactFlowToApi(rf.nodes, rf.edges).nodes[0]).toBe(false);
  });

  test('waypoints follow only edges whose ends moved together', () => {
    const nodes = [
      { id: 'a' },
      { id: 'b' },
      { id: 'g' },
      { id: 'c', parentId: 'g' },
      { id: 'd', parentId: 'g' },
    ];
    const edges = [
      { id: 'ab', source: 'a', target: 'b', data: { waypoints: [{ x: 10, y: 10 }] } },
      { id: 'ac', source: 'a', target: 'c', data: { waypoints: [{ x: 20, y: 20 }] } },
      { id: 'cd', source: 'c', target: 'd', data: { waypoints: [{ x: 30, y: 30 }] } },
      { id: 'bare', source: 'a', target: 'b', data: {} },
    ];

    // a and b dragged together: ab follows, ac (c stayed) does not.
    const both = createWaypointDragSnapshot(nodes, edges, [
      { id: 'a', position: { x: 0, y: 0 } },
      { id: 'b', position: { x: 300, y: 0 } },
    ]);
    expect(both.edges.has('bare')).toBe(false);
    let after = waypointsAfterDrag(
      both,
      absoluteDragDeltas(both, [
        { id: 'a', position: { x: 30, y: 15 } },
        { id: 'b', position: { x: 330, y: 15 } },
      ]),
    );
    expect(after.get('ab')).toEqual([{ x: 40, y: 25 }]);
    expect(after.get('ac')).toEqual([{ x: 20, y: 20 }]);

    // The group dragged: its children's edge follows, the edge leaving it does not.
    const group = createWaypointDragSnapshot(nodes, edges, [
      { id: 'g', position: { x: 500, y: 500 } },
    ]);
    after = waypointsAfterDrag(
      group,
      absoluteDragDeltas(group, [{ id: 'g', position: { x: 455, y: 500 } }]),
    );
    expect(after.get('cd')).toEqual([{ x: -15, y: 30 }]);
    expect(after.get('ac')).toEqual([{ x: 20, y: 20 }]);

    // One end alone: the route stays put.
    const one = createWaypointDragSnapshot(nodes, edges, [{ id: 'a', position: { x: 0, y: 0 } }]);
    after = waypointsAfterDrag(
      one,
      absoluteDragDeltas(one, [{ id: 'a', position: { x: 90, y: 90 } }]),
    );
    expect(after.get('ab')).toEqual([{ x: 10, y: 10 }]);
  });
});
