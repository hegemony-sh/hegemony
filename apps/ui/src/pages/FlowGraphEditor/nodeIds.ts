// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { FlowGraphEdge, FlowGraphNode, FlowGraphNodeData, FlowGraphNodeType } from './types';
import { edgeKey } from './types';

const DEFAULT_NODE_ID = 'node';
const DEFAULT_NODE_ID_BY_TYPE: Record<FlowGraphNodeType, string> = {
  start: 'start',
  step: 'step',
  approval: 'approval',
  decision: 'decision',
  pause: 'pause',
  wait_window: 'wait_window',
  terminal: 'terminal',
  fork: 'fork',
  join: 'join',
  group: 'group',
  branch: 'branch',
  loop: 'loop',
  loop_end: 'loop_end',
  set_vars: 'set_vars',
};
const START_NODE_AUTO_ID = 'start_1';
const SIMPLE_TEMPLATE_STEP_ID_PATTERN = /^[A-Za-z_][A-Za-z0-9_]*$/;
const STRUCTURED_STEP_REF_KEYS = new Set([
  'precheck_step_id',
  'postcheck_step_id',
  'artifact_step_id',
]);

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function slugifyNodeId(value: string, fallbackId = DEFAULT_NODE_ID): string {
  const slug = value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .replace(/-{2,}/g, '-');

  if (!slug) {
    return fallbackId;
  }

  if (/^[a-z]/.test(slug)) {
    return slug;
  }

  return `${fallbackId}-${slug}`;
}

export function slugifyStepNodeId(value: string): string {
  return slugifyNodeId(value, DEFAULT_NODE_ID_BY_TYPE.step);
}

export function makeUniqueNodeId(
  baseId: string,
  existingIds: Iterable<string>,
  options?: { excludeId?: string },
): string {
  const taken = new Set<string>();
  for (const id of existingIds) {
    if (!id || id === options?.excludeId) {
      continue;
    }
    taken.add(id);
  }

  if (!taken.has(baseId)) {
    return baseId;
  }

  let suffix = 1;
  while (taken.has(`${baseId}-${suffix}`)) {
    suffix += 1;
  }
  return `${baseId}-${suffix}`;
}

export function createAutoStepNodeId(
  name: string,
  existingIds: Iterable<string>,
  options?: { excludeId?: string },
): string {
  return createAutoNodeIdForType('step', name, existingIds, options);
}

export function isLikelyAutoStepNodeId(nodeId: string, name: string): boolean {
  return isLikelyAutoNodeIdForType(nodeId, 'step', name);
}

export function createAutoNodeId(
  name: string,
  existingIds: Iterable<string>,
  options?: { excludeId?: string; fallbackId?: string },
): string {
  return makeUniqueNodeId(
    slugifyNodeId(name, options?.fallbackId ?? DEFAULT_NODE_ID),
    existingIds,
    {
      excludeId: options?.excludeId,
    },
  );
}

export function isLikelyAutoNodeId(
  nodeId: string,
  name: string,
  options?: { fallbackId?: string },
): boolean {
  const baseId = slugifyNodeId(name, options?.fallbackId ?? DEFAULT_NODE_ID);
  // Semgrep FP: the dynamic segment is escapeRegExp()-escaped.
  return new RegExp(`^${escapeRegExp(baseId)}(?:-\\d+)?$`).test(nodeId); // nosemgrep
}

export function createAutoNodeIdForType(
  nodeType: FlowGraphNodeType,
  name: string,
  existingIds: Iterable<string>,
  options?: { excludeId?: string },
): string {
  if (nodeType === 'start') {
    return makeUniqueNodeId(START_NODE_AUTO_ID, existingIds, options);
  }

  return createAutoNodeId(name, existingIds, {
    excludeId: options?.excludeId,
    fallbackId: DEFAULT_NODE_ID_BY_TYPE[nodeType] ?? DEFAULT_NODE_ID,
  });
}

export function isLikelyAutoNodeIdForType(
  nodeId: string,
  nodeType: FlowGraphNodeType,
  name: string,
): boolean {
  if (nodeType === 'start') {
    return new RegExp(`^${escapeRegExp(START_NODE_AUTO_ID)}(?:-\\d+)?$`).test(nodeId);
  }

  if (nodeType === 'terminal' && /^terminal_(?:success|failure)(?:-\d+)?$/i.test(nodeId)) {
    return true;
  }

  return isLikelyAutoNodeId(nodeId, name, {
    fallbackId: DEFAULT_NODE_ID_BY_TYPE[nodeType] ?? DEFAULT_NODE_ID,
  });
}

function renameTemplateStepRefs(value: string, oldId: string, newId: string): string {
  if (!value.includes('steps')) {
    return value;
  }

  let next = value.replace(
    // Semgrep FP: the dynamic segment is escapeRegExp()-escaped.
    new RegExp(String.raw`steps\s*\[\s*(['"])${escapeRegExp(oldId)}\1\s*\]`, 'g'), // nosemgrep
    `steps['${newId}']`,
  );

  if (SIMPLE_TEMPLATE_STEP_ID_PATTERN.test(oldId)) {
    next = next.replace(
      // Semgrep FP: the dynamic segment is escapeRegExp()-escaped.
      new RegExp( // nosemgrep
        String.raw`\bsteps\.${escapeRegExp(oldId)}(?=(?:\s*(?:\.|\[|\}\}|\||\)|,))|$)`,
        'g',
      ),
      `steps['${newId}']`,
    );
  }

  return next;
}

function renameStructuredStepRefs(
  value: unknown,
  oldId: string,
  newId: string,
  key?: string,
): unknown {
  if (typeof value === 'string') {
    if (key && STRUCTURED_STEP_REF_KEYS.has(key) && value === oldId) {
      return newId;
    }
    return renameTemplateStepRefs(value, oldId, newId);
  }

  if (Array.isArray(value)) {
    if (key === 'mounted_artifacts' || key === 'mounted_step_outputs') {
      return value.map((entry) => (entry === oldId ? newId : entry));
    }

    if (key === 'mount_step_artifacts') {
      return value.map((entry) => {
        if (!entry || typeof entry !== 'object' || Array.isArray(entry)) {
          return entry;
        }
        const mountEntry = entry as Record<string, unknown>;
        return {
          ...mountEntry,
          ...(mountEntry.step === oldId ? { step: newId } : {}),
        };
      });
    }

    return value.map((entry) => renameStructuredStepRefs(entry, oldId, newId));
  }

  if (!value || typeof value !== 'object') {
    return value;
  }

  const record = value as Record<string, unknown>;
  const renamed: Record<string, unknown> = {};
  for (const [recordKey, recordValue] of Object.entries(record)) {
    renamed[recordKey] = renameStructuredStepRefs(recordValue, oldId, newId, recordKey);
  }
  return renamed;
}

export function renameNodeIdInNodes(
  nodes: FlowGraphNode[],
  oldId: string,
  newId: string,
): FlowGraphNode[] {
  if (oldId === newId) {
    return nodes;
  }

  return nodes.map((node) => {
    const data = node.data as Record<string, unknown>;
    const nextData = {
      ...data,
      ...(data.scope_id === oldId ? { scope_id: newId } : {}),
      // Keep a loop_end paired with its renamed loop head.
      ...(data.loop_ref === oldId ? { loop_ref: newId } : {}),
      ...(data.params ? { params: renameStructuredStepRefs(data.params, oldId, newId) } : {}),
      ...(data.config ? { config: renameStructuredStepRefs(data.config, oldId, newId) } : {}),
    } as FlowGraphNodeData;

    return {
      ...node,
      id: node.id === oldId ? newId : node.id,
      parentId: node.parentId === oldId ? newId : node.parentId,
      data: nextData,
    };
  });
}

/**
 * Rewrite a derived edge key (see edgeKey) after a node rename, preserving
 * any '#N' duplicate suffix. Returns the key unchanged when it does not
 * reference the renamed node. Used to keep edge selection stable across
 * renames without walking the edge list.
 */
export function renameNodeIdInEdgeKey(
  key: string | null,
  oldId: string,
  newId: string,
): string | null {
  if (!key || oldId === newId) {
    return key;
  }
  const [base, suffix] = key.split('#', 2);
  const parts = base.split('|').map(decodeURIComponent);
  if (parts.length !== 4) {
    return key;
  }
  const [marker, source, outcome, target] = parts;
  if (source !== oldId && target !== oldId) {
    return key;
  }
  const next = [
    marker,
    source === oldId ? newId : source,
    outcome,
    target === oldId ? newId : target,
  ]
    .map(encodeURIComponent)
    .join('|');
  return suffix ? `${next}#${suffix}` : next;
}

export function renameNodeIdInEdges(
  edges: FlowGraphEdge[],
  oldId: string,
  newId: string,
): FlowGraphEdge[] {
  if (oldId === newId) {
    return edges;
  }

  return edges.map((edge) => {
    if (edge.source !== oldId && edge.target !== oldId) {
      return edge;
    }
    const source = edge.source === oldId ? newId : edge.source;
    const target = edge.target === oldId ? newId : edge.target;
    const data = edge.data as { source_outcome?: string; type?: string } | undefined;
    const isTermination = edge.type === 'termination' || data?.type === 'termination';
    // Edge ids are derived from the API-form quadruple (termination edges
    // render swapped), so a renamed endpoint changes the id too. Keep any
    // '#N' duplicate suffix (legacy duplicate blobs) or renamed duplicates
    // would collapse onto one React key.
    const suffix = edge.id.split('#', 2)[1];
    const nextKey = edgeKey({
      source: isTermination ? target : source,
      source_outcome: data?.source_outcome ?? '',
      target: isTermination ? source : target,
      type: isTermination ? 'termination' : 'execution',
    });
    return {
      ...edge,
      id: suffix ? `${nextKey}#${suffix}` : nextKey,
      source,
      target,
    };
  });
}
