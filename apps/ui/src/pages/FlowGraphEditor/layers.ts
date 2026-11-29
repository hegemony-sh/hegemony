// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Edge, Node } from '@xyflow/react';
import { orderParentsFirst } from './nodeOrder';

/** Use with React Flow's manual z-index mode so selection cannot lift a frame
 * or note over the graph. Reserve enough levels for every nested container,
 * then put all notes above frames, edges above notes, and nodes above edges.
 */
export function layerFlowGraph<N extends Node, E extends Edge>(nodes: N[], edges: E[]) {
  const depths = new Map<string, number>();
  const ordered = orderParentsFirst(nodes).map((node) => {
    const depth = node.parentId ? (depths.get(node.parentId) ?? -1) + 1 : 0;
    depths.set(node.id, depth);
    const type = node.data.type;
    const zIndex =
      type === 'group' || type === 'loop'
        ? depth
        : type === 'annotation'
          ? nodes.length
          : nodes.length + 2;
    return { ...node, zIndex };
  });
  return {
    nodes: ordered,
    edges: edges.map((edge) => ({
      ...edge,
      zIndex: nodes.length + 1,
      // EdgeProps omits zIndex; pass it through style for portalled labels
      // and editing controls, which must share the path's layer.
      style: { ...edge.style, zIndex: nodes.length + 1 },
    })),
  };
}
