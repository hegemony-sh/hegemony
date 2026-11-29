// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GitSyncBadge — Compact badge showing git sync status in list views.
 *
 * Badge states (per PRD §7.5):
 *  - Synced (green)    — linked and up-to-date
 *  - Stale  (amber)    — linked but last_synced_at beyond threshold
 *  - Error  (red)      — last sync had an error (future: tracked via sync history)
 *  - Read-only (blue)  — readonly sync mode
 *  - Detached (gray)   — was linked, now independent
 */
import { GitBranch } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import type { FlowGitSection } from '@/api/contract';
import { serverNow } from '@/lib/serverClock';

interface GitSyncBadgeProps {
  git: FlowGitSection | null | undefined;
}

export function GitSyncBadge({ git }: GitSyncBadgeProps) {
  if (!git || !git.sync_mode) return null;

  if (git.sync_mode === 'detached') {
    return (
      <Badge variant="outline" className="gap-1 text-xs text-muted-foreground">
        <GitBranch className="h-3 w-3" />
        Detached
      </Badge>
    );
  }

  if (git.sync_mode === 'readonly') {
    return (
      <Badge variant="secondary" className="gap-1 text-xs">
        <GitBranch className="h-3 w-3" />
        Git RO
      </Badge>
    );
  }

  // sync_mode === 'synced' — check staleness
  const isStale = (() => {
    if (!git.last_synced_at || git.sync_stale_seconds == null) return false;
    const elapsed = (serverNow() - new Date(git.last_synced_at).getTime()) / 1000;
    return elapsed > git.sync_stale_seconds;
  })();

  if (isStale) {
    return (
      <Badge variant="warning" className="gap-1 text-xs">
        <GitBranch className="h-3 w-3" />
        Git Stale
      </Badge>
    );
  }

  return (
    <Badge variant="success" className="gap-1 text-xs">
      <GitBranch className="h-3 w-3" />
      Git
    </Badge>
  );
}
