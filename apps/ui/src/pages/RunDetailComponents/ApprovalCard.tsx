// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ApprovalCard - Compact panel shown when run is waiting for approval
 * Shows key info and a "Review" button that opens the ApprovalDialog.
 * A decision request (kind "decision") lists its options and says "Decide";
 * the dialog then offers one button per option.
 * An external approval names the system that decides it and its ticket.
 */
import { Clock, Signpost } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { ExternalApprovalBadge } from '@/components/ExternalApprovalBadge';
import type { ApprovalRequest } from '../../api/contract';
import { serverNow } from '../../lib/serverClock';

export interface ApprovalCardProps {
  approval: ApprovalRequest;
  onReviewClick: () => void;
}

// Calculate remaining timeout
function getRemainingTimeout(approval: ApprovalRequest): string | null {
  if (!approval.timeout_seconds) return null;

  const requestedAt = new Date(approval.requested_at).getTime();
  const expiresAt = requestedAt + approval.timeout_seconds * 1000;
  const now = serverNow();
  const remaining = Math.floor((expiresAt - now) / 1000);

  if (remaining <= 0) return 'Expired';
  if (remaining < 60) return `${remaining}s`;
  if (remaining < 3600) return `${Math.floor(remaining / 60)}m`;
  return `${Math.floor(remaining / 3600)}h ${Math.floor((remaining % 3600) / 60)}m`;
}

export function ApprovalCard({ approval, onReviewClick }: ApprovalCardProps) {
  const remaining = getRemainingTimeout(approval);
  const isDecision = approval.kind === 'decision';
  const optionLabels = (approval.options ?? []).map((o) => o.label).join(' · ');
  const isUrgent =
    remaining === 'Expired' || (remaining?.endsWith('m') && parseInt(remaining) < 10);

  return (
    <Card className="border-warning/50 bg-warning/10">
      <CardContent className="pt-4 pb-4">
        <div className="flex items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            {isDecision ? (
              <Signpost className="h-5 w-5 text-warning" />
            ) : (
              <Clock className="h-5 w-5 text-warning" />
            )}
            <div>
              <p className="font-medium text-foreground">
                {approval.title}
                {approval.source === 'external' && (
                  <span className="ml-2 align-middle">
                    <ExternalApprovalBadge
                      provider={approval.external_provider}
                      reference={approval.external_ref}
                    />
                  </span>
                )}
              </p>
              {approval.message && (
                <p className="text-sm text-muted-foreground line-clamp-1" title={approval.message}>
                  {approval.message}
                </p>
              )}
              {isDecision && optionLabels && (
                <p className="text-xs text-muted-foreground line-clamp-1" title={optionLabels}>
                  Options: {optionLabels}
                </p>
              )}
            </div>
          </div>
          <div className="flex items-center gap-3">
            {remaining && (
              <span
                className={`text-sm ${isUrgent ? 'text-destructive font-medium' : 'text-muted-foreground'}`}
              >
                ⏱️ {remaining}
              </span>
            )}
            <Button
              onClick={onReviewClick}
              size="sm"
              className="bg-warning text-warning-foreground hover:bg-warning hover:brightness-110"
            >
              {isDecision ? 'Decide' : 'Review'}
            </Button>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
