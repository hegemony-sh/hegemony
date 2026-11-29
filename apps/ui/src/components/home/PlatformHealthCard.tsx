// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * PlatformHealthCard - deployment-wide health, shown only to platform admins.
 *
 * Everything above it on the Home page is scoped to the caller's active
 * organization; this section is the one place that spans the whole
 * deployment, so it is deliberately labelled as such.
 *
 * Cross-tenant figures are bare counts, with one deliberate exception: the
 * "Busiest organizations" table names organizations, so a platform admin can
 * tell which tenant is busy or failing. That discloses no more than GET
 * /orgs already does for this audience. Individual run, flow, and resource
 * names never cross the boundary.
 */

import { Link } from 'react-router-dom';
import {
  AlertTriangle,
  Boxes,
  CheckCircle2,
  Database,
  HardDrive,
  Key,
  Layers,
  Server,
  Workflow,
  XCircle,
} from 'lucide-react';

import type { PlatformHealth } from '@/api/contract';
import { HealthMetric as Metric } from '@/components/home/HealthMetric';
import { StatusBadge } from '@/components/StatusBadge';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { formatDuration } from '@/lib/formatters';

const OVERALL: Record<
  PlatformHealth['status'],
  { badge: 'success' | 'cancelled' | 'failed'; label: string }
> = {
  healthy: { badge: 'success', label: 'Healthy' },
  degraded: { badge: 'cancelled', label: 'Degraded' },
  unhealthy: { badge: 'failed', label: 'Unhealthy' },
};

function SubsystemRow({
  icon,
  label,
  status,
  detail,
}: {
  icon: React.ReactNode;
  label: string;
  status: 'healthy' | 'unhealthy';
  detail?: string | null;
}) {
  const healthy = status === 'healthy';
  return (
    <div className="flex items-start gap-3 py-2">
      <span className="mt-0.5 text-muted-foreground">{icon}</span>
      <span className="flex-1">
        <span className="block text-sm">{label}</span>
        {!healthy && detail && (
          <span className="block truncate text-xs text-muted-foreground" title={detail}>
            {detail}
          </span>
        )}
      </span>
      {healthy ? (
        <CheckCircle2 className="h-4 w-4 shrink-0 text-green-400" />
      ) : (
        <XCircle className="h-4 w-4 shrink-0 text-red-400" />
      )}
    </div>
  );
}

export function PlatformHealthCard({ health }: { health: PlatformHealth }) {
  const overall = OVERALL[health.status];
  const { maintenance, workers, organizations, runs, inventory_sync: inventorySync } = health;
  // Older API responses carry no list; treat that as none out of step.
  const outOfStep = workers.out_of_step ?? [];

  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0">
        <div>
          <CardTitle className="text-base">Platform Health</CardTitle>
          <p className="mt-1 text-xs text-muted-foreground">
            Whole deployment, across all organizations &middot; platform admins only
          </p>
        </div>
        <StatusBadge status={overall.badge} showDot>
          {overall.label}
        </StatusBadge>
      </CardHeader>
      <CardContent>
        <div className="grid gap-6 md:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6">
          <div>
            <p className="mb-1 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              Subsystems
            </p>
            <div className="divide-y divide-border">
              <SubsystemRow
                icon={<Database className="h-4 w-4" />}
                label="Database"
                status={health.subsystems.database.status}
                detail={health.subsystems.database.detail}
              />
              <SubsystemRow
                icon={<Workflow className="h-4 w-4" />}
                label="Temporal"
                status={health.subsystems.temporal.status}
                detail={health.subsystems.temporal.detail}
              />
              <SubsystemRow
                icon={<Key className="h-4 w-4" />}
                label="Secrets"
                status={health.subsystems.secrets.status}
                detail={health.subsystems.secrets.detail}
              />
              <SubsystemRow
                icon={<HardDrive className="h-4 w-4" />}
                label="Object storage"
                status={health.subsystems.object_storage.status}
                detail={health.subsystems.object_storage.detail}
              />
            </div>
          </div>

          <div>
            <p className="mb-3 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              Workers
            </p>
            <div className="flex gap-6">
              <Metric value={workers.online} label="online" />
              <Metric value={workers.stale} label="stale" tone="warn" />
              <Metric value={outOfStep.length} label="out of step" tone="warn" />
            </div>
            <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
              <Server className="h-3.5 w-3.5" />
              {workers.assigned_runs.toLocaleString()} run(s) pinned
            </p>
            {outOfStep.length > 0 && (
              <p
                className="mt-2 flex items-start gap-1.5 text-xs text-foreground"
                title={`Another build than the API, a step handler missing, or neither reported: ${outOfStep.join(', ')}`}
              >
                {/* The icon carries the warning colour; the names stay in the
                    foreground colour, which is readable in both themes. */}
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning" />
                <span className="truncate">Out of step with the API: {outOfStep.join(', ')}</span>
              </p>
            )}
          </div>

          <div>
            <p className="mb-3 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              Maintenance Jobs
            </p>
            <div className="flex gap-6">
              <Metric value={maintenance.healthy + maintenance.running} label="healthy" />
              <Metric value={maintenance.attention.length} label="need attention" tone="bad" />
            </div>
            {maintenance.attention.length > 0 && (
              <Link
                to="/settings/maintenance"
                className="mt-2 flex items-start gap-1.5 text-xs text-yellow-400 hover:text-yellow-300"
                title={maintenance.attention.join(', ')}
              >
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span className="truncate">{maintenance.attention.join(', ')}</span>
              </Link>
            )}
          </div>

          <div>
            <p className="mb-3 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              Fleet Load
            </p>
            <div className="flex gap-6">
              <Metric value={runs.active_runs} label="active runs" />
              <Metric value={runs.failed_24h} label="failed (24h)" tone="bad" />
            </div>
            <p className="mt-2 text-xs text-muted-foreground">
              {organizations.active.toLocaleString()} of {organizations.total.toLocaleString()}{' '}
              org(s) active
            </p>
          </div>

          <div>
            <p className="mb-3 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              Task Queue
            </p>
            {health.task_queue.reachable ? (
              <>
                <div className="flex gap-6">
                  <Metric
                    value={health.task_queue.workflow_backlog + health.task_queue.activity_backlog}
                    label="backlog"
                    tone="warn"
                  />
                  <Metric value={health.task_queue.workflow_pollers} label="pollers" />
                </div>
                <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
                  <Layers className="h-3.5 w-3.5" />
                  {health.task_queue.oldest_backlog_seconds > 0
                    ? `oldest waiting ${formatDuration(health.task_queue.oldest_backlog_seconds)}`
                    : 'nothing waiting'}
                </p>
              </>
            ) : (
              <p className="text-sm text-muted-foreground">Queue stats unavailable.</p>
            )}
          </div>

          <div>
            <p className="mb-3 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              Inventory Sync
            </p>
            <div className="flex gap-6">
              <Metric value={inventorySync.ok} label="in sync" />
              <Metric value={inventorySync.failing} label="failing" tone="bad" />
            </div>
            <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
              <Boxes className="h-3.5 w-3.5" />
              {inventorySync.overdue} overdue &middot; {inventorySync.never_synced} never synced
            </p>
          </div>
        </div>

        {health.organizations_usage.length > 1 && (
          <div className="mt-6">
            <p className="mb-2 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              Busiest organizations
            </p>
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-border text-left text-xs text-muted-foreground">
                    <th scope="col" className="py-1.5 pr-4 font-medium">
                      Organization
                    </th>
                    <th scope="col" className="py-1.5 pr-4 text-right font-medium">
                      Active runs
                    </th>
                    <th scope="col" className="py-1.5 text-right font-medium">
                      Failed (24h)
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {health.organizations_usage.map((org) => (
                    <tr key={org.org_id} className="border-b border-border last:border-0">
                      <td className="py-1.5 pr-4">
                        {org.name}
                        {!org.is_active && (
                          <span className="ml-2 text-xs text-muted-foreground">(inactive)</span>
                        )}
                      </td>
                      <td className="py-1.5 pr-4 text-right tabular-nums">{org.active_runs}</td>
                      <td
                        className={
                          org.failed_24h > 0
                            ? 'py-1.5 text-right tabular-nums text-red-400'
                            : 'py-1.5 text-right tabular-nums'
                        }
                      >
                        {org.failed_24h}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
