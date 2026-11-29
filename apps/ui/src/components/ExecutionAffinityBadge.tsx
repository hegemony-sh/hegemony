// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { Badge } from '@/components/ui/badge';
import type { ExecutionAffinity } from '@/api/contract';

interface ExecutionAffinityBadgeProps {
  affinity: ExecutionAffinity;
  worker?: string;
  /** When true, the badge represents a node-level override of the flow default. */
  override?: boolean;
}

/**
 * Renders a badge describing how a flow (or an overriding step) is pinned to
 * workers:
 * - Distributed (slate/secondary): steps run on any worker.
 * - Shared worker (indigo/default): all steps share one worker + /shared workspace.
 * - Worker:<name> (amber/warning): pinned to a specific worker.
 */
export function ExecutionAffinityBadge({
  affinity,
  worker,
  override = false,
}: ExecutionAffinityBadgeProps) {
  const prefix = override ? 'Override: ' : '';
  const rawAffinity = String(affinity);

  if (rawAffinity === 'explicit') {
    return (
      <Badge variant="warning" title="Pinned to a specific worker">
        {prefix}
        Worker: {worker || 'unset'}
      </Badge>
    );
  }

  if (rawAffinity === 'shared') {
    return (
      <Badge variant="default" title="All steps share one worker and a /shared workspace">
        {prefix}
        Shared worker
      </Badge>
    );
  }

  if (rawAffinity !== 'distributed') {
    return (
      <Badge variant="warning" title={`Unknown execution affinity: ${rawAffinity}`}>
        {prefix}
        Unknown affinity
      </Badge>
    );
  }

  return (
    <Badge variant="secondary" title="Steps run on any available worker">
      {prefix}
      Distributed
    </Badge>
  );
}
