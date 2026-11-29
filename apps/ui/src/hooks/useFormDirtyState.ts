// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useLayoutEffect, useState } from 'react';

interface UseFormDirtyStateOptions {
  isReady?: boolean;
  enabled?: boolean;
  resetKey?: string;
  initialSnapshot?: string | null;
}

export function useFormDirtyState(
  snapshot: string,
  {
    isReady = true,
    enabled = true,
    resetKey,
    initialSnapshot = null,
  }: UseFormDirtyStateOptions = {},
) {
  const [initialSnapshotState, setInitialSnapshotState] = useState<string | null>(null);

  useLayoutEffect(() => {
    setInitialSnapshotState(null);
  }, [resetKey]);

  useLayoutEffect(() => {
    if (!enabled) {
      setInitialSnapshotState(null);
      return;
    }

    if (!isReady) {
      setInitialSnapshotState(null);
      return;
    }

    if (initialSnapshotState !== null) {
      return;
    }

    setInitialSnapshotState(initialSnapshot ?? snapshot);
  }, [enabled, initialSnapshot, initialSnapshotState, isReady, snapshot]);

  return enabled && isReady && initialSnapshotState !== null && snapshot !== initialSnapshotState;
}
