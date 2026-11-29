// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Badge that marks a thing as **global** — shared across all organizations
 * (platform-scoped). Only genuinely-global resources get this badge; org-scoped
 * and hybrid resources carry none (their org context is shown elsewhere, e.g.
 * the org switcher).
 */
import { Globe } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { badgeToneClass } from '@/lib/badge-tones';
import { cn } from '@/lib/utils';

export function GlobalBadge({ className }: { className?: string }) {
  return (
    <Badge
      variant="outline"
      className={cn('gap-1', badgeToneClass('amber'), className)}
      title="Global — shared across all organizations (platform-scoped)"
    >
      <Globe className="h-3 w-3" />
      Global
    </Badge>
  );
}
