// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * useGraphReady – hides the graph (visibility:hidden) until ReactFlow has
 * measured every node and obstacle-avoiding edges have been recalculated.
 *
 * Two usage modes:
 *  • With a `resetKey` (FlowGraphEditor) – re-hides whenever the key changes
 *    (e.g. flow version switch), then reveals after a fresh measurement cycle.
 *  • Without a `resetKey` (RunGraphTab) – hides only on initial mount;
 *    subsequent node-data changes (SSE status updates) never re-hide.
 */
import { useState, useEffect, useRef } from 'react';
import { useNodesInitialized } from '@xyflow/react';
import type { Edge } from '@xyflow/react';

export function useGraphReady<E extends Edge = Edge>(
  setEdges: (updater: (edges: E[]) => E[]) => void,
  opts: { resetKey?: unknown; canReveal?: boolean } = {},
): boolean {
  const { resetKey, canReveal = true } = opts;
  const nodesInitialized = useNodesInitialized();
  const [ready, setReady] = useState(false);
  const awaiting = useRef(true);

  // Re-hide when resetKey changes (version switch, etc.)
  useEffect(() => {
    awaiting.current = true;
    setReady(false);
  }, [resetKey]);

  // Reveal once nodes are measured and we're still awaiting
  useEffect(() => {
    if (!nodesInitialized || !canReveal) return;
    if (awaiting.current) {
      awaiting.current = false;
      // Nudge edges so custom edge components recalculate obstacle-avoiding paths
      setEdges((eds) => eds.map((e) => ({ ...e })));
      setReady(true);
    }
  }, [nodesInitialized, setEdges, canReveal]);

  return ready;
}
