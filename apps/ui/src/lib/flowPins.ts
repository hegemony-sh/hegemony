// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Pinned flows.
 *
 * A pin is part of the flow's own configuration, not of the browser looking
 * at it: an organization's few entry-point flows are pinned for everyone, and
 * a configuration bundle can ship them that way, so a demo or a fresh
 * deployment arrives with its lab-provisioning flow already on the first
 * shelf. That is why this is a server round trip rather than local storage.
 *
 * The toggle is optimistic - the card moves shelves on click - and reverts if
 * the request fails, because a pin that silently did not stick is worse than
 * one that visibly bounced back.
 */
import { useCallback, useState } from 'react';

import { setFlowPinned } from '@/api/client';
import type { Flow } from '@/api/contract';

/** The pin state and its toggle, as the list and its cards consume them. */
export interface PinnedFlows {
  isPinned: (flowId: string) => boolean;
  togglePin: (flowId: string) => void;
  /** How many flows are pinned, so callers can skip an empty shelf. */
  count: number;
  /** True while that flow's own toggle is in flight, so its card can wait. */
  isPending: (flowId: string) => boolean;
}

/**
 * Read pins off the loaded flows, and write each toggle back to the server.
 *
 * @param flows the current list, whose `pinned` field is the source of truth
 * @param onChanged called after a successful toggle so the page can refetch
 */
export function usePinnedFlows(flows: Flow[], onChanged?: () => void): PinnedFlows {
  // Overrides layered over the server's answer: they keep the card in its new
  // shelf between the click and the refetch that confirms it, and are dropped
  // the moment it does. Keeping one after that would pin the card to this
  // browser's last click and hide a pin someone else changed - which matters
  // now that a pin is the organization's, not this tab's.
  const [overrides, setOverrides] = useState<Record<string, boolean>>({});
  // Per flow, not one shared id: two toggles can be in flight at once, and a
  // single value would re-enable the other flow's button when the first
  // finished, letting a second click race its own unfinished request.
  const [pending, setPending] = useState<Set<string>>(() => new Set());

  const isPinned = useCallback(
    (flowId: string) => overrides[flowId] ?? flows.find((f) => f.id === flowId)?.pinned ?? false,
    [flows, overrides],
  );

  const dropOverride = useCallback((flowId: string) => {
    setOverrides((current) => {
      if (!(flowId in current)) return current;
      const { [flowId]: _dropped, ...rest } = current;
      return rest;
    });
  }, []);

  const togglePin = useCallback(
    (flowId: string) => {
      const next = !isPinned(flowId);
      setOverrides((current) => ({ ...current, [flowId]: next }));
      setPending((current) => new Set(current).add(flowId));
      void setFlowPinned(flowId, next)
        .then(() => {
          // Confirmed: hand the flow back to the server's answer, which the
          // refetch is about to refresh.
          dropOverride(flowId);
          onChanged?.();
        })
        .catch(() => {
          // Put the card back where it was: the pin did not stick.
          dropOverride(flowId);
        })
        .finally(() =>
          setPending((current) => {
            const rest = new Set(current);
            rest.delete(flowId);
            return rest;
          }),
        );
    },
    [dropOverride, isPinned, onChanged],
  );

  return {
    isPinned,
    togglePin,
    count: flows.filter((flow) => isPinned(flow.id)).length,
    isPending: useCallback((flowId: string) => pending.has(flowId), [pending]),
  };
}
