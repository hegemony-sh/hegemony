// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** Where a trusted SSH host key came from, as a badge. */
import type { SshHostKey } from '@/api/contract';
import { Badge } from '@/components/ui/badge';

const SOURCES: Record<SshHostKey['source'], { label: string; title: string }> = {
  learned: { label: 'Learned', title: 'Stored by the first step that connected to the host' },
  pinned: { label: 'Pinned', title: 'Added by an admin who checked it on the host' },
  accepted: {
    label: 'Accepted',
    title: 'The key the host presented after a change, accepted by a member',
  },
};

export function SourceBadge({ source }: { source: SshHostKey['source'] }) {
  const entry = SOURCES[source];
  return (
    <Badge variant={source === 'pinned' ? 'outline' : 'secondary'} title={entry.title}>
      {entry.label}
    </Badge>
  );
}
