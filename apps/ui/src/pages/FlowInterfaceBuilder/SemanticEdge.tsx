// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SemanticEdge - draws a field-to-field relation on the interface builder
 * canvas.
 *
 * Each relation type gets its own colour and badge so the kind of dependency
 * is readable at a glance; the label carries the delete affordance for that
 * edge.
 */

import { BaseEdge, EdgeLabelRenderer, getBezierPath, type EdgeProps } from '@xyflow/react';
import { Trash2 } from 'lucide-react';
import type { EdgeRelationUI } from './mapping';

const TYPE_COLORS: Record<string, { stroke: string; badge: string; dot: string }> = {
  options_filter: {
    stroke: 'var(--info)',
    dot: 'bg-info',
    badge: 'bg-info/10 text-info border-info/30',
  },
  visible_when: {
    stroke: 'var(--primary)',
    dot: 'bg-primary',
    badge: 'bg-primary/10 text-primary border-primary/30',
  },
  enabled_when: {
    stroke: 'var(--warning)',
    dot: 'bg-warning',
    badge: 'bg-warning/10 text-warning border-warning/30',
  },
  required_when: {
    stroke: 'var(--destructive)',
    dot: 'bg-destructive',
    badge: 'bg-destructive/10 text-destructive border-destructive/30',
  },
};
const DEFAULT_COLOR = {
  stroke: 'var(--muted-foreground)',
  dot: 'bg-muted-foreground',
  badge: 'bg-muted text-muted-foreground border-border',
};

function relLabel(r: EdgeRelationUI): string {
  const base = r.semanticType.replace(/_/g, ' ');
  // options_filter carries the filter key in `value` (no operator) — show it
  // so authors can see which key a cascade feeds without opening the panel.
  if (r.semanticType === 'options_filter') {
    return typeof r.value === 'string' && r.value ? `${base}: ${r.value}` : base;
  }
  if (!r.operator || r.operator === 'truthy') return base;
  return `${base} ${r.operator}${r.value != null ? ' ' + String(r.value) : ''}`;
}

export function SemanticEdge({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  data,
  selected,
}: EdgeProps) {
  const relations = (data?.relations as EdgeRelationUI[]) ?? [];
  const onDeleteFn = data?.onDelete as ((id: string) => void) | undefined;

  const [edgePath, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition,
    targetX,
    targetY,
    targetPosition,
  });

  // Primary color based on first relation type
  const firstType = relations[0]?.semanticType;
  const color = TYPE_COLORS[firstType ?? ''] ?? DEFAULT_COLOR;
  const markerId = `arrow-${id}`;
  // Delete only appears once the edge is clicked (selected) — hovering must not
  // shift the labels, so the button is absolutely positioned beside the pills.
  const showDelete = selected && onDeleteFn;

  return (
    <>
      <defs>
        <marker
          id={markerId}
          markerWidth="8"
          markerHeight="8"
          refX="7"
          refY="3"
          orient="auto"
          markerUnits="strokeWidth"
        >
          <path d="M0,0 L0,6 L8,3 z" fill={color.stroke} />
        </marker>
      </defs>

      {/* Wide transparent hit area */}
      <path d={edgePath} fill="none" stroke="transparent" strokeWidth={16} />

      <BaseEdge
        id={id}
        path={edgePath}
        markerEnd={`url(#${markerId})`}
        style={{ stroke: color.stroke, strokeWidth: selected ? 2.5 : 1.75 }}
      />

      <EdgeLabelRenderer>
        <div
          style={{
            position: 'absolute',
            transform: `translate(-50%, -50%) translate(${labelX}px,${labelY}px)`,
            pointerEvents: 'all',
            zIndex: 10000,
          }}
          className="relative flex flex-col items-center gap-0.5 nodrag nopan"
        >
          {/* One pill per relation */}
          {relations.map((rel, i) => {
            const c = TYPE_COLORS[rel.semanticType] ?? DEFAULT_COLOR;
            return (
              <div key={i} className="flex items-center gap-1">
                <span className={`h-1.5 w-1.5 rounded-full shrink-0 ${c.dot}`} />
                <span
                  className={`px-1.5 py-0.5 rounded text-[11px] font-medium border whitespace-nowrap ${c.badge} ${selected ? 'ring-1' : ''}`}
                >
                  {relLabel(rel)}
                </span>
              </div>
            );
          })}

          {/* Delete whole edge — absolutely positioned so it never reflows the
              pills above it. Appears to the right of the label when selected. */}
          {showDelete && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onDeleteFn(id);
              }}
              className="absolute left-full top-1/2 ml-1.5 -translate-y-1/2 flex items-center justify-center h-5 w-5 rounded-full bg-destructive text-destructive-foreground hover:bg-destructive/80 shadow-sm"
              title="Delete connection"
              aria-label="Delete connection"
            >
              <Trash2 className="h-3 w-3" />
            </button>
          )}
        </div>
      </EdgeLabelRenderer>
    </>
  );
}
