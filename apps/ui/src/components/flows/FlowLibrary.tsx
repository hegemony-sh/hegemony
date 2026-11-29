// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The flow list as a browsable library: cards on shelves.
 *
 * Shelves come from the page's own "Group by" control, so the library and the
 * table are two renderings of one filtered, grouped list rather than two
 * places to configure the same thing. Pinned flows always take the first
 * shelf - that is the whole point of a pin.
 */
import type { Flow } from '@/api/contract';
import { FlowCard } from '@/components/flows/FlowCard';
import { flowGroup, sortFlows, type FlowGroupMode, type FlowSortMode } from '@/lib/flowListView';
import type { PinnedFlows } from '@/lib/flowPins';

interface Shelf {
  key: string;
  label: string;
  hint?: string;
  flows: Flow[];
}

/** The filtered flows to shelve, the grouping to shelve them by, and the
 * row actions the page owns. */
export interface FlowLibraryProps {
  flows: Flow[];
  group: FlowGroupMode;
  /** Card order inside every shelf, the pinned one included. */
  sort: FlowSortMode;
  pins: PinnedFlows;
  /** Each action is left out when the caller's role may not use it. */
  onDuplicate?: (flowId: string) => void;
  onEdit?: (flowId: string) => void;
  onDelete?: (flowId: string) => void;
  duplicatingFlowId: string | null;
  deletingFlowId: string | null;
  onSharedBadgeClick: (() => void) | null;
}

/** Split flows into shelves: pinned first, then the current grouping. */
function buildShelves(
  unsorted: Flow[],
  group: FlowGroupMode,
  sort: FlowSortMode,
  pins: PinnedFlows,
): Shelf[] {
  const shelves: Shelf[] = [];
  // Sort once, up front: every shelf slices this list and so inherits the
  // order, including the pinned one.
  const flows = sortFlows(unsorted, sort);

  const pinnedFlows = flows.filter((flow) => pins.isPinned(flow.id));
  if (pinnedFlows.length > 0) {
    shelves.push({ key: 'pinned', label: 'Pinned', flows: pinnedFlows });
  }

  if (group === 'none') {
    // Pinned cards stay in place below too: hiding them would make the list
    // shorter every time someone pins one, which reads as flows going missing.
    shelves.push({ key: 'all', label: 'All flows', flows });
    return shelves;
  }

  const byKey = new Map<string, Shelf & { rank: number }>();
  for (const flow of flows) {
    const groupOf = flowGroup(flow, group);
    const existing = byKey.get(groupOf.key);
    if (existing) {
      existing.flows.push(flow);
    } else {
      byKey.set(groupOf.key, {
        key: groupOf.key,
        label: groupOf.label ?? groupOf.key,
        hint: groupOf.hint,
        rank: groupOf.rank ?? 0,
        flows: [flow],
      });
    }
  }

  const grouped = [...byKey.values()].sort((a, b) =>
    a.rank === b.rank ? a.label.localeCompare(b.label) : a.rank - b.rank,
  );
  shelves.push(...grouped);
  return shelves;
}

/** The card view: one shelf per group, pinned flows on the first. */
export function FlowLibrary({
  flows,
  group,
  sort,
  pins,
  onDuplicate,
  onEdit,
  onDelete,
  duplicatingFlowId,
  deletingFlowId,
  onSharedBadgeClick,
}: FlowLibraryProps) {
  const shelves = buildShelves(flows, group, sort, pins);

  return (
    <div className="space-y-6">
      {shelves.map((shelf) => (
        <section key={shelf.key} className="space-y-3">
          <div className="flex items-baseline gap-2">
            <h3 className="text-sm font-medium text-foreground">{shelf.label}</h3>
            {shelf.hint && <span className="text-xs text-muted-foreground">{shelf.hint}</span>}
            <span className="text-xs text-muted-foreground">({shelf.flows.length})</span>
          </div>
          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
            {shelf.flows.map((flow) => (
              <FlowCard
                key={`${shelf.key}:${flow.id}`}
                flow={flow}
                pinned={pins.isPinned(flow.id)}
                onTogglePin={() => pins.togglePin(flow.id)}
                pinPending={pins.isPending(flow.id)}
                onDuplicate={onDuplicate ? () => onDuplicate(flow.id) : undefined}
                // Shared-org flows are read-only here, exactly as in the
                // table: duplicating into this org is how you fork one.
                onEdit={flow.shared || !onEdit ? undefined : () => onEdit(flow.id)}
                onDelete={flow.shared || !onDelete ? undefined : () => onDelete(flow.id)}
                duplicating={duplicatingFlowId === flow.id}
                deleting={deletingFlowId === flow.id}
                onSharedBadgeClick={onSharedBadgeClick}
              />
            ))}
          </div>
        </section>
      ))}
    </div>
  );
}
