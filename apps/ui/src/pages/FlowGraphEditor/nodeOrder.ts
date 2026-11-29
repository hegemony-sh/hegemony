// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * React Flow resolves parent-relative positions in array order. Visit each
 * ancestor before its children, including when a new container was appended
 * after an existing node. Keep the node objects and stored coordinates intact.
 */
export function orderParentsFirst<T extends { id: string; parentId?: string }>(nodes: T[]): T[] {
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const visited = new Set<string>();
  const ordered: T[] = [];
  const visit = (node: T) => {
    if (visited.has(node.id)) return;
    // Mark before walking ancestors so malformed saved cycles cannot recurse
    // forever. Missing parents are left for React Flow's normal diagnostics.
    visited.add(node.id);
    const parent = node.parentId ? byId.get(node.parentId) : undefined;
    if (parent) visit(parent);
    ordered.push(node);
  };
  nodes.forEach(visit);
  return ordered;
}
