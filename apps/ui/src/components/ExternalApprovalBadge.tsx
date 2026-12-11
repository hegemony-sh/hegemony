// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ExternalApprovalBadge - marks an approval an external system decides
 * ("Jira · OPS-42"), for approval lists and the run's approval card.
 */
import { ExternalLink } from 'lucide-react';
import { badgeToneClass } from '@/lib/badge-tones';
import { useApprovalProviders } from '@/lib/queries';
import { externalProviderTitle } from './ApprovalDialog';

interface ExternalApprovalBadgeProps {
  provider?: string | null;
  reference?: string | null;
}

export function ExternalApprovalBadge({ provider, reference }: ExternalApprovalBadgeProps) {
  const { data: providers } = useApprovalProviders();
  const title = externalProviderTitle(provider, providers);
  const label = reference ? `${title} · ${reference}` : title;
  return (
    <span
      className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-normal tracking-wide ${badgeToneClass('violet')}`}
      title={`Decided in ${title}`}
    >
      <ExternalLink className="h-3 w-3" aria-hidden="true" />
      {label}
    </span>
  );
}
