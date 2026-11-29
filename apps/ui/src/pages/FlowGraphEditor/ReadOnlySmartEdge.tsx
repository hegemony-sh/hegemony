// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Read-only edge renderer shared by the run view and the version preview.
 *
 * Honors user-placed waypoints (data.waypoints) and moved ports (the nodes'
 * port_anchors) exactly like the editor's DeletableEdge; other edges fall back
 * to the automatic smart routing (bezier forward, obstacle-avoiding backward).
 * Labels (branch-case routing text) render at the path midpoint. No
 * interaction.
 */
import { EdgeLabelRenderer, type EdgeProps } from '@xyflow/react';

import { EdgeLabel } from './EdgeLabel';
import { shownEdgeLabel } from './edgeLabels';
import type { FlowGraphEdgeData } from './types';
import { useEdgeRoute } from './useEdgeRoute';

export function ReadOnlySmartEdge({
  id,
  source,
  target,
  sourceHandleId,
  targetHandleId,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  style,
  markerEnd,
  data,
  label,
}: EdgeProps) {
  const edgeData = data as Partial<FlowGraphEdgeData> | undefined;
  // Stored label, else the branch/decision default ("" hides the default).
  const shownText = shownEdgeLabel(
    typeof label === 'string' ? label : undefined,
    edgeData?.default_label,
  );
  const { edgePath, labelX, labelY } = useEdgeRoute({
    source,
    target,
    sourceHandleId,
    targetHandleId,
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
    waypoints: edgeData?.waypoints ?? [],
  });

  return (
    <>
      <path
        id={id}
        style={style}
        className="react-flow__edge-path"
        d={edgePath}
        markerEnd={markerEnd}
      />
      {shownText && (
        <EdgeLabelRenderer>
          <EdgeLabel
            edgeId={id}
            text={shownText}
            x={labelX}
            y={labelY}
            offset={edgeData?.label_offset}
            zIndex={style?.zIndex}
          />
        </EdgeLabelRenderer>
      )}
    </>
  );
}
