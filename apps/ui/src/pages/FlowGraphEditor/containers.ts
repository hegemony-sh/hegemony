// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { XYPosition } from '@xyflow/react';
import type { FlowGraphNode } from './types';

/** Attach to the smallest enclosing frame without changing canvas position. */
export function reparentToContainer(
  node: FlowGraphNode,
  nodes: FlowGraphNode[],
  dropPoint?: XYPosition,
): FlowGraphNode {
  if (node.data.type === 'start') return node;
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const absolutePosition = (n: FlowGraphNode): XYPosition => {
    const position = { ...n.position };
    const seen = new Set([n.id]);
    let parentId = n.parentId;
    while (parentId && !seen.has(parentId)) {
      seen.add(parentId);
      const parent = byId.get(parentId);
      if (!parent) break;
      position.x += parent.position.x;
      position.y += parent.position.y;
      parentId = parent.parentId;
    }
    return position;
  };
  const absolute = absolutePosition(node);
  // Palette nodes have not been measured yet: use the pointer's canvas
  // position. Existing nodes use their measured centre when moving frames.
  const point = dropPoint ?? {
    x: absolute.x + (node.measured?.width ?? node.width ?? 160) / 2,
    y: absolute.y + (node.measured?.height ?? node.height ?? 40) / 2,
  };
  let parent: FlowGraphNode | undefined;
  let bestArea = Infinity;
  for (const candidate of nodes) {
    if (candidate.data.type !== 'group' && candidate.data.type !== 'loop') continue;
    // A frame cannot become its own descendant. Also reject malformed cycles.
    const seen = new Set([node.id]);
    let ancestor: FlowGraphNode | undefined = candidate;
    while (ancestor && !seen.has(ancestor.id)) {
      seen.add(ancestor.id);
      ancestor = ancestor.parentId ? byId.get(ancestor.parentId) : undefined;
    }
    if (ancestor) continue;
    const origin = absolutePosition(candidate);
    const width =
      candidate.measured?.width ??
      candidate.width ??
      (typeof candidate.style?.width === 'number' ? candidate.style.width : 380);
    const height =
      candidate.measured?.height ??
      candidate.height ??
      (typeof candidate.style?.height === 'number' ? candidate.style.height : 240);
    if (
      point.x >= origin.x &&
      point.x <= origin.x + width &&
      point.y >= origin.y &&
      point.y <= origin.y + height &&
      width * height < bestArea
    ) {
      parent = candidate;
      bestArea = width * height;
    }
  }
  if (parent?.id === node.parentId) return node;
  const origin = parent ? absolutePosition(parent) : { x: 0, y: 0 };
  return {
    ...node,
    parentId: parent?.id,
    position: { x: absolute.x - origin.x, y: absolute.y - origin.y },
    extent: undefined,
  };
}
