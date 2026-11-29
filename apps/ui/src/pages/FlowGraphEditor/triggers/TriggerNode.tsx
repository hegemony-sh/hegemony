// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Projected trigger node — the canvas card for one way a flow gets started.
 *
 * Render-time-only (never in React Flow state): no toolbar, no callbacks in
 * data, not draggable/connectable/deletable. Selection styling is drawn here
 * from the `selected` prop because React Flow's selection lifecycle cannot
 * track nodes that are absent from state.
 *
 * Colors are theme-aware throughout: the card tints its own backdrop with an
 * alpha accent rather than painting a fixed light surface, so a highlighted
 * card keeps foreground text readable in both themes.
 */
import { memo } from 'react';
import { Handle, Position, type Node, type NodeProps as RFNodeProps } from '@xyflow/react';
import { CalendarClock, GitBranch, MousePointerClick, MoreHorizontal, Webhook } from 'lucide-react';
import type { TriggerKind, TriggerNodeData } from './projection';

type TriggerFlowNode = Node<TriggerNodeData, 'triggerNode'>;

const KIND_ICONS: Record<TriggerKind, typeof CalendarClock> = {
  manual: MousePointerClick,
  schedule: CalendarClock,
  webhook: Webhook,
  subflow: GitBranch,
  overflow: MoreHorizontal,
};

function Chip({ tone, children }: { tone: 'amber' | 'muted' | 'indigo'; children: string }) {
  const toneClasses =
    tone === 'amber'
      ? 'bg-amber-500/15 text-amber-700 dark:text-amber-400'
      : tone === 'indigo'
        ? 'bg-indigo-500/15 text-indigo-700 dark:text-indigo-300'
        : 'bg-muted text-muted-foreground';
  return (
    <span className={`shrink-0 rounded px-1 py-0.5 text-[10px] font-medium ${toneClasses}`}>
      {children}
    </span>
  );
}

export const TriggerNode = memo(function TriggerNode({
  data,
  selected,
}: RFNodeProps<TriggerFlowNode>) {
  const Icon = KIND_ICONS[data.kind];
  const inactive = !data.active;
  const isActual = !!data.actual;

  const borderClasses = isActual
    ? `border-solid ${selected ? 'border-indigo-600 ring-2 ring-indigo-500/40' : 'border-indigo-500 ring-1 ring-indigo-500/20'}`
    : selected
      ? 'border-dashed border-indigo-500 ring-2 ring-indigo-500/30'
      : inactive || data.dimmed
        ? 'border-dashed border-muted-foreground/30'
        : 'border-dashed border-indigo-400/60';

  // Version is the least urgent fact on the card, so it rides the sub row and
  // leaves the title row's width to the name.
  const subParts = [data.sublabel, data.versionLabel].filter(Boolean) as string[];
  // A parent flow calling from several steps shows only their count on the
  // card; hovering names them.
  const subTitle =
    data.callerSteps && data.callerSteps.length > 1
      ? data.callerSteps.map((step) => step.name).join('\n')
      : subParts.join(' · ');

  return (
    // Fixed w-64 h-16 mirrors TRIGGER_NODE_WIDTH/HEIGHT declared on the
    // projected node objects — keep the two in sync. `relative` anchors the
    // handle to the card rather than to whatever React Flow wraps it in.
    <div
      className={[
        'relative flex h-16 w-64 items-center gap-2 rounded-lg border-2 px-3 transition-colors',
        isActual ? 'bg-indigo-500/10' : inactive ? 'bg-muted/60' : 'bg-background',
        data.dimmed && !isActual ? 'opacity-75' : '',
        borderClasses,
      ].join(' ')}
    >
      <Icon
        className={`h-4 w-4 shrink-0 ${
          isActual
            ? 'text-indigo-600 dark:text-indigo-300'
            : inactive
              ? 'text-muted-foreground'
              : 'text-indigo-500 dark:text-indigo-400'
        }`}
      />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5">
          <span
            title={data.label}
            className={`truncate text-sm font-medium ${
              inactive && !isActual ? 'text-muted-foreground' : 'text-foreground'
            }`}
          >
            {data.label}
          </span>
          {isActual && <Chip tone="indigo">This run</Chip>}
          {data.missing && <Chip tone="muted">Deleted</Chip>}
          {inactive && !data.missing && <Chip tone="amber">{data.inactiveLabel ?? 'Paused'}</Chip>}
          {data.shared && <Chip tone="muted">Shared</Chip>}
        </div>
        {subParts.length > 0 && (
          <div className="truncate text-[11px] text-muted-foreground" title={subTitle}>
            {subParts.join(' · ')}
          </div>
        )}
      </div>

      {/* Anchor for the dashed edge into the start node. Invisible: it is
          decoration, never user-connectable, and a stray dot inside the card
          reads as a broken control. */}
      <Handle
        type="source"
        position={Position.Right}
        id="trigger"
        isConnectable={false}
        className="pointer-events-none! h-1! w-1! min-h-0! min-w-0! border-0! opacity-0!"
      />
    </div>
  );
});
