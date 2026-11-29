// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Waypoints follow nodes that move together. Waypoints are absolute canvas
 * points, so dragging a group or loop (with everything inside it) or several
 * selected nodes would otherwise leave the routes of the edges among them
 * behind. An edge's waypoints shift only while both of its ends move by the
 * same amount; when just one end moves, the user's route stays put.
 */
import type { EdgeWaypoint } from './types';

type XY = { x: number; y: number };

export type WaypointDragSnapshot = {
  /** Parent-relative positions of the dragged nodes when the drag started. */
  start: Map<string, XY>;
  /** Parent of every node, to carry a container's move to its descendants. */
  parentOf: Map<string, string | undefined>;
  /** Edges that had waypoints when the drag started. */
  edges: Map<string, { source: string; target: string; waypoints: EdgeWaypoint[] }>;
};

export function createWaypointDragSnapshot(
  nodes: Array<{ id: string; parentId?: string }>,
  edges: Array<{
    id: string;
    source: string;
    target: string;
    data?: { waypoints?: EdgeWaypoint[] };
  }>,
  dragged: Array<{ id: string; position: XY }>,
): WaypointDragSnapshot {
  const withWaypoints = new Map<
    string,
    { source: string; target: string; waypoints: EdgeWaypoint[] }
  >();
  for (const e of edges) {
    const waypoints = e.data?.waypoints;
    if (waypoints?.length)
      withWaypoints.set(e.id, { source: e.source, target: e.target, waypoints });
  }
  return {
    start: new Map(dragged.map((n) => [n.id, { x: n.position.x, y: n.position.y }])),
    parentOf: new Map(nodes.map((n) => [n.id, n.parentId])),
    edges: withWaypoints,
  };
}

/**
 * How far each node has moved on the canvas since the drag started: its own
 * move (if it is being dragged) plus every ancestor's, since child positions
 * are relative to their parent. Nodes that did not move are left out.
 */
export function absoluteDragDeltas(
  snapshot: WaypointDragSnapshot,
  dragged: Array<{ id: string; position: XY }>,
): Map<string, XY> {
  const own = new Map<string, XY>();
  for (const n of dragged) {
    const start = snapshot.start.get(n.id);
    if (start) own.set(n.id, { x: n.position.x - start.x, y: n.position.y - start.y });
  }
  const memo = new Map<string, XY>();
  const resolve = (id: string, seen: Set<string>): XY => {
    const cached = memo.get(id);
    if (cached) return cached;
    const mine = own.get(id) ?? { x: 0, y: 0 };
    const parent = snapshot.parentOf.get(id);
    let total = mine;
    if (parent && !seen.has(parent)) {
      seen.add(parent);
      const up = resolve(parent, seen);
      total = { x: mine.x + up.x, y: mine.y + up.y };
    }
    memo.set(id, total);
    return total;
  };
  const deltas = new Map<string, XY>();
  for (const id of snapshot.parentOf.keys()) {
    const d = resolve(id, new Set([id]));
    if (d.x !== 0 || d.y !== 0) deltas.set(id, d);
  }
  return deltas;
}

/**
 * The waypoints each snapshotted edge should have now: shifted by the shared
 * delta when both ends moved together, otherwise as they were at drag start.
 */
export function waypointsAfterDrag(
  snapshot: WaypointDragSnapshot,
  deltas: Map<string, XY>,
): Map<string, EdgeWaypoint[]> {
  const result = new Map<string, EdgeWaypoint[]>();
  for (const [edgeId, edge] of snapshot.edges) {
    const ds = deltas.get(edge.source);
    const dt = deltas.get(edge.target);
    const together =
      ds && dt && Math.abs(ds.x - dt.x) < 0.01 && Math.abs(ds.y - dt.y) < 0.01 ? ds : null;
    result.set(
      edgeId,
      together
        ? edge.waypoints.map((w) => ({ x: w.x + together.x, y: w.y + together.y }))
        : edge.waypoints,
    );
  }
  return result;
}

export function sameWaypoints(
  a: EdgeWaypoint[] | undefined,
  b: EdgeWaypoint[] | undefined,
): boolean {
  if (a === b) return true;
  if (!a || !b || a.length !== b.length) return false;
  return a.every((w, i) => w.x === b[i].x && w.y === b[i].y);
}
