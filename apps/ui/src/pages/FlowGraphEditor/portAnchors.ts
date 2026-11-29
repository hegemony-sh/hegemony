// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Port anchors: the 32 compass points where a node's port (its input or one
 * of its outputs) may sit on the node's outline.
 *
 * NE, SE, SW and NW are the node's corners and edges leave them diagonally.
 * The seven points between two corners — NWbN, NNW, NbW, N, NbE, NNE, NEbN
 * along the top, and so on round the node — are spread evenly along that
 * side and edges leave them straight out of the side. The points follow the
 * node's real outline: rounded corners and pill ends bend them onto the curve
 * (pointing radially out of it), and the fork/join diamonds put N/E/S/W on
 * their tips and the four corner points in the middle of their edges. Purely
 * visual; the API stores the compass name only.
 */
import { Position } from '@xyflow/react';

import type { Pt } from './smartEdgeRouting';
import type { PortAnchor, PortAnchors } from './types';

/** A node's box in absolute canvas coordinates (React Flow's measured size). */
export type NodeBox = { x: number; y: number; w: number; h: number };

/** Outline a node is drawn with: a rounded rectangle, or a 45°-rotated square. */
export type NodeShape = { kind: 'rounded'; radius: number } | { kind: 'diamond' };

/** Where a port sits and which way its edges leave the node (unit vector). */
export type AnchorPoint = { x: number; y: number; dir: Pt };

// Clockwise index from N. A Record (not an array) so the compiler rejects a
// missing or misspelled compass point against the API's PortAnchor enum.
const COMPASS_INDEX: Record<PortAnchor, number> = {
  N: 0,
  NbE: 1,
  NNE: 2,
  NEbN: 3,
  NE: 4,
  NEbE: 5,
  ENE: 6,
  EbN: 7,
  E: 8,
  EbS: 9,
  ESE: 10,
  SEbE: 11,
  SE: 12,
  SEbS: 13,
  SSE: 14,
  SbE: 15,
  S: 16,
  SbW: 17,
  SSW: 18,
  SWbS: 19,
  SW: 20,
  SWbW: 21,
  WSW: 22,
  WbS: 23,
  W: 24,
  WbN: 25,
  WNW: 26,
  NWbW: 27,
  NW: 28,
  NWbN: 29,
  NNW: 30,
  NbW: 31,
};

/** The 32 compass points, clockwise from N (the API enum's order). */
export const COMPASS_POINTS: readonly PortAnchor[] = (
  Object.keys(COMPASS_INDEX) as PortAnchor[]
).sort((a, b) => COMPASS_INDEX[a] - COMPASS_INDEX[b]);

/** The port name of a node's main input (its target handle has no id). */
export const INPUT_PORT = 'in';

/** A handle's port name: its id, or {@link INPUT_PORT} for the unnamed input. */
export function portName(type: 'source' | 'target', handleId: string | null | undefined): string {
  return handleId ?? (type === 'target' ? INPUT_PORT : '');
}

/**
 * Ports that never move: a loop's iterate port sits inside its frame, so a
 * point on the frame's outline would pull its edge out of the loop, and the
 * start node's trigger input is hidden. An anchor stored for one anyway (an
 * import, an API call) is ignored.
 */
const FIXED_PORTS = new Set(['iterate', 'trigger-in']);

/** Whether this port may move. */
export function canMovePort(port: string): boolean {
  return port !== '' && !FIXED_PORTS.has(port);
}

/** Where a port sits, or undefined when it is in its usual place. */
export function portAnchorOf(
  anchors: PortAnchors | undefined,
  port: string,
): PortAnchor | undefined {
  if (!anchors || !canMovePort(port) || !Object.prototype.hasOwnProperty.call(anchors, port)) {
    return undefined;
  }
  const anchor = anchors[port];
  return anchor in COMPASS_INDEX ? anchor : undefined;
}

/** Tailwind `rounded-lg`, the corner radius of the rectangular nodes. */
const DEFAULT_CORNER_RADIUS = 8;
const DIAMOND_TYPES = new Set(['forkNode', 'joinNode']);
const PILL_TYPES = new Set(['startNode', 'terminalNode', 'loopEndNode']);

/** The outline a React Flow node type is drawn with. */
export function shapeForNodeType(type: string | undefined, box: NodeBox): NodeShape {
  if (DIAMOND_TYPES.has(type ?? '')) return { kind: 'diamond' };
  const maxRadius = Math.min(box.w, box.h) / 2;
  if (PILL_TYPES.has(type ?? '')) return { kind: 'rounded', radius: maxRadius };
  return {
    kind: 'rounded',
    radius: Math.min(DEFAULT_CORNER_RADIUS, maxRadius),
  };
}

/** Direction an edge leaves a React Flow handle on the given side. */
export function positionDir(position: Position): Pt {
  switch (position) {
    case Position.Left:
      return [-1, 0];
    case Position.Top:
      return [0, -1];
    case Position.Bottom:
      return [0, 1];
    case Position.Right:
    default:
      return [1, 0];
  }
}

const SQRT1_2 = Math.SQRT1_2;

/** A side of the box walked clockwise: start corner, direction, outward normal, length. */
type Side = { start: Pt; along: Pt; normal: Pt; len: number };

function sidesOf(box: NodeBox): Side[] {
  const { x, y, w, h } = box;
  return [
    { start: [x, y], along: [1, 0], normal: [0, -1], len: w }, // top, west → east
    { start: [x + w, y], along: [0, 1], normal: [1, 0], len: h }, // right, north → south
    { start: [x + w, y + h], along: [-1, 0], normal: [0, 1], len: w }, // bottom, east → west
    { start: [x, y + h], along: [0, -1], normal: [-1, 0], len: h }, // left, south → north
  ];
}

/** Corner anchor (c: 0 NE, 1 SE, 2 SW, 3 NW) on a rounded rectangle: arc midpoint. */
function roundedCorner(box: NodeBox, radius: number, c: number): AnchorPoint {
  const sides = sidesOf(box);
  const before = sides[c];
  const after = sides[(c + 1) % 4];
  const dir: Pt = [
    (before.normal[0] + after.normal[0]) * SQRT1_2,
    (before.normal[1] + after.normal[1]) * SQRT1_2,
  ];
  // The corner is the end of `before`; the arc centre sits r in from both sides.
  const cx = after.start[0] - (before.normal[0] + after.normal[0]) * radius;
  const cy = after.start[1] - (before.normal[1] + after.normal[1]) * radius;
  return { x: cx + dir[0] * radius, y: cy + dir[1] * radius, dir };
}

/**
 * Point at fraction f along a rounded rectangle's side span, measured by arc
 * length from the corner anchor before it to the corner anchor after it
 * (half the first corner arc, the straight side, half the second arc).
 */
function roundedSidePoint(box: NodeBox, radius: number, side: number, f: number): AnchorPoint {
  const { start, along, normal, len } = sidesOf(box)[side];
  const r = radius;
  const quarter = (r * Math.PI) / 4; // half of one corner arc
  const straight = len - 2 * r;
  const s = f * (straight + 2 * quarter);

  if (r > 0 && s < quarter) {
    // On the first arc, between the corner anchor and the side's straight part.
    const psi = Math.PI / 4 - s / r;
    const d: Pt = [
      normal[0] * Math.cos(psi) - along[0] * Math.sin(psi),
      normal[1] * Math.cos(psi) - along[1] * Math.sin(psi),
    ];
    const cx = start[0] + along[0] * r - normal[0] * r;
    const cy = start[1] + along[1] * r - normal[1] * r;
    return { x: cx + d[0] * r, y: cy + d[1] * r, dir: d };
  }
  if (r <= 0 || s <= quarter + straight) {
    const t = r + (s - quarter);
    return {
      x: start[0] + along[0] * t,
      y: start[1] + along[1] * t,
      dir: normal,
    };
  }
  // On the second arc, towards the next corner anchor.
  const psi = (s - quarter - straight) / r;
  const d: Pt = [
    normal[0] * Math.cos(psi) + along[0] * Math.sin(psi),
    normal[1] * Math.cos(psi) + along[1] * Math.sin(psi),
  ];
  const cx = start[0] + along[0] * (len - r) - normal[0] * r;
  const cy = start[1] + along[1] * (len - r) - normal[1] * r;
  return { x: cx + d[0] * r, y: cy + d[1] * r, dir: d };
}

/**
 * Tips of a fork/join diamond: N, E, S, W. The node's box is the unrotated
 * square, so the tips stick out by half the square's diagonal from its centre.
 */
function diamondTips(box: NodeBox): Pt[] {
  const cx = box.x + box.w / 2;
  const cy = box.y + box.h / 2;
  const a = (box.w / 2) * Math.SQRT2;
  const b = (box.h / 2) * Math.SQRT2;
  return [
    [cx, cy - b],
    [cx + a, cy],
    [cx, cy + b],
    [cx - a, cy],
  ];
}

/** Outward normal of the clockwise segment p → q (screen coordinates, y down). */
function outwardNormal(p: Pt, q: Pt): Pt {
  const dx = q[0] - p[0];
  const dy = q[1] - p[1];
  const len = Math.hypot(dx, dy) || 1;
  return [dy / len, -dx / len];
}

function lerp(p: Pt, q: Pt, t: number): Pt {
  return [p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t];
}

/** Corner anchor (c: 0 NE, 1 SE, 2 SW, 3 NW) on a diamond: middle of its edge. */
function diamondCorner(box: NodeBox, c: number): AnchorPoint {
  const tips = diamondTips(box);
  const p = tips[c];
  const q = tips[(c + 1) % 4];
  const [x, y] = lerp(p, q, 0.5);
  return { x, y, dir: outwardNormal(p, q) };
}

/** Point at fraction f along a diamond's span through tip `side` (0 N … 3 W). */
function diamondSidePoint(box: NodeBox, side: number, f: number): AnchorPoint {
  const tips = diamondTips(box);
  const tip = tips[side];
  const prev = tips[(side + 3) % 4];
  const next = tips[(side + 1) % 4];
  const from = lerp(prev, tip, 0.5);
  const to = lerp(tip, next, 0.5);
  if (f < 0.5) {
    const [x, y] = lerp(from, tip, f / 0.5);
    return { x, y, dir: outwardNormal(prev, tip) };
  }
  if (f > 0.5) {
    const [x, y] = lerp(tip, to, (f - 0.5) / 0.5);
    return { x, y, dir: outwardNormal(tip, next) };
  }
  return { x: tip[0], y: tip[1], dir: sidesOf(box)[side].normal };
}

/** Position and leaving direction of a compass anchor on a node's outline. */
export function anchorPoint(box: NodeBox, shape: NodeShape, anchor: PortAnchor): AnchorPoint {
  const k = COMPASS_INDEX[anchor];
  if (k % 8 === 4) {
    const corner = (k - 4) / 8; // 0 NE, 1 SE, 2 SW, 3 NW
    return shape.kind === 'diamond'
      ? diamondCorner(box, corner)
      : roundedCorner(box, shape.radius, corner);
  }
  const side = Math.round(k / 8) % 4; // 0 top (N), 1 right (E), 2 bottom (S), 3 left (W)
  const step = (((k - (side * 8 - 4)) % 32) + 32) % 32; // 1..7 clockwise from the corner
  const f = step / 8;
  return shape.kind === 'diamond'
    ? diamondSidePoint(box, side, f)
    : roundedSidePoint(box, shape.radius, side, f);
}

/** All 32 anchors of a node, clockwise from N. */
export function allAnchorPoints(
  box: NodeBox,
  shape: NodeShape,
): Array<AnchorPoint & { anchor: PortAnchor }> {
  return COMPASS_POINTS.map((anchor) => ({
    anchor,
    ...anchorPoint(box, shape, anchor),
  }));
}

/** Extra reach given to the port's usual place so dropping back on it is easy. */
const HOME_BIAS = 6;

/**
 * The anchor nearest to a pointer, or null when the port's usual place
 * (`home`) is at least as close. Anchors in `taken` (where the node's other
 * ports sit) are skipped, so two ports never share a point.
 */
export function nearestAnchor(
  box: NodeBox,
  shape: NodeShape,
  pointer: Pt,
  home: Pt,
  taken: ReadonlySet<PortAnchor> = new Set(),
): PortAnchor | null {
  let best: PortAnchor | null = null;
  let bestDist = Math.hypot(pointer[0] - home[0], pointer[1] - home[1]) - HOME_BIAS;
  for (const a of allAnchorPoints(box, shape)) {
    if (taken.has(a.anchor)) continue;
    const d = Math.hypot(pointer[0] - a.x, pointer[1] - a.y);
    if (d < bestDist) {
      bestDist = d;
      best = a.anchor;
    }
  }
  return best;
}
