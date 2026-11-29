// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Edge geometry shared by the editor's edge and the read-only edge (run view,
 * version preview): an end on a moved port starts at the port's compass point
 * on the node's outline, then the path is picked — manual waypoints, routing
 * out of the moved port, or the automatic smart route that edges between
 * ports in their usual places have always taken (unchanged).
 */
import { useCallback } from 'react';
import {
  useReactFlow,
  useStore,
  type InternalNode,
  type Position,
  type ReactFlowState,
} from '@xyflow/react';

import {
  anchorPoint,
  portAnchorOf,
  portName,
  positionDir,
  shapeForNodeType,
  type NodeBox,
} from './portAnchors';
import {
  getAnchoredEdgePath,
  getCachedObstacles,
  getSmartEdgePath,
  getWaypointEdgePath,
  isAnchoredEdgeForward,
  isBackwardEdge,
  type EdgeEnd,
} from './smartEdgeRouting';
import type { EdgeWaypoint, PortAnchor, PortAnchors } from './types';

/** An edge end as drawn; `anchored` is false at a port in its usual place. */
export type ResolvedEnd = EdgeEnd & { anchored: boolean };

/** Half the size of a handle whose bounds React Flow has not measured yet. */
const DEFAULT_HANDLE_RADIUS = 8;

/** A node's measured box in absolute canvas coordinates, once React Flow has measured it. */
export function nodeBoxOf(node: InternalNode | undefined): NodeBox | null {
  if (!node) return null;
  const w = node.measured?.width ?? node.width;
  const h = node.measured?.height ?? node.height;
  if (!w || !h) return null;
  const p = node.internals.positionAbsolute;
  return { x: p.x, y: p.y, w, h };
}

/** Where one of a node's ports sits; a primitive, so selectors stay cheap. */
function usePortAnchor(nodeId: string, port: string): PortAnchor | undefined {
  return useStore(
    useCallback(
      (s: ReactFlowState) =>
        portAnchorOf(s.nodeLookup.get(nodeId)?.data.port_anchors as PortAnchors | undefined, port),
      [nodeId, port],
    ),
  );
}

/**
 * The node itself, only while one of its ports is moved: an edge between
 * ports in their usual places never re-renders when the node changes.
 */
function useInternalNodeIf(id: string, enabled: boolean): InternalNode | undefined {
  return useStore(
    useCallback((s: ReactFlowState) => (enabled ? s.nodeLookup.get(id) : undefined), [id, enabled]),
  );
}

function resolveEnd(
  node: InternalNode | undefined,
  type: 'source' | 'target',
  handleId: string | null | undefined,
  anchor: PortAnchor | undefined,
  handleX: number,
  handleY: number,
  handlePosition: Position,
): ResolvedEnd {
  const box = anchor ? nodeBoxOf(node) : null;
  if (anchor && node && box) {
    const a = anchorPoint(box, shapeForNodeType(node.type, box), anchor);
    // The handle is centred on the outline; the edge meets its rim, as it
    // does a handle in its usual place.
    const bounds = node.internals.handleBounds?.[type]?.find((h) => h.id === (handleId ?? null));
    const r = bounds ? Math.min(bounds.width, bounds.height) / 2 : DEFAULT_HANDLE_RADIUS;
    return {
      x: a.x + a.dir[0] * r,
      y: a.y + a.dir[1] * r,
      dir: a.dir,
      anchored: true,
    };
  }
  // In its usual place, or the node is not measured yet: React Flow's point.
  return {
    x: handleX,
    y: handleY,
    dir: positionDir(handlePosition),
    anchored: false,
  };
}

export function useEdgeRoute(params: {
  source: string;
  target: string;
  sourceHandleId?: string | null;
  targetHandleId?: string | null;
  sourceX: number;
  sourceY: number;
  targetX: number;
  targetY: number;
  sourcePosition: Position;
  targetPosition: Position;
  waypoints: EdgeWaypoint[];
}): {
  edgePath: string;
  labelX: number;
  labelY: number;
  sourceEnd: ResolvedEnd;
  targetEnd: ResolvedEnd;
} {
  const { getNodes } = useReactFlow();
  const sourceAnchor = usePortAnchor(params.source, portName('source', params.sourceHandleId));
  const targetAnchor = usePortAnchor(params.target, portName('target', params.targetHandleId));
  const sourceNode = useInternalNodeIf(params.source, !!sourceAnchor);
  const targetNode = useInternalNodeIf(params.target, !!targetAnchor);
  const sourceEnd = resolveEnd(
    sourceNode,
    'source',
    params.sourceHandleId,
    sourceAnchor,
    params.sourceX,
    params.sourceY,
    params.sourcePosition,
  );
  const targetEnd = resolveEnd(
    targetNode,
    'target',
    params.targetHandleId,
    targetAnchor,
    params.targetX,
    params.targetY,
    params.targetPosition,
  );

  let edgePath: string;
  let labelX: number;
  let labelY: number;
  if (params.waypoints.length > 0) {
    // Manual routing wins over the automatic bezier/obstacle path.
    [edgePath, labelX, labelY] = getWaypointEdgePath({
      sourceX: sourceEnd.x,
      sourceY: sourceEnd.y,
      targetX: targetEnd.x,
      targetY: targetEnd.y,
      waypoints: params.waypoints,
      sourceDir: sourceEnd.anchored ? sourceEnd.dir : undefined,
      targetDir: targetEnd.anchored ? targetEnd.dir : undefined,
    });
  } else if (sourceEnd.anchored || targetEnd.anchored) {
    const obstacles = isAnchoredEdgeForward(sourceEnd, targetEnd)
      ? undefined
      : getCachedObstacles(getNodes());
    [edgePath, labelX, labelY] = getAnchoredEdgePath({
      source: sourceEnd,
      target: targetEnd,
      obstacles,
    });
  } else {
    // Build obstacle rects from ALL nodes for backward edges (including source/target)
    const obstacles = isBackwardEdge(params.sourceX, params.targetX)
      ? getCachedObstacles(getNodes())
      : undefined;
    [edgePath, labelX, labelY] = getSmartEdgePath({
      sourceX: params.sourceX,
      sourceY: params.sourceY,
      sourcePosition: params.sourcePosition,
      targetX: params.targetX,
      targetY: params.targetY,
      targetPosition: params.targetPosition,
      obstacles,
    });
  }

  return { edgePath, labelX, labelY, sourceEnd, targetEnd };
}
