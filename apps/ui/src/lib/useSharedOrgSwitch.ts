// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useMemo } from 'react';

import { useAuth } from '@/auth';

/**
 * Returns a callback that switches the session into the designated shared
 * organization, or `null` when no switch is possible: the caller is not a
 * member of the shared org (`orgs` lists memberships only), none is
 * designated, or it is already active. Feed the result to `SharedBadge`'s
 * `onClick` so shared-resource badges become a jump-to-the-owning-org
 * affordance exactly for the users who can act there.
 */
export function useSharedOrgSwitch(): (() => void) | null {
  const { orgs, activeOrg, switchOrg } = useAuth();

  return useMemo(() => {
    const shared = orgs.find((org) => org.is_shared);
    if (!shared || shared.id === activeOrg?.id) {
      return null;
    }
    return () => switchOrg(shared.id);
  }, [orgs, activeOrg, switchOrg]);
}
