// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useEffect, useState } from 'react';
import { flushSync } from 'react-dom';

import { useUnsavedChangesGuard } from '@/hooks/useUnsavedChangesGuard';

interface UseUnsavedChangesBypassOptions {
  resetKey?: string;
  enabled?: boolean;
}

/**
 * Allows one intentional navigation (typically after a successful save) to bypass
 * the unsaved-changes blocker without disabling the blocker for the rest of the session.
 */
export function useUnsavedChangesBypass(
  isDirty: boolean,
  { resetKey, enabled = true }: UseUnsavedChangesBypassOptions = {},
) {
  const [allowNavigation, setAllowNavigation] = useState(false);

  const blocker = useUnsavedChangesGuard(enabled && isDirty && !allowNavigation);

  useEffect(() => {
    setAllowNavigation(false);
  }, [resetKey]);

  const allowNextNavigation = useCallback((navigateFn?: () => void) => {
    flushSync(() => {
      setAllowNavigation(true);
    });
    navigateFn?.();
  }, []);

  return {
    blocker,
    allowNextNavigation,
  };
}
