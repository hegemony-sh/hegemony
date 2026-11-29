// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * OrgHealthCard - the caller's own organization, for the admins who run it.
 *
 * Sits between the shared dashboard above and Platform Health below, and the
 * three answer different questions. Everything above is this organization for
 * everyone in it; everything below is the deployment for platform admins. This
 * card is this organization for the people accountable for it — a platform
 * admin sees it too, describing whichever organization they are acting as, not
 * the deployment.
 *
 * Two kinds of figure, deliberately side by side. The alarms — an approval
 * queue nobody can decide, schedules that stopped firing, a provider that will
 * not sync — are things only an admin can unblock, and they set the badge. The
 * rest is usage: who signs in, who runs what, how much is automated. An admin
 * asks both "is anything stuck" and "is anyone actually using this".
 *
 * Every figure links to the screen that acts on it, filtered to exactly what
 * was counted — the same contract the stat tiles keep.
 */

import { Link } from 'react-router-dom';
import {
  AlertTriangle,
  Bot,
  CalendarClock,
  CheckSquare,
  Boxes,
  UserCheck,
  Users,
} from 'lucide-react';

import type { OrgHealth } from '@/api/contract';
import { usePermissions } from '@/auth';
import { HealthMetric as Metric } from '@/components/home/HealthMetric';
import { StatusBadge } from '@/components/StatusBadge';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { formatDuration } from '@/lib/formatters';

const OVERALL: Record<OrgHealth['status'], { badge: 'success' | 'cancelled'; label: string }> = {
  healthy: { badge: 'success', label: 'Healthy' },
  attention: { badge: 'cancelled', label: 'Needs attention' },
};

/** A short "N of M" share, guarding the empty case rather than printing NaN. */
function sharePercent(part: number, whole: number): number | null {
  return whole > 0 ? Math.round((part / whole) * 100) : null;
}

function SectionTitle({ children }: { children: React.ReactNode }) {
  return (
    <p className="mb-3 text-xs font-medium uppercase tracking-wide text-muted-foreground">
      {children}
    </p>
  );
}

/** An amber call to action under a metric group, shown only when it applies. */
function Warning({ to, children }: { to: string; children: React.ReactNode }) {
  return (
    <Link
      to={to}
      className="mt-2 flex items-start gap-1.5 text-xs text-yellow-400 hover:text-yellow-300"
    >
      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <span>{children}</span>
    </Link>
  );
}

export function OrgHealthCard({ health }: { health: OrgHealth }) {
  const overall = OVERALL[health.status];
  const { can, isLoading: permissionsLoading, isError: permissionsFailed } = usePermissions();
  const { members, activity, approvals, schedules, inventory_sync: inventorySync } = health;
  // Provider configuration is a platform-scoped route, so an organization
  // admin — this card's own audience — is not admitted to it. Linking them
  // there anyway would hand them a 403 for their own organization's data, so
  // the figures stay but the link only appears for a reader who can follow it.
  const canOpenProviders =
    !permissionsLoading && !permissionsFailed && can('GET', '/inventory/providers');
  const windowLabel = `${health.window_days}d`;
  const membersHref = `/settings/organizations/${encodeURIComponent(health.org_slug)}/members`;
  const totalRuns = activity.runs_by_people + activity.runs_by_automation;
  const automatedShare = sharePercent(activity.runs_by_automation, totalRuns);

  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0">
        <div>
          <CardTitle className="text-base">Org Health</CardTitle>
          <p className="mt-1 text-xs text-muted-foreground">
            {health.org_name} &middot; last {windowLabel} &middot; organization admins only
          </p>
        </div>
        <StatusBadge status={overall.badge} showDot>
          {overall.label}
        </StatusBadge>
      </CardHeader>
      <CardContent>
        <div className="grid gap-6 md:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5">
          <div>
            <SectionTitle>People</SectionTitle>
            <div className="flex gap-6">
              <Metric value={members.total} label="members" />
              <Metric value={members.signed_in_recently} label={`active (${windowLabel})`} />
            </div>
            <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
              <Users className="h-3.5 w-3.5" />
              {members.dormant.toLocaleString()} dormant &middot;{' '}
              {members.never_signed_in.toLocaleString()} never signed in
            </p>
          </div>

          <div>
            <SectionTitle>Role Coverage</SectionTitle>
            <div className="flex gap-6">
              <Metric value={members.admins} label="admins" />
              <Metric value={members.approvers} label="approvers" />
            </div>
            {members.approvers === 0 ? (
              <Warning to={membersHref}>Nobody here can decide approvals</Warning>
            ) : (
              <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
                <UserCheck className="h-3.5 w-3.5" />
                <Link to={membersHref} className="hover:text-foreground">
                  Manage members
                </Link>
              </p>
            )}
          </div>

          <div>
            <SectionTitle>Approvals</SectionTitle>
            <div className="flex gap-6">
              <Metric value={approvals.pending} label="pending" tone="warn" />
            </div>
            {approvals.unattended ? (
              <Warning to={membersHref}>
                Waiting {formatDuration(approvals.oldest_pending_seconds)} with no approver
              </Warning>
            ) : (
              <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
                <CheckSquare className="h-3.5 w-3.5" />
                {approvals.oldest_pending_seconds === null ? (
                  'nothing waiting'
                ) : (
                  <Link to="/approvals" className="hover:text-foreground">
                    oldest waiting {formatDuration(approvals.oldest_pending_seconds)}
                  </Link>
                )}
              </p>
            )}
          </div>

          <div>
            <SectionTitle>Schedules</SectionTitle>
            <div className="flex gap-6">
              <Metric value={schedules.active} label="active" />
              <Metric value={schedules.overdue} label="overdue" tone="bad" />
            </div>
            {schedules.overdue > 0 ? (
              <Warning to="/triggers/schedules">
                Due over {formatDuration(schedules.overdue_after_seconds)} ago and not fired
              </Warning>
            ) : (
              <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
                <CalendarClock className="h-3.5 w-3.5" />
                firing on time
              </p>
            )}
          </div>

          <div>
            <SectionTitle>Inventory Sync</SectionTitle>
            <div className="flex gap-6">
              <Metric value={inventorySync.ok} label="in sync" />
              <Metric value={inventorySync.failing} label="failing" tone="bad" />
              {(inventorySync.partial ?? 0) > 0 && (
                <Metric value={inventorySync.partial ?? 0} label="partial" tone="warn" />
              )}
            </div>
            <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
              <Boxes className="h-3.5 w-3.5" />
              {inventorySync.total === 0 ? (
                'no providers configured'
              ) : canOpenProviders ? (
                <Link to="/settings/inventory-providers" className="hover:text-foreground">
                  {inventorySync.overdue} overdue &middot; {inventorySync.never_synced} never synced
                </Link>
              ) : (
                <>
                  {inventorySync.overdue} overdue &middot; {inventorySync.never_synced} never synced
                </>
              )}
            </p>
          </div>
        </div>

        <div className="mt-6 grid gap-6 lg:grid-cols-2">
          <div>
            <SectionTitle>Where the work comes from</SectionTitle>
            <div className="flex gap-6">
              <Metric value={activity.runs_by_people} label="started by people" />
              <Metric value={activity.runs_by_automation} label="by automation" />
            </div>
            <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
              <Bot className="h-3.5 w-3.5" />
              {totalRuns === 0
                ? `no runs in the last ${windowLabel}`
                : `${automatedShare}% automated · ${activity.contributors.toLocaleString()} contributor(s)`}
            </p>

            {activity.busiest_actors.length > 0 && (
              <div className="mt-4 overflow-x-auto">
                <table className="w-full text-sm">
                  <caption className="sr-only">
                    People who started the most runs in the last {windowLabel}
                  </caption>
                  <thead>
                    <tr className="border-b border-border text-left text-xs text-muted-foreground">
                      <th scope="col" className="py-1.5 pr-4 font-medium">
                        Person
                      </th>
                      <th scope="col" className="py-1.5 pr-4 text-right font-medium">
                        Runs
                      </th>
                      <th scope="col" className="py-1.5 text-right font-medium">
                        Failed
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {activity.busiest_actors.map((actor) => (
                      <tr key={actor.actor} className="border-b border-border last:border-0">
                        {/* Deliberately not a link. This count windows on run
                            creation, so work still in flight counts as
                            activity, while the run list's only time bound is
                            completion — `?by=x&since=7d` would open a strictly
                            different set than the number beside it, which is
                            the one thing every other figure on this page
                            promises not to do. Restoring the link needs a
                            created_after bound on GET /runs. */}
                        <td className="max-w-0 truncate py-1.5 pr-4" title={actor.actor}>
                          {actor.actor}
                        </td>
                        <td className="py-1.5 pr-4 text-right tabular-nums">{actor.runs}</td>
                        <td
                          className={
                            actor.failed > 0
                              ? 'py-1.5 text-right tabular-nums text-red-400'
                              : 'py-1.5 text-right tabular-nums'
                          }
                        >
                          {actor.failed}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div>
            <SectionTitle>Flows failing most (24h)</SectionTitle>
            {health.failing_flows.length === 0 ? (
              <p className="py-2 text-sm text-muted-foreground">
                Nothing failed in the last 24 hours.
              </p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <caption className="sr-only">
                    Flows with the most failed runs in the last 24 hours
                  </caption>
                  <thead>
                    <tr className="border-b border-border text-left text-xs text-muted-foreground">
                      <th scope="col" className="py-1.5 pr-4 font-medium">
                        Flow
                      </th>
                      <th scope="col" className="py-1.5 pr-4 text-right font-medium">
                        Failed
                      </th>
                      <th scope="col" className="py-1.5 text-right font-medium">
                        Of finished
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {health.failing_flows.map((flow) => (
                      <tr
                        key={`${flow.flow_id ?? 'deleted'}:${flow.flow_name}`}
                        className="border-b border-border last:border-0"
                      >
                        <td className="max-w-0 truncate py-1.5 pr-4" title={flow.flow_name}>
                          {/* Filtered to the failures counted here, not to the
                              flow as a whole, so the row and the list agree.
                              Flat, because a failure counted here may be a
                              child run, which the grouped list does not show
                              on a row of its own. */}
                          <Link
                            to={`/runs?status=FAILED&flow=${encodeURIComponent(flow.flow_name)}&since=24h&children=flat`}
                            className="text-foreground hover:text-foreground hover:underline"
                          >
                            {flow.flow_name}
                          </Link>
                          {flow.flow_id === null && (
                            <span className="ml-2 text-xs text-muted-foreground">(deleted)</span>
                          )}
                        </td>
                        <td className="py-1.5 pr-4 text-right tabular-nums text-red-400">
                          {flow.failed_24h}
                        </td>
                        <td className="py-1.5 text-right tabular-nums text-muted-foreground">
                          {flow.finished_24h}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
