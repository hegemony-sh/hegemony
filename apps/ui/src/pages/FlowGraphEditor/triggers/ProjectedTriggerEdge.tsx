// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Presentational edge for projected trigger nodes. Pure rendering: no
 * selection, no deletion, no waypoints — pointer events are disabled so it
 * can never interact with the editor's edge machinery.
 */
import { getBezierPath, type EdgeProps } from '@xyflow/react';

export function ProjectedTriggerEdge({
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  style,
  markerEnd,
}: EdgeProps) {
  const [path] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition,
    targetX,
    targetY,
    targetPosition,
  });

  return (
    <path d={path} fill="none" style={{ ...style, pointerEvents: 'none' }} markerEnd={markerEnd} />
  );
}
