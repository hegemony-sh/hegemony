// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { Position } from '@xyflow/react';

import { test, expect } from './fixtures/base';
import {
  START_NODE_ID,
  TERMINAL_SUCCESS_ID,
  apiToReactFlow,
  edgeKey,
  getBlockingOutgoingEdgeForConnection,
  reactFlowToApi,
} from '../src/pages/FlowGraphEditor/mapping';
import { isMonitorHandler } from '../src/lib/stepHandlers';
import { renameNodeIdInEdges } from '../src/pages/FlowGraphEditor/nodeIds';
import { getSmartEdgePath } from '../src/pages/FlowGraphEditor/smartEdgeRouting';
import type { FlowGraphDefinition, FlowGraphEdge } from '../src/pages/FlowGraphEditor/types';

function buildTerminationGraph(): FlowGraphDefinition {
  return {
    nodes: [
      {
        id: 'start_1',
        type: 'start',
        name: 'Start',
        position_x: 40,
        position_y: 240,
      },
      {
        id: 'monitor1',
        type: 'step',
        name: 'Monitor A',
        tags: { phase: 'VERIFY', kind: 'CHECK' },
        handler: 'monitor.connectivity',
        params: { schedule_mode: 'until_join' },
        position_x: 240,
        position_y: 120,
      },
      {
        id: 'join1',
        type: 'join',
        name: 'Join All',
        join_mode: 'all',
        failure_policy: 'propagate',
        cancel_policy: 'wait',
        position_x: 560,
        position_y: 220,
      },
    ],
    edges: [
      {
        source: 'monitor1',
        source_outcome: 'joined',
        target: 'join1',
        type: 'termination',
      },
    ],
  };
}

function buildNewFlowGraph(): FlowGraphDefinition {
  return {
    nodes: [
      {
        id: START_NODE_ID,
        type: 'start',
        name: 'Start',
        position_x: 100,
        position_y: 200,
      },
      {
        id: TERMINAL_SUCCESS_ID,
        type: 'terminal',
        name: 'Success',
        terminal_status: 'success',
        position_x: 640,
        position_y: 120,
      },
      {
        id: 'step_1',
        type: 'step',
        name: 'Deploy',
        tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
        handler: 'automation.deploy',
        position_x: 320,
        position_y: 200,
      },
    ],
    edges: [],
  };
}

test.describe('@smoke Termination edge regression', () => {
  test('recognizes the canonical monitor handler namespace', () => {
    expect(isMonitorHandler('monitor.connectivity')).toBe(true);
    expect(isMonitorHandler('probe.connectivity')).toBe(false);
  });

  test('a wired start handle blocks a second outgoing edge', () => {
    const reactFlowGraph = apiToReactFlow(buildNewFlowGraph());

    // A brand-new flow seeds no edges, so the first connection is unblocked.
    // Only the source and its handle decide; the target does not matter.
    expect(
      getBlockingOutgoingEdgeForConnection(reactFlowGraph.edges, {
        source: START_NODE_ID,
        sourceHandle: 'start',
      }),
    ).toBeUndefined();

    const wiredKey = edgeKey({
      source: START_NODE_ID,
      source_outcome: 'start',
      target: 'step_1',
      type: 'execution',
    });
    const wired: FlowGraphEdge = {
      id: wiredKey,
      source: START_NODE_ID,
      target: 'step_1',
      sourceHandle: 'start',
      data: {
        source_outcome: 'start',
        type: 'execution',
      },
      animated: true,
    };

    expect(
      getBlockingOutgoingEdgeForConnection([...reactFlowGraph.edges, wired], {
        source: START_NODE_ID,
        sourceHandle: 'start',
      }),
    ).toMatchObject({ id: wiredKey });
  });

  test('termination edges round-trip through editor mapping', () => {
    const apiGraph = buildTerminationGraph();

    const reactFlowGraph = apiToReactFlow(apiGraph);
    const terminationEdge = reactFlowGraph.edges[0];

    expect(terminationEdge).toMatchObject({
      // Derived key from the API-form quadruple, stable across the visual swap.
      id: edgeKey({
        source: 'monitor1',
        source_outcome: 'joined',
        target: 'join1',
        type: 'termination',
      }),
      source: 'join1',
      target: 'monitor1',
      sourceHandle: 'termination',
      targetHandle: 'termination',
      type: 'termination',
      data: {
        source_outcome: 'joined',
        type: 'termination',
      },
    });

    const roundTripped = reactFlowToApi(reactFlowGraph.nodes, reactFlowGraph.edges);

    expect(roundTripped.edges).toEqual([
      expect.objectContaining({
        source: 'monitor1',
        target: 'join1',
        source_outcome: 'joined',
        type: 'termination',
      }),
    ]);
    // Edges are persisted without ids — identity is the quadruple.
    expect(roundTripped.edges[0]).not.toHaveProperty('id');
  });

  test('duplicate legacy edges keep unique ids across node renames', () => {
    // Legacy blobs may carry exact-duplicate edges; apiToReactFlow suffixes
    // repeat keys with #N. Renaming an endpoint recomputes the derived key
    // and must keep the suffix, or both edges collapse onto one React key.
    const apiGraph: FlowGraphDefinition = {
      nodes: [
        { id: 'a', type: 'step', name: 'A', position_x: 0, position_y: 0 },
        { id: 'b', type: 'step', name: 'B', position_x: 300, position_y: 0 },
        { id: 'join1', type: 'join', name: 'Join', position_x: 600, position_y: 0 },
      ],
      edges: [
        { source: 'a', source_outcome: 'success', target: 'b' },
        { source: 'a', source_outcome: 'success', target: 'b' },
        { source: 'a', source_outcome: 'joined', target: 'join1', type: 'termination' },
        { source: 'a', source_outcome: 'joined', target: 'join1', type: 'termination' },
      ],
    };

    const { edges } = apiToReactFlow(apiGraph);
    expect(new Set(edges.map((e) => e.id)).size).toBe(4);
    expect(edges[1].id).toBe(`${edges[0].id}#2`);
    expect(edges[3].id).toBe(`${edges[2].id}#2`);

    const renamed = renameNodeIdInEdges(edges, 'a', 'renamed');
    const renamedIds = renamed.map((e) => e.id);
    expect(new Set(renamedIds).size).toBe(4);
    expect(renamedIds[1]).toBe(`${renamedIds[0]}#2`);
    expect(renamedIds[3]).toBe(`${renamedIds[2]}#2`);
    expect(renamedIds[0]).toBe(
      edgeKey({ source: 'renamed', source_outcome: 'success', target: 'b' }),
    );
    expect(renamedIds[2]).toBe(
      edgeKey({
        source: 'renamed',
        source_outcome: 'joined',
        target: 'join1',
        type: 'termination',
      }),
    );
  });

  test('backward termination routing respects handle directions', () => {
    const [path] = getSmartEdgePath({
      sourceX: 560,
      sourceY: 220,
      targetX: 240,
      targetY: 120,
      sourcePosition: Position.Bottom,
      targetPosition: Position.Right,
      obstacles: [],
    });

    expect(path.startsWith('M 560,220')).toBe(true);
    expect(path).toContain('560,255');
    expect(path).toContain('275,120');

    // Regression guard: the old implementation assumed every backward edge
    // still stubbed left-to-right, which produced arrows that looked reversed.
    expect(path).not.toContain('595,220');
    expect(path).not.toContain('205,120');
  });
});
