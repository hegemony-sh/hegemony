// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MyWorkCard - what the signed-in user personally needs to look at.
 *
 * The rest of Home answers "how is my organization doing"; this answers
 * "what is waiting on me", which is the question a landing page should
 * open with. Empty is a good state here, and says so.
 */

import { Link } from 'react-router-dom';
import { CheckSquare, Clock, TriangleAlert } from 'lucide-react';

import type { DashboardApproval, DashboardMyWork } from '@/api/contract';
import { useAuth } from '@/auth';
import { StatusBadge } from '@/components/StatusBadge';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { formatDateWithOffset, formatRelativeTime } from '@/lib/formatters';
import { runStatusVariant } from '@/lib/runStatus';

/**
 * A count above its label, linking to the list it was counted from.
 *
 * `to` is nullable: a figure whose link cannot be built faithfully renders as
 * plain text rather than pointing somewhere that would show a different set of
 * runs than the number above it.
 */
function CountLink({
  to,
  value,
  label,
  tone,
}: {
  to: string | null;
  value: number;
  label: string;
  tone?: 'bad';
}) {
  const body = (
    <>
      <span
        className={
          tone === 'bad' && value > 0
            ? 'block text-2xl font-semibold text-red-400'
            : 'block text-2xl font-semibold'
        }
      >
        {value.toLocaleString()}
      </span>
      <span className="block text-xs text-muted-foreground">{label}</span>
    </>
  );
  if (to === null) return <div className="block">{body}</div>;
  return (
    <Link to={to} className="block text-foreground hover:text-foreground">
      {body}
    </Link>
  );
}

/** Statuses the backend counts as in-flight, for the "my runs" link. */
const ACTIVE_STATUS_QUERY =
  'status=PENDING&status=RUNNING&status=PAUSED&status=WAITING_APPROVAL&status=WAITING_WINDOW';

export function MyWorkCard({
  myWork,
  expiringApprovals,
  windowDays,
}: {
  myWork: DashboardMyWork;
  expiringApprovals: DashboardApproval[];
  windowDays: number;
}) {
  const { user } = useAuth();
  // These counts are scoped to the caller and, for failures, to the selected
  // window. The links have to carry both or they would open a different set
  // of runs than the number beside them counted.
  //
  // Both identifiers, because the backend counts `created_by IN (username,
  // sub)`: a run started by a token with no preferred_username is recorded
  // under the subject, and `by` is a repeatable filter, so passing both is an
  // exact match for what was counted rather than a subset of it.
  const actors = [user?.username, user?.sub].filter(
    (value): value is string => typeof value === 'string' && value !== '',
  );
  const mineQuery = actors.map((actor) => `&by=${encodeURIComponent(actor)}`).join('');
  // With no identifier at all the filter would vanish and these links would
  // quietly open every run in the organization under a "my runs" label. Show
  // the counts without linking rather than linking somewhere false.
  const canLinkToMine = actors.length > 0;
  const nothingWaiting =
    myWork.pending_approvals === 0 &&
    myWork.active_runs === 0 &&
    myWork.failed_runs === 0 &&
    expiringApprovals.length === 0;

  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0">
        <CardTitle className="text-base">Waiting on You</CardTitle>
        {myWork.can_approve && (
          <Link to="/approvals" className="text-sm text-muted-foreground hover:text-foreground">
            All approvals
          </Link>
        )}
      </CardHeader>
      <CardContent>
        {nothingWaiting ? (
          <p className="text-sm text-muted-foreground">Nothing needs your attention right now.</p>
        ) : (
          <div className="space-y-4">
            <div className="flex flex-wrap gap-6">
              {myWork.can_approve && (
                <CountLink to="/approvals" value={myWork.pending_approvals} label="to approve" />
              )}
              <CountLink
                to={canLinkToMine ? `/runs?${ACTIVE_STATUS_QUERY}${mineQuery}` : null}
                value={myWork.active_runs}
                label="my runs in flight"
              />
              <CountLink
                to={canLinkToMine ? `/runs?status=FAILED&since=${windowDays}d${mineQuery}` : null}
                value={myWork.failed_runs}
                label={`my failures (${windowDays}d)`}
                tone="bad"
              />
            </div>

            {expiringApprovals.length > 0 && (
              <div>
                <p className="mb-2 flex items-center gap-1.5 text-xs font-medium uppercase tracking-wide text-yellow-400">
                  <Clock className="h-3.5 w-3.5" />
                  Expiring soon
                </p>
                <ul className="divide-y divide-border">
                  {expiringApprovals.map((approval) => (
                    <li key={approval.id}>
                      <Link
                        to={`/runs/${approval.run_id}`}
                        className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md px-2 py-2 text-foreground hover:bg-accent/50 hover:text-foreground"
                      >
                        <CheckSquare className="h-4 w-4 shrink-0 text-muted-foreground" />
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-sm">{approval.title}</span>
                          <span className="block truncate text-xs text-muted-foreground">
                            {approval.run_name} &middot; {approval.flow_name}
                          </span>
                        </span>
                        {approval.expires_at && (
                          <span
                            className="inline-flex items-center gap-1 text-xs text-yellow-400"
                            title={formatDateWithOffset(approval.expires_at)}
                          >
                            <TriangleAlert className="h-3.5 w-3.5" />
                            expires {formatRelativeTime(approval.expires_at)}
                          </span>
                        )}
                      </Link>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {myWork.recent_runs.length > 0 && (
              <div>
                <p className="mb-2 text-xs font-medium uppercase tracking-wide text-muted-foreground">
                  My recent runs
                </p>
                <ul className="divide-y divide-border">
                  {myWork.recent_runs.map((run) => (
                    <li key={run.id}>
                      <Link
                        to={`/runs/${run.id}`}
                        className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md px-2 py-2 text-foreground hover:bg-accent/50 hover:text-foreground"
                      >
                        <StatusBadge status={runStatusVariant(run.status)} showDot>
                          {run.status}
                        </StatusBadge>
                        <span className="min-w-0 flex-1 truncate font-mono text-sm">
                          {run.name}
                        </span>
                      </Link>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
