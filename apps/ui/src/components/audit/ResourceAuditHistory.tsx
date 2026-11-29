// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ResourceAuditHistory - the recent audit entries about one object, on its
 * own page.
 *
 * Shown only to callers who may read the audit log: the history route is
 * platform-scoped, so an org admin gets no card rather than a 403. Rows open
 * the same entry dialog as the audit log; the footer links to the log
 * pre-filtered to this object.
 */

import { useState } from 'react';
import { Link } from 'react-router-dom';
import { History } from 'lucide-react';
import type { AuditLogEntry } from '@/api/client';
import { usePermissions } from '@/auth/usePermissions';
import { useResourceAuditHistory } from '@/lib/queries';
import { formatDateWithOffset, formatTimeAgo } from '@/lib/formatters';
import { summarizeChanges } from '@/lib/auditDiff';
import {
  actionBadgeVariant,
  actorLabel,
  humanizeAction,
  outcomeBadgeVariant,
} from '@/lib/auditPresentation';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { AuditEntryDetailDialog } from './AuditEntryDetailDialog';

const HISTORY_ROUTE = '/audit-logs/resource/{resource_type}/{resource_id}';

interface ResourceAuditHistoryProps {
  /** The `AuditResourceType` value entries about this object carry. */
  resourceType: string;
  /** The id entries store in `resource_id`; the card renders nothing without one. */
  resourceId: string | null | undefined;
  limit?: number;
  className?: string;
}

export function auditLogLinkFor(resourceType: string, resourceId: string): string {
  const params = new URLSearchParams();
  params.append('resource_type', resourceType);
  params.set('resource', resourceId);
  return `/settings/audit-log?${params.toString()}`;
}

export function ResourceAuditHistory({
  resourceType,
  resourceId,
  limit = 10,
  className,
}: ResourceAuditHistoryProps) {
  const permissions = usePermissions();
  // Fail closed: with no capability data every route is unknown and `can`
  // would say yes, which is exactly the request we must not make.
  const allowed =
    !permissions.isLoading && !permissions.isError && permissions.can('GET', HISTORY_ROUTE);
  const { data, isLoading, isError, error } = useResourceAuditHistory(
    resourceType,
    allowed ? resourceId : null,
    limit,
  );
  const [selected, setSelected] = useState<AuditLogEntry | null>(null);

  if (!allowed || !resourceId) return null;

  const entries = data ?? [];

  return (
    <Card className={className} data-testid="resource-audit-history">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <History className="h-5 w-5" />
          History
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {isLoading ? (
          <p className="text-sm text-muted-foreground">Loading history...</p>
        ) : isError ? (
          <div
            className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive"
            data-testid="resource-audit-history-error"
          >
            {error instanceof Error ? error.message : 'Failed to load history'}
          </div>
        ) : entries.length === 0 ? (
          <p className="text-sm text-muted-foreground" data-testid="resource-audit-history-empty">
            No audit entries recorded for this object yet.
          </p>
        ) : (
          <ul className="divide-y divide-border rounded-md border border-border">
            {entries.map((entry) => {
              const summary = summarizeChanges(entry.details_json);
              return (
                <li key={entry.id}>
                  <button
                    type="button"
                    onClick={() => setSelected(entry)}
                    className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2 text-left text-sm hover:bg-muted/50"
                    data-testid="resource-audit-history-row"
                  >
                    <span
                      className="whitespace-nowrap text-xs text-muted-foreground"
                      title={formatDateWithOffset(entry.ts, { seconds: true })}
                    >
                      {formatTimeAgo(entry.ts)}
                    </span>
                    <Badge variant={actionBadgeVariant(entry.action)}>
                      {humanizeAction(entry.action)}
                    </Badge>
                    <span className="min-w-0 flex-1 truncate text-muted-foreground">
                      {summary ?? entry.event_type}
                    </span>
                    <span className="text-xs">{actorLabel(entry)}</span>
                    {entry.outcome !== 'success' && (
                      <Badge variant={outcomeBadgeVariant(entry.outcome)} className="capitalize">
                        {entry.outcome}
                      </Badge>
                    )}
                  </button>
                </li>
              );
            })}
          </ul>
        )}
        <Link
          to={auditLogLinkFor(resourceType, resourceId)}
          className="inline-block text-sm text-primary underline-offset-2 hover:underline"
          data-testid="resource-audit-history-link"
        >
          Open in audit log
        </Link>
      </CardContent>
      <AuditEntryDetailDialog
        entry={selected}
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
      />
    </Card>
  );
}
