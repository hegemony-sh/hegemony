// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Obstacle-avoiding edge routing using visibility-graph Dijkstra.
 *
 * Shared by FlowGraphEditor (editor + detail) and RunGraphTab (run view).
 */
import { getBezierPath, Position } from '@xyflow/react';

export type Pt = [number, number];
export type ObstacleRect = { x: number; y: number; w: number; h: number };

/** Liang-Barsky: does segment (ax,ay)→(bx,by) cross the strict interior of rect? */
function segCrossesRect(ax: number, ay: number, bx: number, by: number, r: ObstacleRect): boolean {
  const dx = bx - ax;
  const dy = by - ay;
  let tmin = 0;
  let tmax = 1;
  const clips: [number, number][] = [
    [-dx, ax - r.x],
    [dx, r.x + r.w - ax],
    [-dy, ay - r.y],
    [dy, r.y + r.h - ay],
  ];
  for (const [p, q] of clips) {
    if (Math.abs(p) < 1e-10) {
      if (q < 1e-6) return false;
    } else {
      const t = q / p;
      if (p < 0) tmin = Math.max(tmin, t);
      else tmax = Math.min(tmax, t);
      if (tmin >= tmax - 1e-6) return false;
    }
  }
  return true;
}

function ptDist(a: Pt, b: Pt): number {
  return Math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2);
}

/** Is point strictly inside any obstacle? */
function ptInsideAny(p: Pt, obstacles: ObstacleRect[]): boolean {
  return obstacles.some(
    (o) => p[0] > o.x + 1 && p[0] < o.x + o.w - 1 && p[1] > o.y + 1 && p[1] < o.y + o.h - 1,
  );
}

type Box = { minX: number; minY: number; maxX: number; maxY: number };

function rectTouchesBox(r: ObstacleRect, b: Box): boolean {
  return r.x <= b.maxX && r.x + r.w >= b.minX && r.y <= b.maxY && r.y + r.h >= b.minY;
}

/** How far around the src→dst box the search first looks for obstacles. */
const SEARCH_MARGIN = 160;

/**
 * Most segment-vs-obstacle tests one route may run before it gives up and
 * falls back to a straight line. A route on a normal flow needs a few
 * thousand; the cap only stops a pathological canvas from freezing the page.
 */
export const ROUTE_WORK_BUDGET = 400_000;

/**
 * Obstacles a route between src and dst has to care about. Starts with the
 * obstacles touching the src/dst box plus a margin, then grows the box to
 * cover them and takes everything touching the grown box. Every candidate
 * point (src, dst, corners of the picked obstacles) lies inside the grown box,
 * so every segment between them does too: an obstacle outside it can never
 * block one, and leaving it out changes no route.
 */
function localObstacles(
  src: Pt,
  dst: Pt,
  obstacles: ObstacleRect[],
  margin: number,
): { corners: ObstacleRect[]; blockers: ObstacleRect[] } {
  const box: Box = {
    minX: Math.min(src[0], dst[0]) - margin,
    minY: Math.min(src[1], dst[1]) - margin,
    maxX: Math.max(src[0], dst[0]) + margin,
    maxY: Math.max(src[1], dst[1]) + margin,
  };
  const corners = obstacles.filter((o) => rectTouchesBox(o, box));
  const grown: Box = { ...box };
  for (const o of corners) {
    grown.minX = Math.min(grown.minX, o.x);
    grown.minY = Math.min(grown.minY, o.y);
    grown.maxX = Math.max(grown.maxX, o.x + o.w);
    grown.maxY = Math.max(grown.maxY, o.y + o.h);
  }
  return { corners, blockers: obstacles.filter((o) => rectTouchesBox(o, grown)) };
}

/**
 * A* over the visibility graph of `corners`' corner and side-midpoint
 * points, with `blockers` as impassable rects. Visibility is checked lazily,
 * only from points the search actually expands. Returns null when the work
 * budget runs out, [] when dst is unreachable.
 */
function searchVisibilityGraph(
  src: Pt,
  dst: Pt,
  corners: ObstacleRect[],
  blockers: ObstacleRect[],
  budget: { left: number },
): Pt[] | null {
  // Candidate waypoints: src, dst + all obstacle corners + side midpoints
  const pts: Pt[] = [src, dst];
  for (const obs of corners) {
    const mx = obs.x + obs.w / 2;
    const my = obs.y + obs.h / 2;
    pts.push(
      [obs.x, obs.y],
      [obs.x + obs.w, obs.y],
      [obs.x, obs.y + obs.h],
      [obs.x + obs.w, obs.y + obs.h],
      // side midpoints – help route between tightly packed nodes
      [mx, obs.y],
      [mx, obs.y + obs.h],
      [obs.x, my],
      [obs.x + obs.w, my],
    );
  }

  // Keep only points not inside any obstacle; src/dst always stay. This
  // pass alone is points × blockers rect tests: charge it up front.
  budget.left -= pts.length * blockers.length;
  if (budget.left < 0) return null;
  const valid = pts.filter((p, i) => i < 2 || !ptInsideAny(p, blockers));
  const srcIdx = 0;
  const dstIdx = 1;
  const n = valid.length;

  // Shrink by 1px so corner-grazing segments are allowed
  const shrunk = blockers
    .map((o) => ({ x: o.x + 1, y: o.y + 1, w: o.w - 2, h: o.h - 2 }))
    .filter((o) => o.w > 0 && o.h > 0);
  const visible = (a: Pt, b: Pt): boolean => {
    budget.left -= shrunk.length;
    for (const r of shrunk) {
      if (segCrossesRect(a[0], a[1], b[0], b[1], r)) return false;
    }
    return true;
  };

  const g = new Float64Array(n).fill(Infinity);
  const f = new Float64Array(n).fill(Infinity);
  const prev = new Int32Array(n).fill(-1);
  const closed = new Uint8Array(n);
  g[srcIdx] = 0;
  f[srcIdx] = ptDist(valid[srcIdx], valid[dstIdx]);

  for (;;) {
    let u = -1;
    let best = Infinity;
    for (let i = 0; i < n; i++) {
      if (!closed[i] && f[i] < best) {
        best = f[i];
        u = i;
      }
    }
    if (u === -1) return [];
    if (u === dstIdx) break;
    closed[u] = 1;
    for (let v = 0; v < n; v++) {
      if (closed[v]) continue;
      const d = ptDist(valid[u], valid[v]);
      const nd = g[u] + d;
      if (nd >= g[v]) continue;
      if (budget.left < 0) return null;
      if (!visible(valid[u], valid[v])) continue;
      g[v] = nd;
      f[v] = nd + ptDist(valid[v], valid[dstIdx]);
      prev[v] = u;
    }
  }

  const path: Pt[] = [];
  for (let i = dstIdx; i !== -1; i = prev[i]) path.push(valid[i]);
  path.reverse();
  return path;
}

/** Routes already found, per obstacle set (the cached set keeps its identity). */
let routeCache = new WeakMap<ObstacleRect[], Map<string, Pt[]>>();
const ROUTE_CACHE_LIMIT = 2000;

/** Forget every cached route (tests use it to measure cold runs). */
export function clearRouteCache(): void {
  routeCache = new WeakMap();
}

/**
 * Shortest path from src to dst treating each ObstacleRect as an impassable
 * boundary. Looks near the edge first and widens the search only when no
 * route exists there. Results are cached per obstacle set, so an edge that
 * re-renders without any node moving costs nothing.
 */
export function findObstacleAvoidingPath(src: Pt, dst: Pt, obstacles: ObstacleRect[]): Pt[] {
  let byRoute = routeCache.get(obstacles);
  const key = `${src[0]},${src[1]}>${dst[0]},${dst[1]}`;
  const hit = byRoute?.get(key);
  if (hit) return hit;

  const budget = { left: ROUTE_WORK_BUDGET };
  let route: Pt[] = [src, dst];
  for (let margin = SEARCH_MARGIN; ; margin *= 4) {
    const { corners, blockers } = localObstacles(src, dst, obstacles, margin);
    const found = searchVisibilityGraph(src, dst, corners, blockers, budget);
    if (found === null) break; // out of budget: straight line
    if (found.length > 0) {
      route = found;
      break;
    }
    if (corners.length === obstacles.length) break; // unreachable: straight line
  }

  if (!byRoute) {
    byRoute = new Map();
    routeCache.set(obstacles, byRoute);
  }
  if (byRoute.size >= ROUTE_CACHE_LIMIT) byRoute.clear();
  byRoute.set(key, route);
  return route;
}

/** Convert a polyline to an SVG path with rounded corners (quadratic Bézier). */
function polylineToSvgPath(points: Pt[], radius = 10): string {
  if (points.length < 2) return '';
  if (points.length === 2) {
    return `M ${points[0][0]},${points[0][1]} L ${points[1][0]},${points[1][1]}`;
  }
  const parts: string[] = [`M ${points[0][0]},${points[0][1]}`];
  for (let i = 1; i < points.length - 1; i++) {
    const prev = points[i - 1];
    const curr = points[i];
    const next = points[i + 1];
    const d1 = ptDist(prev, curr);
    const d2 = ptDist(curr, next);
    const r = Math.min(radius, d1 / 2, d2 / 2);
    if (r < 0.5) {
      parts.push(`L ${curr[0]},${curr[1]}`);
      continue;
    }
    const ux1 = (curr[0] - prev[0]) / d1;
    const uy1 = (curr[1] - prev[1]) / d1;
    const ux2 = (next[0] - curr[0]) / d2;
    const uy2 = (next[1] - curr[1]) / d2;
    parts.push(`L ${curr[0] - ux1 * r},${curr[1] - uy1 * r}`);
    parts.push(`Q ${curr[0]},${curr[1]} ${curr[0] + ux2 * r},${curr[1] + uy2 * r}`);
  }
  const last = points[points.length - 1];
  parts.push(`L ${last[0]},${last[1]}`);
  return parts.join(' ');
}

function getPolylineMidpoint(points: Pt[]): Pt {
  if (points.length === 0) return [0, 0];
  if (points.length === 1) return points[0];

  const segmentLengths: number[] = [];
  let totalLength = 0;

  for (let i = 1; i < points.length; i++) {
    const length = ptDist(points[i - 1], points[i]);
    segmentLengths.push(length);
    totalLength += length;
  }

  if (totalLength === 0) return points[Math.floor(points.length / 2)];

  const midpointDistance = totalLength / 2;
  let traversed = 0;

  for (let i = 1; i < points.length; i++) {
    const segmentLength = segmentLengths[i - 1];
    if (traversed + segmentLength >= midpointDistance) {
      const ratio = (midpointDistance - traversed) / segmentLength;
      const start = points[i - 1];
      const end = points[i];

      return [start[0] + (end[0] - start[0]) * ratio, start[1] + (end[1] - start[1]) * ratio];
    }
    traversed += segmentLength;
  }

  return points[points.length - 1];
}

function offsetPoint(x: number, y: number, position: Position, distance: number): Pt {
  switch (position) {
    case Position.Left:
      return [x - distance, y];
    case Position.Right:
      return [x + distance, y];
    case Position.Top:
      return [x, y - distance];
    case Position.Bottom:
      return [x, y + distance];
    default:
      return [x, y];
  }
}

// ---- Public API ----

/** Default padding around nodes for obstacle rects. */
export const OBSTACLE_PAD = 20;

/**
 * Canonical node dimensions for obstacle rects.
 * Using fixed sizes (instead of node.measured) ensures identical routing
 * across all views (editor, detail, run) even though run-view nodes
 * render taller due to status text and badges.
 */
const CANONICAL_SIZE: Record<string, [number, number]> = {
  forkNode: [56, 56],
  joinNode: [64, 64],
  startNode: [140, 56],
  terminalNode: [140, 56],
  // Compact docked "end" port pill inside a loop frame — the 220x120 default
  // would model it as a huge obstacle and force edges to detour around it.
  loopEndNode: [80, 26],
};
const DEFAULT_SIZE: [number, number] = [220, 120];

type ObstacleNode = {
  position: { x: number; y: number };
  type?: string;
  parentId?: string;
  internals?: { positionAbsolute?: { x: number; y: number } };
};

/**
 * Build obstacle rects from ReactFlow nodes.
 * Only needed for backward / self-loop edges.
 *
 * Uses `internals.positionAbsolute` (absolute canvas coordinates) when
 * available, falling back to `position` for ungrouped nodes.  Grouped
 * nodes whose position is relative to a parent would produce incorrect
 * obstacle rects without the absolute-position resolution.
 */
// Container node types are visual backdrops that wrap other nodes; they must
// not act as edge obstacles (edges legitimately route to/from nodes inside
// them, and their fixed CANONICAL/DEFAULT size would model them wrongly).
// Canvas notes are skipped too: edges may freely cross a note.
const NON_OBSTACLE_TYPES = new Set(['groupNode', 'loopNode', 'annotationNode']);

export function buildObstacles(nodes: ObstacleNode[], pad = OBSTACLE_PAD): ObstacleRect[] {
  const rects: ObstacleRect[] = [];
  for (const node of nodes) {
    if (NON_OBSTACLE_TYPES.has(node.type ?? '')) continue;
    const [w, h] = CANONICAL_SIZE[node.type ?? ''] ?? DEFAULT_SIZE;
    const pos = node.internals?.positionAbsolute ?? node.position;
    rects.push({
      x: pos.x - pad,
      y: pos.y - pad,
      w: w + pad * 2,
      h: h + pad * 2,
    });
  }
  return rects;
}

// Module-level cache so all edge components in the same render frame share obstacles.
let _obstacleCache: { key: string; result: ObstacleRect[] } | null = null;

/**
 * Cached wrapper around `buildObstacles`.
 * Returns the same array reference for the same set of node positions,
 * avoiding O(N × E) work when E backward edges each call this independently.
 */
export function getCachedObstacles(nodes: ObstacleNode[], pad = OBSTACLE_PAD): ObstacleRect[] {
  const key = nodes
    .map((n) => {
      const p = n.internals?.positionAbsolute ?? n.position;
      return `${p.x},${p.y}`;
    })
    .join('|');
  if (_obstacleCache?.key === key) return _obstacleCache.result;
  const result = buildObstacles(nodes, pad);
  _obstacleCache = { key, result };
  return result;
}

/**
 * Minimum horizontal gap (px) for a forward (left-to-right) edge. Kept small:
 * steps laid out side by side are often only ~40px apart, and every edge
 * treated as backward runs the obstacle search instead of a plain Bézier.
 */
const BACKWARD_EDGE_THRESHOLD = 10;

/**
 * Smart edge path: forward edges use standard Bezier; backward / self-loop
 * edges use a visibility-graph shortest path that avoids all node obstacles.
 */
export function getSmartEdgePath(params: {
  sourceX: number;
  sourceY: number;
  targetX: number;
  targetY: number;
  sourcePosition: Position;
  targetPosition: Position;
  obstacles?: ObstacleRect[];
}): [string, number, number] {
  const { sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, obstacles } = params;

  // Forward edge – standard Bezier works fine
  if (sourceX + BACKWARD_EDGE_THRESHOLD < targetX) {
    const [path, labelX, labelY] = getBezierPath(params);
    return [path, labelX, labelY];
  }

  // Backward / self-loop: obstacle-avoiding path
  const stubLen = 35;
  const srcStub = offsetPoint(sourceX, sourceY, sourcePosition, stubLen);
  const dstStub = offsetPoint(targetX, targetY, targetPosition, stubLen);

  const waypoints = findObstacleAvoidingPath(srcStub, dstStub, obstacles ?? []);

  // Full path: handle → stub → waypoints → stub → handle
  const fullPath: Pt[] = [[sourceX, sourceY], ...waypoints, [targetX, targetY]];
  const svgPath = polylineToSvgPath(fullPath, 12);

  // Label at path midpoint
  const [labelX, labelY] = getPolylineMidpoint(fullPath);
  return [svgPath, labelX, labelY];
}

/** Is the edge backward or a self-loop (needs obstacle avoidance)? */
export function isBackwardEdge(sourceX: number, targetX: number): boolean {
  return !(sourceX + BACKWARD_EDGE_THRESHOLD < targetX);
}

/** One end of an edge: where it touches the node and which way it leaves it. */
export type EdgeEnd = { x: number; y: number; dir: Pt };

/**
 * Forward test for an edge with an anchored end, generalising the left-to-right
 * rule above to any leaving direction: the target must lie ahead of the source
 * end, and the source ahead of the target end. For a right-hand source and a
 * left-hand target this is exactly `isBackwardEdge`'s complement.
 */
export function isAnchoredEdgeForward(source: EdgeEnd, target: EdgeEnd): boolean {
  const dx = target.x - source.x;
  const dy = target.y - source.y;
  const ahead = dx * source.dir[0] + dy * source.dir[1];
  const behind = -(dx * target.dir[0] + dy * target.dir[1]);
  return ahead > BACKWARD_EDGE_THRESHOLD && behind > BACKWARD_EDGE_THRESHOLD;
}

/** Distance along unit vector d from p (inside r) to r's boundary. */
function rayExitDistance(p: Pt, d: Pt, r: ObstacleRect): number {
  let t = Infinity;
  if (d[0] > 1e-9) t = Math.min(t, (r.x + r.w - p[0]) / d[0]);
  else if (d[0] < -1e-9) t = Math.min(t, (r.x - p[0]) / d[0]);
  if (d[1] > 1e-9) t = Math.min(t, (r.y + r.h - p[1]) / d[1]);
  else if (d[1] < -1e-9) t = Math.min(t, (r.y - p[1]) / d[1]);
  return Number.isFinite(t) ? Math.max(0, t) : 0;
}

/**
 * Stub point straight out of an anchored end, pushed past any obstacle it
 * would land in: obstacle rects use canonical node sizes, which can reach
 * further than the drawn node (a bottom anchor's 35px stub would otherwise
 * start the shortest-path search inside its own node).
 */
function exitStub(end: EdgeEnd, obstacles: ObstacleRect[], min = 35): Pt {
  let len = min;
  for (let i = 0; i < 8; i++) {
    const p: Pt = [end.x + end.dir[0] * len, end.y + end.dir[1] * len];
    const inside = obstacles.find(
      (o) => p[0] > o.x + 1 && p[0] < o.x + o.w - 1 && p[1] > o.y + 1 && p[1] < o.y + o.h - 1,
    );
    if (!inside) return p;
    len += rayExitDistance(p, end.dir, inside) + 1;
  }
  return [end.x + end.dir[0] * len, end.y + end.dir[1] * len];
}

/**
 * Path for an edge with at least one anchored end and no waypoints. Forward
 * edges get a cubic Bézier whose control points run straight out of each end
 * (React Flow's getBezierPath, generalised to diagonal directions); other
 * edges take the obstacle-avoiding route, starting and ending with a stub
 * along the end's direction.
 */
export function getAnchoredEdgePath(params: {
  source: EdgeEnd;
  target: EdgeEnd;
  obstacles?: ObstacleRect[];
}): [string, number, number] {
  const { source, target, obstacles } = params;

  if (isAnchoredEdgeForward(source, target)) {
    const dx = target.x - source.x;
    const dy = target.y - source.y;
    const ks = 0.5 * (dx * source.dir[0] + dy * source.dir[1]);
    const kt = -0.5 * (dx * target.dir[0] + dy * target.dir[1]);
    const c1: Pt = [source.x + source.dir[0] * ks, source.y + source.dir[1] * ks];
    const c2: Pt = [target.x + target.dir[0] * kt, target.y + target.dir[1] * kt];
    const path = `M${source.x},${source.y} C${c1[0]},${c1[1]} ${c2[0]},${c2[1]} ${target.x},${target.y}`;
    // Curve midpoint (t = 0.5), as React Flow places bezier labels.
    const labelX = source.x * 0.125 + c1[0] * 0.375 + c2[0] * 0.375 + target.x * 0.125;
    const labelY = source.y * 0.125 + c1[1] * 0.375 + c2[1] * 0.375 + target.y * 0.125;
    return [path, labelX, labelY];
  }

  const rects = obstacles ?? [];
  const route = findObstacleAvoidingPath(exitStub(source, rects), exitStub(target, rects), rects);
  const fullPath: Pt[] = [[source.x, source.y], ...route, [target.x, target.y]];
  const [labelX, labelY] = getPolylineMidpoint(fullPath);
  return [polylineToSvgPath(fullPath, 12), labelX, labelY];
}

/**
 * Smooth cubic-bezier path through all points (uniform Catmull-Rom
 * interpolation). The curve passes exactly through every point, so waypoint
 * handles always sit on the drawn edge.
 */
function smoothPathThroughPoints(points: Pt[]): string {
  if (points.length < 2) return '';
  if (points.length === 2) {
    return `M ${points[0][0]},${points[0][1]} L ${points[1][0]},${points[1][1]}`;
  }
  const parts = [`M ${points[0][0]},${points[0][1]}`];
  for (let i = 0; i < points.length - 1; i++) {
    const p0 = points[i - 1] ?? points[0];
    const p1 = points[i];
    const p2 = points[i + 1];
    const p3 = points[i + 2] ?? points[points.length - 1];
    const c1x = p1[0] + (p2[0] - p0[0]) / 6;
    const c1y = p1[1] + (p2[1] - p0[1]) / 6;
    const c2x = p2[0] - (p3[0] - p1[0]) / 6;
    const c2y = p2[1] - (p3[1] - p1[1]) / 6;
    parts.push(`C ${c1x},${c1y} ${c2x},${c2y} ${p2[0]},${p2[1]}`);
  }
  return parts.join(' ');
}

/** Length of the straight lead-out from an anchored end into a waypoint route. */
const WAYPOINT_LEAD = 24;

/**
 * Path for an edge with user-placed waypoints: a smooth curve through
 * source → waypoints → target. The user owns the route — no obstacle
 * avoidance — but the edge keeps the flowing bezier look of automatic edges
 * instead of degrading into straight polyline segments. An anchored end
 * (sourceDir / targetDir set) first runs a short way straight out of the
 * node, so the curve never cuts back across it towards the first waypoint;
 * ends at a node's own handle keep their old route.
 */
export function getWaypointEdgePath(params: {
  sourceX: number;
  sourceY: number;
  targetX: number;
  targetY: number;
  waypoints: Array<{ x: number; y: number }>;
  sourceDir?: Pt;
  targetDir?: Pt;
}): [string, number, number] {
  const { sourceX, sourceY, targetX, targetY, waypoints, sourceDir, targetDir } = params;
  const fullPath: Pt[] = [
    [sourceX, sourceY],
    ...(sourceDir
      ? [[sourceX + sourceDir[0] * WAYPOINT_LEAD, sourceY + sourceDir[1] * WAYPOINT_LEAD] as Pt]
      : []),
    ...waypoints.map((w): Pt => [w.x, w.y]),
    ...(targetDir
      ? [[targetX + targetDir[0] * WAYPOINT_LEAD, targetY + targetDir[1] * WAYPOINT_LEAD] as Pt]
      : []),
    [targetX, targetY],
  ];
  const svgPath = smoothPathThroughPoints(fullPath);
  const [labelX, labelY] = getPolylineMidpoint(fullPath);
  return [svgPath, labelX, labelY];
}

/**
 * Index of the polyline segment nearest to a point — where a new waypoint
 * should be inserted when the user starts dragging on the edge. Segment i
 * connects points[i] and points[i+1]; inserting at waypoint index i places
 * the new point between them.
 */
export function findNearestSegmentIndex(points: Pt[], p: Pt): number {
  let best = 0;
  let bestDist = Infinity;
  for (let i = 0; i < points.length - 1; i++) {
    const [ax, ay] = points[i];
    const [bx, by] = points[i + 1];
    const dx = bx - ax;
    const dy = by - ay;
    const lenSq = dx * dx + dy * dy;
    const t =
      lenSq === 0 ? 0 : Math.max(0, Math.min(1, ((p[0] - ax) * dx + (p[1] - ay) * dy) / lenSq));
    const px = ax + t * dx;
    const py = ay + t * dy;
    const dist = (p[0] - px) ** 2 + (p[1] - py) ** 2;
    if (dist < bestDist) {
      bestDist = dist;
      best = i;
    }
  }
  return best;
}
