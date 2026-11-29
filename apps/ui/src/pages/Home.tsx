// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Home - the landing dashboard: platform state at a glance.
 *
 * One aggregate request (GET /dashboard/stats) drives everything: what is
 * waiting on the signed-in user, schedules about to fire, in-flight runs,
 * outcome figures over a selectable window, resource counts, and the latest
 * runs. Every figure links to the screen where the underlying work happens —
 * the run tiles to a list filtered to exactly what they counted, so the
 * number and the rows always agree.
 *
 * The page widens with the caller's responsibilities. Everyone sees their
 * own organization. Organization admins additionally get Org Health: the
 * things only they can unblock, still inside their own tenant. Platform
 * admins additionally get Platform Health, the one cross-tenant view here.
 */

import { Suspense, lazy } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import {
  Activity,
  CheckCircle2,
  CheckSquare,
  FileText,
  GitBranch,
  Key,
  Laptop,
  LoaderCircle,
  MapPin,
  Play,
  Variable,
  XCircle,
  Zap,
} from 'lucide-react';

import type { DashboardStats } from '@/api/contract';
import { usePermissions } from '@/auth';
import { EmptyState } from '@/components/EmptyState';
import { MyWorkCard } from '@/components/home/MyWorkCard';
import { OrgHealthCard } from '@/components/home/OrgHealthCard';
import { PlatformHealthCard } from '@/components/home/PlatformHealthCard';
import { UpcomingRunsCard } from '@/components/home/UpcomingRunsCard';
import { PermissionButton } from '@/components/PermissionButton';
import { StatusBadge } from '@/components/StatusBadge';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { PageHeader } from '@/layout/PageHeader';
import { calculateDuration, formatDateTime, formatDateWithOffset } from '@/lib/formatters';
import { runStatusVariant } from '@/lib/runStatus';
import { Button } from '@/components/ui/button';
import { useDashboardStats, useOrgHealth, usePlatformHealth } from '@/lib/queries';

// Lazy load the chart (includes heavy recharts dependency)
const ActivityChart = lazy(() => import('@/components/home/ActivityChart'));
const DurationChart = lazy(() => import('@/components/home/DurationChart'));

interface StatTile {
  label: string;
  value: number;
  caption: string;
  icon: React.ReactNode;
  to: string;
}

function buildStatTiles(stats: DashboardStats): StatTile[] {
  const windowLabel = `${stats.window_days}d`;
  // These figures count child runs too (runs started by a parent flow), and
  // the grouped run list shows only top-level runs, so every run tile opens
  // the flat list: the one whose rows are the runs the tile counted.
  return [
    {
      label: 'Active Runs',
      value: stats.active_runs.total,
      caption:
        `${stats.active_runs.running} running · ${stats.active_runs.waiting_approval} awaiting approval` +
        (stats.active_runs.waiting_window
          ? ` · ${stats.active_runs.waiting_window} waiting for window`
          : ''),
      icon: <Activity className="h-5 w-5 text-blue-400" />,
      // Every tile links to the list filtered to exactly what it counted, so
      // the number on the tile and the rows on the list always agree.
      to: '/runs?status=PENDING&status=RUNNING&status=PAUSED&status=WAITING_APPROVAL&status=WAITING_WINDOW&children=flat',
    },
    {
      label: 'Succeeded (24h)',
      value: stats.runs_24h.succeeded,
      caption: `${stats.runs_window.succeeded} in the last ${windowLabel}`,
      icon: <CheckCircle2 className="h-5 w-5 text-green-400" />,
      to: '/runs?status=SUCCESS&since=24h&children=flat',
    },
    {
      label: 'Failed (24h)',
      value: stats.runs_24h.failed,
      caption: `${stats.runs_window.failed} in the last ${windowLabel}`,
      icon: <XCircle className="h-5 w-5 text-red-400" />,
      to: '/runs?status=FAILED&since=24h&children=flat',
    },
    {
      label: 'Pending Approvals',
      value: stats.pending_approvals,
      caption: 'awaiting a decision',
      icon: <CheckSquare className="h-5 w-5 text-yellow-400" />,
      to: '/approvals',
    },
  ];
}

/** Trailing windows the chart and window figures can be switched between. */
const WINDOW_CHOICES = [
  { days: 7, label: '7d' },
  { days: 14, label: '14d' },
  { days: 30, label: '30d' },
] as const;

const DEFAULT_WINDOW_DAYS = WINDOW_CHOICES[0].days;

/**
 * The selected window, read from `?window=`.
 *
 * Anything the selector cannot offer falls back to the default rather than
 * being passed through: the value reaches the API as a query parameter, and a
 * hand-edited `?window=9999` should show the normal dashboard rather than a
 * validation error.
 */
function readWindowDays(params: URLSearchParams): number {
  const raw = Number(params.get('window'));
  return WINDOW_CHOICES.some((choice) => choice.days === raw) ? raw : DEFAULT_WINDOW_DAYS;
}

interface ResourceRow {
  label: string;
  count: number;
  caption?: string;
  icon: React.ReactNode;
  to: string;
}

function buildResourceRows(stats: DashboardStats): ResourceRow[] {
  const { resources } = stats;
  return [
    {
      label: 'Flows',
      count: resources.flows,
      icon: <FileText className="h-4 w-4" />,
      to: '/flows',
    },
    {
      label: 'Devices',
      count: resources.devices,
      icon: <Laptop className="h-4 w-4" />,
      to: '/devices',
    },
    { label: 'Sites', count: resources.sites, icon: <MapPin className="h-4 w-4" />, to: '/sites' },
    {
      label: 'Schedules',
      count: resources.schedules,
      caption: `${resources.schedules_active} active`,
      icon: <Zap className="h-4 w-4" />,
      to: '/triggers/schedules',
    },
    {
      label: 'Webhooks',
      count: resources.webhooks,
      caption: `${resources.webhooks_enabled} enabled`,
      icon: <Zap className="h-4 w-4" />,
      to: '/triggers/webhooks',
    },
    {
      label: 'Secrets',
      count: resources.secrets,
      icon: <Key className="h-4 w-4" />,
      to: '/secrets',
    },
    {
      label: 'Variables',
      count: resources.variables,
      icon: <Variable className="h-4 w-4" />,
      to: '/variables',
    },
    {
      label: 'Git Repositories',
      count: resources.git_repositories,
      icon: <GitBranch className="h-4 w-4" />,
      to: '/git-repositories',
    },
  ];
}

/**
 * Stand-in for a health card whose request failed.
 *
 * Only ever rendered for a reader the capability check already admitted, so
 * this means the data is unavailable — never that the reader is not allowed
 * it. Keeping the heading makes that legible: the section they expect is
 * present and saying why it is empty.
 */
function HealthUnavailable({ title, subtitle }: { title: string; subtitle: string }) {
  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0">
        <div>
          <CardTitle className="text-base">{title}</CardTitle>
          <p className="mt-1 text-xs text-muted-foreground">{subtitle}</p>
        </div>
        <StatusBadge status="failed" showDot>
          Unavailable
        </StatusBadge>
      </CardHeader>
    </Card>
  );
}

export default function Home() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const windowDays = readWindowDays(searchParams);
  const setWindowDays = (days: number) => {
    setSearchParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        // Never write the default: a bare /home has to stay bare, or the
        // sidebar link stops matching the route and Back gains a step that
        // changes nothing.
        if (days === DEFAULT_WINDOW_DAYS) {
          next.delete('window');
        } else {
          next.set('window', String(days));
        }
        return next;
      },
      { replace: true },
    );
  };
  const { data: stats, isLoading, error, dataUpdatedAt } = useDashboardStats(windowDays);
  // Platform health is platform-admin-only; gate the request on the
  // capability so nobody else's browser fires a call that would 403.
  // can() fails open for unknown routes, and with no capability data every
  // route is unknown — true while the query is in flight, and true again for
  // good once it has failed and stopped retrying. Both states have to fail
  // closed here, or a non-admin fires the very call this check exists to
  // avoid. This is the one place that wants a positive answer, not a
  // permissive default: the backend 403s by design, so an unasked question
  // beats a rejected one.
  const { can, isLoading: permissionsLoading, isError: permissionsFailed } = usePermissions();
  const permissionsKnown = !permissionsLoading && !permissionsFailed;
  // Same gate for the organization card: /dashboard/org-health is admin-only
  // and 403s for everyone else, so an unasked question beats a rejected one.
  const canSeeOrgHealth = permissionsKnown && can('GET', '/dashboard/org-health');
  const canSeePlatformHealth = permissionsKnown && can('GET', '/platform/health');
  const { data: orgHealth, isError: orgHealthFailed } = useOrgHealth(canSeeOrgHealth, windowDays);
  const { data: platformHealth, isError: platformHealthFailed } =
    usePlatformHealth(canSeePlatformHealth);

  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-12 text-muted-foreground">
        <LoaderCircle className="mr-2 h-5 w-5 animate-spin" />
        Loading dashboard...
      </div>
    );
  }

  // Summed from the chart's own buckets, not from `runs_window`. The two
  // cover slightly different spans: `runs_window` is a rolling `now - N days`,
  // while the buckets are UTC calendar days starting at midnight, so a run
  // that finished in the few hours between them counts toward one and not the
  // other. Reading a total off the caption that no bar accounts for is exactly
  // the mismatch this page exists to avoid, so the caption describes the
  // chart. The stat tiles keep using `runs_window`, where a rolling window is
  // the right reading of "in the last 7 days".
  const charted = stats?.run_activity.reduce(
    (totals, day) => ({
      finished: totals.finished + day.succeeded + day.failed + day.cancelled,
      succeeded: totals.succeeded + day.succeeded,
    }),
    { finished: 0, succeeded: 0 },
  );
  const successRate =
    charted && charted.finished > 0
      ? Math.round((charted.succeeded / charted.finished) * 100)
      : null;

  return (
    <div className="space-y-6">
      <PageHeader title="Home">
        {stats && (
          <span
            className="text-xs text-muted-foreground"
            title={`Server time: ${formatDateWithOffset(stats.generated_at)}`}
          >
            Updated {formatDateTime(new Date(dataUpdatedAt).toISOString())}
          </span>
        )}
        <PermissionButton
          requires={{ method: 'POST', path: '/runs' }}
          onClick={() => navigate('/runs/new')}
          className="gap-2"
        >
          <Play className="h-4 w-4" /> New Run
        </PermissionButton>
      </PageHeader>

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'Failed to load dashboard'}
        </div>
      )}

      {stats && (
        <>
          {/* Stat tiles */}
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            {buildStatTiles(stats).map((tile) => (
              <Link
                key={tile.label}
                to={tile.to}
                className="block text-foreground hover:text-foreground"
              >
                <Card className="h-full transition-colors hover:border-primary/40 hover:bg-accent/50">
                  <CardContent className="pt-4">
                    <div className="flex items-center justify-between">
                      <span className="text-sm text-muted-foreground">{tile.label}</span>
                      {tile.icon}
                    </div>
                    <p className="mt-2 text-3xl font-semibold">{tile.value.toLocaleString()}</p>
                    <p className="mt-1 text-xs text-muted-foreground">{tile.caption}</p>
                  </CardContent>
                </Card>
              </Link>
            ))}
          </div>

          <div className="grid gap-6 lg:grid-cols-2">
            <MyWorkCard
              myWork={stats.my_work}
              expiringApprovals={stats.expiring_approvals}
              windowDays={stats.window_days}
            />
            <UpcomingRunsCard upcoming={stats.upcoming_runs} />
          </div>

          <div className="grid gap-6 lg:grid-cols-3">
            {/* Left column: activity + recent runs */}
            <div className="space-y-6 lg:col-span-2">
              <Card>
                <CardHeader className="flex-row flex-wrap items-center justify-between gap-2 space-y-0">
                  <div>
                    <CardTitle className="text-base">Run Activity</CardTitle>
                    {/* Buckets are UTC calendar days; without saying so a
                        reader well east or west of UTC misreads "today". */}
                    <p className="mt-1 text-xs text-muted-foreground">
                      {charted && charted.finished > 0
                        ? `${charted.finished.toLocaleString()} finished · ${successRate}% succeeded · UTC days`
                        : `No finished runs in the last ${stats.window_days} days · UTC days`}
                    </p>
                  </div>
                  <div className="flex items-center gap-1" role="group" aria-label="Time range">
                    {WINDOW_CHOICES.map((choice) => (
                      <Button
                        key={choice.days}
                        size="xs"
                        variant={windowDays === choice.days ? 'secondary' : 'ghost'}
                        aria-pressed={windowDays === choice.days}
                        onClick={() => setWindowDays(choice.days)}
                      >
                        {choice.label}
                      </Button>
                    ))}
                  </div>
                </CardHeader>
                <CardContent>
                  <Suspense
                    fallback={
                      <div className="flex h-44 items-center justify-center text-sm text-muted-foreground">
                        Loading chart...
                      </div>
                    }
                  >
                    <ActivityChart data={stats.run_activity} />
                  </Suspense>
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <CardTitle className="text-base">Run Duration</CardTitle>
                  {/* Its own card, not a second axis on the activity chart:
                      counts and seconds share no scale, and overlaying them
                      would invent crossings that mean nothing. */}
                  <p className="mt-1 text-xs text-muted-foreground">
                    Median and 95th percentile of runs that succeeded · UTC days
                  </p>
                </CardHeader>
                <CardContent>
                  <Suspense
                    fallback={
                      <div className="flex h-36 items-center justify-center text-sm text-muted-foreground">
                        Loading chart...
                      </div>
                    }
                  >
                    <DurationChart data={stats.run_activity} />
                  </Suspense>
                </CardContent>
              </Card>

              <Card>
                <CardHeader className="flex-row items-center justify-between space-y-0">
                  <CardTitle className="text-base">Recent Runs</CardTitle>
                  <Link to="/runs" className="text-sm text-muted-foreground hover:text-foreground">
                    View all
                  </Link>
                </CardHeader>
                <CardContent>
                  {stats.recent_runs.length === 0 ? (
                    <EmptyState
                      title="No runs yet"
                      description="Build a flow and start your first run to see activity here."
                      action={
                        <PermissionButton
                          requires={{ method: 'POST', path: '/flows' }}
                          onClick={() => navigate('/flows/new')}
                        >
                          Create a Flow
                        </PermissionButton>
                      }
                    />
                  ) : (
                    <ul className="divide-y divide-border">
                      {stats.recent_runs.map((run) => (
                        <li key={run.id}>
                          <Link
                            to={`/runs/${run.id}`}
                            className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-md px-2 py-2.5 text-foreground hover:bg-accent/50 hover:text-foreground"
                          >
                            <StatusBadge status={runStatusVariant(run.status)} showDot>
                              {run.status}
                            </StatusBadge>
                            <span className="min-w-0 flex-1">
                              <span className="block truncate font-mono text-sm" title={run.name}>
                                {run.name}
                              </span>
                              <span className="block truncate text-xs text-muted-foreground">
                                {run.flow_name}
                              </span>
                            </span>
                            <span className="text-right text-xs text-muted-foreground">
                              <span className="block">{formatDateTime(run.created_at)}</span>
                              <span className="block">
                                {calculateDuration(run.started_at ?? null, run.finished_at ?? null)}
                              </span>
                            </span>
                          </Link>
                        </li>
                      ))}
                    </ul>
                  )}
                </CardContent>
              </Card>
            </div>

            {/* Right column: resources. The worker fleet used to sit here
                too, but it is a deployment-wide figure that every viewer of
                every tenant saw and none of them could act on; it belongs to
                Platform Health, where the audience owns the fleet. */}
            <div className="space-y-6">
              <Card>
                <CardHeader>
                  <CardTitle className="text-base">Resources</CardTitle>
                </CardHeader>
                <CardContent>
                  <ul className="divide-y divide-border">
                    {buildResourceRows(stats).map((row) => (
                      <li key={row.label}>
                        <Link
                          to={row.to}
                          className="flex items-center gap-3 rounded-md px-2 py-2 text-sm text-foreground hover:bg-accent/50 hover:text-foreground"
                        >
                          <span className="text-muted-foreground">{row.icon}</span>
                          <span className="flex-1">{row.label}</span>
                          {row.caption && (
                            <span className="text-xs text-muted-foreground">{row.caption}</span>
                          )}
                          <span className="font-medium tabular-nums">
                            {row.count.toLocaleString()}
                          </span>
                        </Link>
                      </li>
                    ))}
                  </ul>
                </CardContent>
              </Card>
            </div>
          </div>

          {/* Widening scope, top to bottom: the organization for everyone in
              it, then the organization for the admins who run it, then the
              deployment.

              Each renders three ways, not two. Without the card, a reader who
              is allowed to see it cannot tell "the health service is down"
              from "I am not an admin" — and the first is precisely what a
              health card exists to report. */}
          {canSeeOrgHealth &&
            (orgHealth ? (
              <OrgHealthCard health={orgHealth} />
            ) : orgHealthFailed ? (
              <HealthUnavailable
                title="Org Health"
                subtitle={`Could not load your organization's health over the last ${windowDays}d.`}
              />
            ) : null)}

          {canSeePlatformHealth &&
            (platformHealth ? (
              <PlatformHealthCard health={platformHealth} />
            ) : platformHealthFailed ? (
              <HealthUnavailable
                title="Platform Health"
                subtitle="Could not load deployment health."
              />
            ) : null)}
        </>
      )}
    </div>
  );
}
