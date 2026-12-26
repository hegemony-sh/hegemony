// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { InstalledPluginInfo } from '@/api/contract';
import { StatusBadge } from '@/components/StatusBadge';

export const PLUGIN_STATE_LABELS: Record<InstalledPluginInfo['state'], string> = {
  failed: 'Failed to load',
  restart_required: 'Restart required',
  loaded: 'Loaded',
};

const STATE_STATUS = {
  failed: 'failed',
  restart_required: 'paused',
  loaded: 'active',
} as const;

export function PluginStateBadge({ state }: { state: InstalledPluginInfo['state'] }) {
  return (
    <StatusBadge status={STATE_STATUS[state]} showDot className="whitespace-nowrap">
      {PLUGIN_STATE_LABELS[state]}
    </StatusBadge>
  );
}
