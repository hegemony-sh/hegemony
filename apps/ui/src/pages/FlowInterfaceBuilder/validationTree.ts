// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Pure tree operations for the AND/OR/NOT validation group editor.
 *
 * The tree is a {@link ValidationGroup} root whose `children` are either leaf
 * {@link ValidationRule}s or nested groups. All operations are immutable and
 * keyed by node `id`. Depth is 1-based (root = depth 1) and capped at
 * {@link MAX_GROUP_DEPTH}, matching the authoritative backend validator.
 */

import {
  MAX_GROUP_DEPTH,
  isGroup,
  newValidationId,
  type ValidationCombinator,
  type ValidationGroup,
  type ValidationNode,
  type ValidationRule,
} from './validation';

/** Build an empty group with a fresh id. */
export function emptyGroup(combinator: ValidationCombinator = 'AND'): ValidationGroup {
  return { id: newValidationId('g'), combinator, children: [] };
}

/** Build a new leaf rule with a fresh id for the given operator. */
export function newRule(op: string): ValidationRule {
  return { id: newValidationId('v'), op, operand: { kind: 'value', value: '' } };
}

/** Find the parent group id of a node (null when it is the root). */
export function findParentId(root: ValidationGroup, id: string): string | null {
  const walk = (group: ValidationGroup): string | null => {
    for (const child of group.children) {
      if (child.id === id) return group.id;
      if (isGroup(child)) {
        const found = walk(child);
        if (found) return found;
      }
    }
    return null;
  };
  return walk(root);
}

/** Locate a node anywhere in the tree by id. */
export function getNode(root: ValidationGroup, id: string): ValidationNode | null {
  if (root.id === id) return root;
  for (const child of root.children) {
    if (child.id === id) return child;
    if (isGroup(child)) {
      const found = getNode(child, id);
      if (found) return found;
    }
  }
  return null;
}

/** Depth of a group (root = 1, its child groups = 2, …). Returns 0 if not found. */
export function groupDepth(root: ValidationGroup, id: string): number {
  const walk = (group: ValidationGroup, depth: number): number => {
    if (group.id === id) return depth;
    for (const child of group.children) {
      if (isGroup(child)) {
        const found = walk(child, depth + 1);
        if (found) return found;
      }
    }
    return 0;
  };
  return walk(root, 1);
}

/** Number of group levels contained in a node (leaf rule = 0, leaf group = 1, …). */
export function groupHeight(node: ValidationNode): number {
  if (!isGroup(node)) return 0;
  let max = 0;
  for (const child of node.children) {
    if (isGroup(child)) max = Math.max(max, groupHeight(child));
  }
  return 1 + max;
}

/** True when `maybeDescendantId` lives somewhere under the node `ancestorId`. */
export function isDescendant(
  root: ValidationGroup,
  ancestorId: string,
  maybeDescendantId: string,
): boolean {
  const ancestor = getNode(root, ancestorId);
  if (!ancestor || !isGroup(ancestor)) return false;
  return getNode(ancestor, maybeDescendantId) != null && ancestorId !== maybeDescendantId;
}

/** Immutably replace a node by id using an updater. */
export function updateNode(
  root: ValidationGroup,
  id: string,
  updater: (node: ValidationNode) => ValidationNode,
): ValidationGroup {
  const mapChildren = (group: ValidationGroup): ValidationGroup => ({
    ...group,
    children: group.children.map((child) => {
      if (child.id === id) return updater(child);
      if (isGroup(child)) return mapChildren(child);
      return child;
    }),
  });
  if (root.id === id) return updater(root) as ValidationGroup;
  return mapChildren(root);
}

/** Immutably remove a node by id, returning the new root and the removed node. */
export function removeNode(
  root: ValidationGroup,
  id: string,
): { root: ValidationGroup; removed: ValidationNode | null } {
  let removed: ValidationNode | null = null;
  const strip = (group: ValidationGroup): ValidationGroup => ({
    ...group,
    children: group.children
      .filter((child) => {
        if (child.id === id) {
          removed = child;
          return false;
        }
        return true;
      })
      .map((child) => (isGroup(child) ? strip(child) : child)),
  });
  return { root: strip(root), removed };
}

/** Immutably insert a node into a parent group at an index (defaults to append). */
export function insertChild(
  root: ValidationGroup,
  parentId: string,
  node: ValidationNode,
  index?: number,
): ValidationGroup {
  return updateNode(root, parentId, (group) => {
    if (!isGroup(group)) return group;
    const children = [...group.children];
    const at = index == null || index < 0 || index > children.length ? children.length : index;
    children.splice(at, 0, node);
    return { ...group, children };
  }) as ValidationGroup;
}

/** Deep-clone a node, assigning fresh ids throughout. */
export function cloneWithNewIds(node: ValidationNode): ValidationNode {
  if (isGroup(node)) {
    return { ...node, id: newValidationId('g'), children: node.children.map(cloneWithNewIds) };
  }
  return { ...node, id: newValidationId('v') };
}

/** Duplicate a node, inserting the clone immediately after the original. */
export function duplicateNode(root: ValidationGroup, id: string): ValidationGroup {
  const parentId = findParentId(root, id);
  if (!parentId) return root; // root cannot be duplicated
  const node = getNode(root, id);
  if (!node) return root;
  const clone = cloneWithNewIds(node);
  return updateNode(root, parentId, (group) => {
    if (!isGroup(group)) return group;
    const idx = group.children.findIndex((c) => c.id === id);
    const children = [...group.children];
    children.splice(idx + 1, 0, clone);
    return { ...group, children };
  }) as ValidationGroup;
}

/**
 * True when moving `activeId` into `targetParentId` keeps the tree within the
 * depth cap and does not create a cycle. Rules have no depth constraint.
 */
export function canMoveInto(
  root: ValidationGroup,
  activeId: string,
  targetParentId: string,
): boolean {
  if (activeId === targetParentId) return false;
  if (isDescendant(root, activeId, targetParentId)) return false;
  const node = getNode(root, activeId);
  if (!node) return false;
  // The target must be an existing group (getNode includes the root); otherwise
  // a move would remove the node and fail to reinsert it (data loss).
  const target = getNode(root, targetParentId);
  if (!target || !isGroup(target)) return false;
  if (!isGroup(node)) return true;
  const targetDepth = groupDepth(root, targetParentId);
  // The active group sits at targetDepth + 1; its deepest descendant group at
  // targetDepth + groupHeight(active). That must stay within the cap.
  return targetDepth + groupHeight(node) <= MAX_GROUP_DEPTH;
}

/** Move a node to a new parent at a given index, if the move is allowed. */
export function moveNode(
  root: ValidationGroup,
  activeId: string,
  targetParentId: string,
  index?: number,
): ValidationGroup {
  if (!canMoveInto(root, activeId, targetParentId)) return root;
  const { root: stripped, removed } = removeNode(root, activeId);
  if (!removed) return root;
  return insertChild(stripped, targetParentId, removed, index);
}

/** True when a group may accept a new nested sub-group (depth cap). */
export function canAddGroup(root: ValidationGroup, groupId: string): boolean {
  return groupDepth(root, groupId) < MAX_GROUP_DEPTH;
}
