// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Edge, Node } from '@xyflow/react';
import type {
  EdgeRelation,
  InterfaceEdge,
  InterfaceGraph,
  InterfaceNode,
} from '../../api/contract';
import { NOTE_DEFAULT_HEIGHT, NOTE_DEFAULT_WIDTH } from './NoteNode';

// ── Public edge data type (stored in React Flow edge.data) ────────────────────
export interface EdgeRelationUI {
  semanticType: string;
  operator?: string;
  value?: unknown;
}

// ── API → React Flow ──────────────────────────────────────────────────────────

// Resizable kinds get a size before their first resize; fields size themselves.
const DEFAULT_WIDTH_BY_KIND: Partial<Record<InterfaceNode['kind'], number>> = {
  section: 480,
  note: NOTE_DEFAULT_WIDTH,
};
const DEFAULT_HEIGHT_BY_KIND: Partial<Record<InterfaceNode['kind'], number>> = {
  section: 220,
  note: NOTE_DEFAULT_HEIGHT,
};

export function apiGraphToReactFlow(graph: InterfaceGraph): {
  nodes: Node[];
  edges: Edge[];
} {
  // Sections must come BEFORE their children so React Flow renders parents
  // first. Use a stable partition (sections rank 0, others rank 1) — a one-arg
  // comparator that ignores `b` is not antisymmetric and orders unpredictably.
  const rank = (n: InterfaceNode) => (n.kind === 'section' ? 0 : 1);
  const sorted = [...(graph.nodes ?? [])].sort((a, b) => rank(a) - rank(b));

  const nodes: Node[] = sorted.map((n) => ({
    id: n.id,
    type: n.kind,
    position: { x: n.position_x ?? 0, y: n.position_y ?? 0 },
    parentId: n.parent_id ?? undefined,
    width: n.width ?? DEFAULT_WIDTH_BY_KIND[n.kind],
    height: n.height ?? DEFAULT_HEIGHT_BY_KIND[n.kind],
    data: n.data ?? {},
  }));

  const edges: Edge[] = (graph.edges ?? []).map((e) => {
    const relations: EdgeRelationUI[] = (e.relations ?? []).map((r) => ({
      semanticType: r.semantic_type,
      operator: r.operator ?? undefined,
      value: r.value ?? undefined,
    }));

    return {
      id: e.id,
      source: e.source,
      target: e.target,
      type: 'semanticEdge',
      data: { relations },
    };
  });

  return { nodes, edges };
}

// ── React Flow → API ──────────────────────────────────────────────────────────

export function reactFlowToApiGraph(rfNodes: Node[], rfEdges: Edge[]): InterfaceGraph {
  const nodes: InterfaceNode[] = rfNodes.map((n) => ({
    id: n.id,
    kind: n.type as InterfaceNode['kind'],
    position_x: n.position.x,
    position_y: n.position.y,
    parent_id: n.parentId ?? null,
    width: n.measured?.width ?? n.width ?? null,
    height: n.measured?.height ?? n.height ?? null,
    data: {
      required: false,
      collapsible: false,
      ...(n.data as Record<string, unknown>),
    } as InterfaceNode['data'],
  }));

  const edges: InterfaceEdge[] = rfEdges.map((e) => {
    const relationsUI = (e.data?.relations as EdgeRelationUI[]) ?? [];
    const apiRelations: EdgeRelation[] = relationsUI.map((r) => ({
      semantic_type: r.semanticType as EdgeRelation['semantic_type'],
      operator: (r.operator as EdgeRelation['operator']) ?? null,
      value: r.value ?? null,
    }));
    return {
      id: e.id,
      source: e.source,
      target: e.target,
      relations: apiRelations,
      // Legacy field omitted — backend reads from relations[]
    };
  });

  // Viewport is not persisted — the canvas auto-fits (fitView) on load.
  return { nodes, edges };
}
