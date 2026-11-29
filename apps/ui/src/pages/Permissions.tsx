// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Permissions Page — RBAC editor for API authorization policies.
 *
 * API routes are grouped into `resource:verb` actions, each with a default
 * policy. Precedence: route override > action override > action default.
 * Besides the role policies, an action or route can be set to `disabled`,
 * which refuses every caller until an administrator assigns another policy.
 *
 * Two tabs, persisted in the `?tab=` query param:
 * - Actions (default): every action with its default and effective policy.
 *   Reallocating an action to a policy applies to all of its routes; a warning
 *   marks actions whose routes are still pinned by route overrides. Structural
 *   policies (public/service/custom) are locked. The "Fresh sign-in" column
 *   switches step-up authentication per action: whether its routes need a
 *   sign-in from the last few minutes, in place of the registry's default.
 * - Routes: every API route with its owning action, the policy inherited from
 *   that action and the effective policy. A route override pins one
 *   method+path and wins over its action, so on a pinned row the inherited
 *   column is what a reset would restore. Rows whose policy comes from an
 *   action override show source "action" and are changed on the Actions tab;
 *   only route-level overrides can be reset here.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AlertTriangle, Lock, RotateCcw, LoaderCircle, ShieldCheck } from 'lucide-react';
import {
  listActions,
  listPermissions,
  upsertActionOverride,
  deleteActionOverride,
  upsertPermissionOverride,
  deletePermissionOverride,
  setActionStepUp,
  clearActionStepUp,
} from '../api/client';
import type { ActionRow, PermissionRow, PermissionOverrideUpsertRequest } from '../api/contract';
import { ConfirmDialog, DataTable, Column, EmptyState } from '../components';
import { RowActions, type RowAction } from '../components/RowActions';
import { StatusBadge } from '../components/StatusBadge';
import { PageHeader } from '../layout/PageHeader';
import { CodeCell } from '../lib/table-cells';
import { formatDateTime } from '../lib/formatters';
import { useAuth } from '@/auth';
import { Button } from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { badgeToneClass } from '@/lib/badge-tones';
import { cn } from '@/lib/utils';
import { toast } from 'sonner';

type Policy = PermissionOverrideUpsertRequest['policy'];

type TabType = 'actions' | 'routes';
const DEFAULT_TAB: TabType = 'actions';

function isTabType(value: string | null): value is TabType {
  return value === 'actions' || value === 'routes';
}

/** Override targets, in widening order; `disabled` is the kill switch, last. */
const POLICIES: Policy[] = [
  'viewer',
  'auditor',
  'operator',
  'editor',
  'approver',
  'admin',
  'authenticated',
  'org_member',
  'org_admin',
  'disabled',
];

const DISABLED_POLICY = 'disabled';

function policyBadgeClass(policy: PermissionRow['policy']): string {
  switch (policy) {
    case DISABLED_POLICY:
      return badgeToneClass('rose');
    case 'viewer':
      return badgeToneClass('sky');
    case 'auditor':
      return badgeToneClass('cyan');
    case 'operator':
      return badgeToneClass('violet');
    case 'editor':
      return badgeToneClass('fuchsia');
    case 'approver':
      return badgeToneClass('amber');
    case 'admin':
    case 'org_admin':
      return badgeToneClass('red');
    case 'org_member':
      return badgeToneClass('teal');
    case 'authenticated':
      return badgeToneClass('emerald');
    default:
      return 'border-border bg-muted text-muted-foreground';
  }
}

function methodBadgeClass(method: PermissionRow['method']): string {
  switch (method) {
    case 'GET':
      return badgeToneClass('blue');
    case 'POST':
      return badgeToneClass('green');
    case 'PUT':
      return badgeToneClass('amber');
    case 'PATCH':
      return badgeToneClass('violet');
    case 'DELETE':
      return badgeToneClass('red');
    case 'OPTIONS':
      return 'border-border bg-muted text-muted-foreground';
    default:
      return 'border-border bg-muted text-muted-foreground';
  }
}

function MethodBadge({ method }: { method: PermissionRow['method'] }) {
  return (
    <Badge
      variant="outline"
      className={cn('h-6 rounded-md px-2 py-0 font-mono text-xs', methodBadgeClass(method))}
    >
      {method}
    </Badge>
  );
}

function PolicyBadge({ policy }: { policy: PermissionRow['policy'] }) {
  return (
    <Badge
      variant="outline"
      className={cn('h-6 rounded-md px-2 py-0 font-medium text-xs', policyBadgeClass(policy))}
    >
      {policy}
    </Badge>
  );
}

/**
 * Policy picker for editable rows; the change is confirmed by the caller.
 *
 * Offers exactly the policies the API would accept for this row
 * (`assignable_policies`), so the list never contains an option whose save
 * fails — a target-org policy on a route without an `{org_ref}` parameter, or
 * `disabled` on something the console needs to recover. Older responses that
 * omit the field fall back to the full list.
 */
function PolicySelect({
  value,
  assignable,
  onChange,
}: {
  value: PermissionRow['policy'];
  assignable: string[] | undefined;
  onChange: (policy: Policy) => void;
}) {
  const options = assignable?.length ? POLICIES.filter((p) => assignable.includes(p)) : POLICIES;
  return (
    <Select
      value={value}
      onValueChange={(v: string) => {
        if (v && v !== value) onChange(v as Policy);
      }}
    >
      <SelectTrigger
        className={cn(
          'h-8 w-[160px] border font-medium text-xs capitalize',
          policyBadgeClass(value),
        )}
      >
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {options.map((p) => (
          <SelectItem key={p} value={p}>
            {p}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

/** Structural policies (public/service/custom) and pinned actions cannot be reallocated. */
function LockedPolicy({ policy }: { policy: PermissionRow['policy'] }) {
  return (
    <div className="flex items-center gap-2">
      <PolicyBadge policy={policy} />
      <Lock className="h-4 w-4 text-muted-foreground" />
    </div>
  );
}

/**
 * What a route receives from its action: the action override when one is in
 * force, otherwise the action's registry default. A route override wins over
 * this, so on a pinned row it is the policy a reset would restore.
 */
function InheritedPolicy({ row }: { row: PermissionRow }) {
  if (!row.action) return <span className="text-muted-foreground">—</span>;
  const reallocated = row.inherited_policy !== row.yaml_default_policy;
  return (
    <Tooltip>
      {/* span: Badge does not forward refs, and Radix needs the anchor. */}
      <TooltipTrigger asChild>
        <span className="inline-flex cursor-help">
          <PolicyBadge policy={row.inherited_policy} />
        </span>
      </TooltipTrigger>
      <TooltipContent>
        {reallocated
          ? `${row.action} is reallocated to ${row.inherited_policy}; its default is ${row.yaml_default_policy}`
          : `Default policy of ${row.action}`}
      </TooltipContent>
    </Tooltip>
  );
}

/** Split an ActionRow route ("METHOD path") into its parts. */
function splitRoute(route: string): { method: PermissionRow['method']; path: string } {
  const idx = route.indexOf(' ');
  if (idx === -1) return { method: route as PermissionRow['method'], path: '' };
  return {
    method: route.slice(0, idx) as PermissionRow['method'],
    path: route.slice(idx + 1),
  };
}

function formatUpdated(row: { updated_at?: string | null; updated_by?: string | null }): string {
  if (!row.updated_at) return '—';
  return `${formatDateTime(row.updated_at)} ${row.updated_by ?? ''}`.trim();
}

/**
 * Route-count badge that opens the action's route list. The list marks the
 * routes a route override pins, and the ones that ask for a fresh sign-in as
 * things stand, so "Default (1 of 4)" in the Fresh sign-in column can be read
 * off here.
 */
function RouteListPopover({ row, pinnedRoutes }: { row: ActionRow; pinnedRoutes: Set<string> }) {
  const routes = row.routes ?? [];
  const asking = new Set(row.step_up_routes ?? []);
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          size="xs"
          className="font-normal"
          aria-label={`Show ${routes.length} route(s) of ${row.action}`}
        >
          <Badge variant="secondary" className="h-4 px-1.5 text-[10px]">
            {routes.length}
          </Badge>
          {routes.length === 1 ? 'route' : 'routes'}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-auto max-w-[560px] p-2">
        {routes.length === 0 ? (
          <p className="px-1 text-xs text-muted-foreground">No routes are mapped to this action.</p>
        ) : (
          <ul className="max-h-72 space-y-1 overflow-y-auto">
            {routes.map((route) => {
              const { method, path } = splitRoute(route);
              return (
                <li key={route} className="flex items-center gap-2 text-xs">
                  <MethodBadge method={method} />
                  <code className="font-mono">{path}</code>
                  {pinnedRoutes.has(route) && (
                    <Badge
                      variant="outline"
                      className={cn('h-5 px-1.5 text-[10px]', badgeToneClass('amber'))}
                    >
                      route override
                    </Badge>
                  )}
                  {asking.has(route) && (
                    <Badge
                      variant="outline"
                      className={cn('h-5 gap-1 px-1.5 text-[10px]', badgeToneClass('amber'))}
                    >
                      <ShieldCheck className="h-3 w-3" />
                      fresh sign-in
                    </Badge>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </PopoverContent>
    </Popover>
  );
}

/** The step-up choice for an action: the registry's default, always, or never. */
type StepUpChoice = 'default' | 'on' | 'off';

function stepUpChoice(row: ActionRow): StepUpChoice {
  if (row.step_up_override === true) return 'on';
  if (row.step_up_override === false) return 'off';
  return 'default';
}

/**
 * What the registry's default means for this action: on how many of its
 * routes it asks, as "Default (1 of 3)".
 */
function stepUpDefaultLabel(row: ActionRow): string {
  const marked = row.step_up_default_routes?.length ?? 0;
  const total = row.routes?.length ?? 0;
  if (marked === 0) return 'Default (none)';
  if (marked === total) return 'Default (all)';
  return `Default (${marked} of ${total})`;
}

/**
 * Whether an action asks for a fresh sign-in (step-up authentication).
 *
 * "Required" asks on every route of the action that changes something;
 * "Not required" asks on none; "Default" is what the registry declares. The
 * change is confirmed by the caller.
 */
function StepUpSelect({
  row,
  onChange,
}: {
  row: ActionRow;
  onChange: (choice: StepUpChoice) => void;
}) {
  const value = stepUpChoice(row);
  const asks = (row.step_up_routes?.length ?? 0) > 0;
  return (
    <Select
      value={value}
      onValueChange={(v: string) => {
        if (v && v !== value) onChange(v as StepUpChoice);
      }}
    >
      <SelectTrigger
        aria-label={`Fresh sign-in for ${row.action}`}
        className={cn(
          'h-8 w-[150px] border text-xs font-medium',
          asks ? badgeToneClass('amber') : 'border-border bg-muted text-muted-foreground',
        )}
      >
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="default">{stepUpDefaultLabel(row)}</SelectItem>
        <SelectItem value="on">Required</SelectItem>
        <SelectItem value="off">Not required</SelectItem>
      </SelectContent>
    </Select>
  );
}

/** Step-up for an action that cannot be switched: what the registry declares, locked. */
function LockedStepUp({ row }: { row: ActionRow }) {
  const asks = (row.step_up_routes?.length ?? 0) > 0;
  if (!asks) return <span className="text-muted-foreground">—</span>;
  return (
    <div className="flex items-center gap-2">
      <Badge
        variant="outline"
        className={cn('h-6 rounded-md px-2 py-0 text-xs font-medium', badgeToneClass('amber'))}
      >
        Required
      </Badge>
      <Lock className="h-4 w-4 text-muted-foreground" />
    </div>
  );
}

type PendingStepUp = { row: ActionRow; choice: StepUpChoice };

function describeStepUp({ row, choice }: PendingStepUp): string {
  if (choice === 'on') {
    return `Ask for a fresh sign-in before ${row.action}? Every route of the action that changes something will need a sign-in from the last few minutes; the web app asks the user to sign in again. Personal access tokens and service accounts are refused on those routes.`;
  }
  if (choice === 'off') {
    return `Stop asking for a fresh sign-in before ${row.action}? Its routes can then be called from any session that is still open.`;
  }
  const marked = row.step_up_default_routes?.length ?? 0;
  const restored =
    marked > 0
      ? `${marked} of its ${row.routes?.length ?? 0} route(s) ask for a fresh sign-in by default.`
      : 'By default it does not ask for a fresh sign-in.';
  return `Return ${row.action} to its default? ${restored}`;
}

type PendingChange =
  | { kind: 'action'; row: ActionRow; newPolicy: Policy }
  | { kind: 'route'; row: PermissionRow; newPolicy: Policy };

type ResetTarget = { kind: 'action'; row: ActionRow } | { kind: 'route'; row: PermissionRow };

/**
 * Extra warning appended when the target policy is the kill switch.
 *
 * A route override still wins over a disabled action, so when some of the
 * action's routes are pinned the refusal covers only the rest of them.
 */
function disabledWarning(newPolicy: Policy, pinnedRoutes = 0): string {
  if (newPolicy !== DISABLED_POLICY) return '';
  const scope = pinnedRoutes > 0 ? ' on every route that is not pinned' : '';
  return ` Every caller is refused${scope}, platform admins included, until an administrator assigns another policy here.`;
}

function describeChange(change: PendingChange): string {
  if (change.kind === 'action') {
    const { row, newPolicy } = change;
    const routeCount = row.routes?.length ?? 0;
    const pinned =
      row.route_override_count > 0
        ? ` ${row.route_override_count} route override(s) keep pinning their routes and are not affected.`
        : '';
    const verb = newPolicy === DISABLED_POLICY ? 'Disable action' : 'Reallocate action';
    const target =
      newPolicy === DISABLED_POLICY
        ? `${row.action} (currently ${row.policy})`
        : `${row.action} from ${row.policy} to ${newPolicy}`;
    return `${verb} ${target}? This applies to all ${routeCount} route(s) of the action.${pinned}${disabledWarning(newPolicy, row.route_override_count)}`;
  }
  const { row, newPolicy } = change;
  const lead =
    newPolicy === DISABLED_POLICY
      ? `Disable ${row.method} ${row.path} (currently ${row.policy})?`
      : `Change ${row.method} ${row.path} policy from ${row.policy} to ${newPolicy}?`;
  return `${lead} This pins the route and wins over its action${row.action ? ` (${row.action})` : ''}.${disabledWarning(newPolicy)}`;
}

function describeReset(target: ResetTarget): string {
  if (target.kind === 'action') {
    return `Revert action ${target.row.action} to its default policy (${target.row.default_policy})?`;
  }
  const { row } = target;
  // The route falls back to what its action hands down, which is the action
  // override when one is in force — not necessarily the registry default.
  const restored =
    row.inherited_policy === row.yaml_default_policy
      ? `default policy is ${row.yaml_default_policy}`
      : `it is currently reallocated to ${row.inherited_policy} (default ${row.yaml_default_policy})`;
  return `Remove the route override for ${row.method} ${row.path}? The route follows its action${row.action ? ` (${row.action})` : ''} again; ${restored}.`;
}

export default function Permissions() {
  const requestIdRef = useRef(0);
  const [searchParams, setSearchParams] = useSearchParams();
  const [actions, setActions] = useState<ActionRow[]>([]);
  const [routes, setRoutes] = useState<PermissionRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [actionOverrideCount, setActionOverrideCount] = useState(0);
  const [routeOverrideCount, setRouteOverrideCount] = useState(0);

  const [pendingChange, setPendingChange] = useState<PendingChange | null>(null);
  const [resetTarget, setResetTarget] = useState<ResetTarget | null>(null);
  const [pendingStepUp, setPendingStepUp] = useState<PendingStepUp | null>(null);
  const [actionLoading, setActionLoading] = useState(false);

  const requestedTab = searchParams.get('tab');
  const activeTab: TabType = isTabType(requestedTab) ? requestedTab : DEFAULT_TAB;

  const setActiveTab = (value: string) => {
    setSearchParams((current) => {
      const next = new URLSearchParams(current);
      if (value === DEFAULT_TAB) {
        next.delete('tab');
      } else {
        next.set('tab', value);
      }
      return next;
    });
  };

  const load = useCallback(async () => {
    const requestId = ++requestIdRef.current;
    setLoading(true);
    try {
      const [actionsRes, routesRes] = await Promise.all([listActions(), listPermissions()]);
      if (requestId !== requestIdRef.current) return;
      setActions(actionsRes.items || []);
      setActionOverrideCount(actionsRes.override_count || 0);
      setRoutes(routesRes.items || []);
      setRouteOverrideCount(routesRes.override_count || 0);
      setError(null);
    } catch (err) {
      if (requestId !== requestIdRef.current) return;
      setError(err instanceof Error ? err.message : 'Failed to load permissions');
    } finally {
      if (requestId === requestIdRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  // Actions grouped by resource (then verb) so a resource's actions sit together.
  const sortedActions = useMemo(
    () =>
      [...actions].sort(
        (a, b) => a.resource.localeCompare(b.resource) || a.verb.localeCompare(b.verb),
      ),
    [actions],
  );

  // "METHOD path" keys of routes pinned by a route override, to mark them in
  // the action's route list.
  const pinnedRoutes = useMemo(
    () => new Set(routes.filter((r) => r.is_overridden).map((r) => `${r.method} ${r.path}`)),
    [routes],
  );

  const onConfirmChange = async () => {
    if (!pendingChange) return;
    setActionLoading(true);
    try {
      if (pendingChange.kind === 'action') {
        await upsertActionOverride({
          action: pendingChange.row.action,
          policy: pendingChange.newPolicy,
        });
        toast.success('Action override saved');
      } else {
        await upsertPermissionOverride({
          method: pendingChange.row.method,
          path: pendingChange.row.path,
          policy: pendingChange.newPolicy,
        });
        toast.success('Permission override saved');
      }
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to save override');
    } finally {
      setActionLoading(false);
      setPendingChange(null);
    }
  };

  const onConfirmReset = async () => {
    if (!resetTarget) return;
    setActionLoading(true);
    try {
      if (resetTarget.kind === 'action') {
        await deleteActionOverride({ action: resetTarget.row.action });
        toast.success('Action override reset');
      } else {
        await deletePermissionOverride({
          method: resetTarget.row.method,
          path: resetTarget.row.path,
        });
        toast.success('Permission override reset');
      }
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to reset override');
    } finally {
      setActionLoading(false);
      setResetTarget(null);
    }
  };

  const onConfirmStepUp = async () => {
    if (!pendingStepUp) return;
    setActionLoading(true);
    try {
      const { row, choice } = pendingStepUp;
      if (choice === 'default') {
        await clearActionStepUp(row.action);
      } else {
        await setActionStepUp({ action: row.action, required: choice === 'on' });
      }
      toast.success('Fresh sign-in setting saved');
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to save the fresh sign-in setting');
    } finally {
      setActionLoading(false);
      setPendingStepUp(null);
    }
  };

  const stepUpOverrideCount = useMemo(
    () =>
      actions.filter((a) => a.step_up_override !== null && a.step_up_override !== undefined).length,
    [actions],
  );

  const { hasRole } = useAuth();

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Settings." />;
  }

  const actionColumns: Column<ActionRow>[] = [
    {
      id: 'resource',
      header: 'Resource',
      accessor: (r) => <span className="text-sm">{r.resource}</span>,
      sortValue: (r) => r.resource,
      filterValue: (r) => r.resource,
      filterType: 'select',
      className: 'w-[160px]',
    },
    {
      id: 'action',
      header: 'Action',
      accessor: (r) => <CodeCell>{r.action}</CodeCell>,
      sortValue: (r) => r.action,
      filterValue: (r) => r.action,
      className: 'w-[220px]',
    },
    {
      id: 'description',
      header: 'Description',
      accessor: (r) => <span className="text-sm text-muted-foreground">{r.description}</span>,
      sortValue: (r) => r.description,
      filterValue: (r) => r.description,
    },
    {
      id: 'routes',
      header: 'Routes',
      accessor: (r) => (
        <div className="flex items-center gap-2">
          <RouteListPopover row={r} pinnedRoutes={pinnedRoutes} />
          {r.route_override_count > 0 && (
            <Tooltip>
              <TooltipTrigger asChild>
                <span
                  className="inline-flex text-amber-500"
                  aria-label={`${r.route_override_count} route override(s) pin routes of this action`}
                >
                  <AlertTriangle className="h-4 w-4" />
                </span>
              </TooltipTrigger>
              <TooltipContent>
                {r.route_override_count} route override(s) pin routes of this action
              </TooltipContent>
            </Tooltip>
          )}
        </div>
      ),
      sortValue: (r) => r.routes?.length ?? 0,
      filterValue: (r) => (r.routes ?? []).join(' '),
      className: 'w-[140px]',
    },
    {
      id: 'default_policy',
      header: 'Default policy',
      accessor: (r) => <PolicyBadge policy={r.default_policy} />,
      sortValue: (r) => r.default_policy,
      filterValue: (r) => r.default_policy,
      filterType: 'select',
      className: 'w-[150px]',
    },
    {
      id: 'policy',
      header: 'Policy',
      accessor: (r) =>
        r.editable ? (
          <PolicySelect
            value={r.policy}
            assignable={r.assignable_policies}
            onChange={(newPolicy) => setPendingChange({ kind: 'action', row: r, newPolicy })}
          />
        ) : (
          <LockedPolicy policy={r.policy} />
        ),
      sortValue: (r) => r.policy,
      filterValue: (r) => r.policy,
      className: 'w-[200px]',
    },
    {
      id: 'step_up',
      header: 'Fresh sign-in',
      accessor: (r) =>
        r.step_up_editable ? (
          <StepUpSelect row={r} onChange={(choice) => setPendingStepUp({ row: r, choice })} />
        ) : (
          <LockedStepUp row={r} />
        ),
      sortValue: (r) => r.step_up_routes?.length ?? 0,
      filterValue: (r) => ((r.step_up_routes?.length ?? 0) > 0 ? 'required' : 'not required'),
      filterType: 'select',
      className: 'w-[170px]',
    },
    {
      id: 'source',
      header: 'Source',
      accessor: (r) => (
        <StatusBadge status={r.source === 'override' ? 'active' : 'default'}>
          {r.source}
        </StatusBadge>
      ),
      sortValue: (r) => r.source,
      filterValue: (r) => r.source,
      filterType: 'select',
      className: 'w-[120px]',
    },
    {
      id: 'updated',
      header: 'Updated',
      accessor: (r) => formatUpdated(r),
      sortValue: (r) => r.updated_at || '',
      filterValue: (r) => `${r.updated_at || ''} ${r.updated_by || ''}`.trim(),
      className: 'w-[200px]',
    },
    {
      id: 'actions',
      header: 'Actions',
      accessor: (r) => {
        const rowActions: RowAction[] = r.is_overridden
          ? [
              {
                label: 'Reset',
                icon: <RotateCcw className="h-4 w-4" />,
                onClick: () => setResetTarget({ kind: 'action', row: r }),
              },
            ]
          : [];
        return <RowActions actions={rowActions} />;
      },
      className: 'w-[120px]',
      sortable: false,
      filterable: false,
    },
  ];

  const routeColumns: Column<PermissionRow>[] = [
    {
      id: 'method',
      header: 'Method',
      accessor: (r) => <MethodBadge method={r.method} />,
      sortValue: (r) => r.method,
      filterValue: (r) => r.method,
      filterType: 'select',
      className: 'w-[110px]',
    },
    {
      id: 'path',
      header: 'Path',
      accessor: (r) => <CodeCell>{r.path}</CodeCell>,
      sortValue: (r) => r.path,
      filterValue: (r) => r.path,
    },
    {
      id: 'action',
      header: 'Action',
      accessor: (r) => (r.action ? <CodeCell>{r.action}</CodeCell> : '—'),
      sortValue: (r) => r.action ?? '',
      filterValue: (r) => r.action ?? '',
      className: 'w-[220px]',
    },
    {
      id: 'inherited_policy',
      header: 'Inherited policy',
      accessor: (r) => <InheritedPolicy row={r} />,
      sortValue: (r) => r.inherited_policy,
      filterValue: (r) => r.inherited_policy,
      filterType: 'select',
      className: 'w-[150px]',
    },
    {
      id: 'policy',
      header: 'Policy',
      accessor: (r) =>
        r.editable ? (
          <PolicySelect
            value={r.policy}
            assignable={r.assignable_policies}
            onChange={(newPolicy) => setPendingChange({ kind: 'route', row: r, newPolicy })}
          />
        ) : (
          <LockedPolicy policy={r.policy} />
        ),
      sortValue: (r) => r.policy,
      filterValue: (r) => r.policy,
      className: 'w-[200px]',
    },
    {
      id: 'source',
      header: 'Source',
      accessor: (r) => {
        if (r.source === 'action_override') {
          return (
            <Tooltip>
              {/* span: StatusBadge does not forward refs, and Radix needs the anchor. */}
              <TooltipTrigger asChild>
                <span className="inline-flex cursor-help">
                  <StatusBadge status="running">action</StatusBadge>
                </span>
              </TooltipTrigger>
              <TooltipContent>
                Policy comes from the action override; change it on the Actions tab
              </TooltipContent>
            </Tooltip>
          );
        }
        return (
          <StatusBadge status={r.source === 'override' ? 'active' : 'default'}>
            {r.source}
          </StatusBadge>
        );
      },
      sortValue: (r) => r.source,
      filterValue: (r) => (r.source === 'action_override' ? 'action' : r.source),
      filterType: 'select',
      className: 'w-[120px]',
    },
    {
      id: 'updated',
      header: 'Updated',
      accessor: (r) => formatUpdated(r),
      sortValue: (r) => r.updated_at || '',
      filterValue: (r) => `${r.updated_at || ''} ${r.updated_by || ''}`.trim(),
      className: 'w-[260px]',
    },
    {
      id: 'actions',
      header: 'Actions',
      accessor: (r) => {
        const rowActions: RowAction[] = r.is_overridden
          ? [
              {
                label: 'Reset',
                icon: <RotateCcw className="h-4 w-4" />,
                onClick: () => setResetTarget({ kind: 'route', row: r }),
              },
            ]
          : [];
        return <RowActions actions={rowActions} />;
      },
      className: 'w-[120px]',
      sortable: false,
      filterable: false,
    },
  ];

  const loadingState = (
    <div className="flex items-center justify-center py-8 text-muted-foreground">
      <LoaderCircle className="mr-2 h-5 w-5 animate-spin" />
      Loading permissions...
    </div>
  );

  return (
    <div>
      <PageHeader title="Permissions" backTo={{ label: 'Settings', to: '/settings' }}>
        <Badge variant="secondary">{actionOverrideCount} action overrides</Badge>
        <Badge variant="secondary">{routeOverrideCount} route overrides</Badge>
        <Badge variant="secondary">{stepUpOverrideCount} sign-in overrides</Badge>
      </PageHeader>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
          <Button className="ml-4" size="sm" onClick={() => load()}>
            Retry
          </Button>
        </div>
      )}

      <Tabs value={activeTab} onValueChange={setActiveTab} className="space-y-4">
        <TabsList aria-label="Permission sections">
          <TabsTrigger value="actions">Actions</TabsTrigger>
          <TabsTrigger value="routes">Routes</TabsTrigger>
        </TabsList>

        <TabsContent value="actions">
          <Card>
            <CardContent className="pt-6">
              <p className="mb-4 text-sm text-muted-foreground">
                Each action groups the API routes of one resource and verb. Allocating an action to
                a policy applies to every route of the action unless a route override pins a route
                on the Routes tab. Allocating it to <span className="font-mono">disabled</span>{' '}
                turns every route of the action off until another policy is assigned here.{' '}
                <span className="font-medium">Fresh sign-in</span> sets whether the action needs a
                sign-in from the last few minutes: <span className="font-medium">Required</span>{' '}
                asks on every route that changes something, and refuses access tokens and service
                accounts there.
              </p>
              {loading ? (
                loadingState
              ) : sortedActions.length === 0 ? (
                <EmptyState title="No actions" description="No RBAC actions available." />
              ) : (
                <DataTable
                  columns={actionColumns}
                  data={sortedActions}
                  keyAccessor={(r) => r.action}
                />
              )}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="routes">
          <Card>
            <CardContent className="pt-6">
              <p className="mb-4 text-sm text-muted-foreground">
                A route override pins one method and path and wins over its action. Routes whose
                policy comes from an action override are changed on the Actions tab. Setting a route
                to <span className="font-mono">disabled</span> refuses every caller until it is
                assigned another policy here.
              </p>
              {loading ? (
                loadingState
              ) : routes.length === 0 ? (
                <EmptyState title="No permissions" description="No permissions available." />
              ) : (
                <DataTable
                  columns={routeColumns}
                  data={routes}
                  keyAccessor={(r) => `${r.method}|${r.path}`}
                />
              )}
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>

      {/* Confirm change dialog */}
      <ConfirmDialog
        open={pendingChange !== null}
        onOpenChange={(open) => !open && setPendingChange(null)}
        title="Confirm permission change"
        description={pendingChange ? describeChange(pendingChange) : ''}
        confirmLabel="Change Policy"
        onConfirm={onConfirmChange}
        loading={actionLoading}
      />

      {/* Confirm fresh sign-in change */}
      <ConfirmDialog
        open={pendingStepUp !== null}
        onOpenChange={(open) => !open && setPendingStepUp(null)}
        title="Confirm fresh sign-in change"
        description={pendingStepUp ? describeStepUp(pendingStepUp) : ''}
        confirmLabel="Save"
        onConfirm={onConfirmStepUp}
        loading={actionLoading}
      />

      {/* Confirm reset dialog */}
      <ConfirmDialog
        open={resetTarget !== null}
        onOpenChange={(open) => !open && setResetTarget(null)}
        title="Reset permission override"
        description={resetTarget ? describeReset(resetTarget) : ''}
        confirmLabel="Reset Override"
        onConfirm={onConfirmReset}
        loading={actionLoading}
        variant="destructive"
      />
    </div>
  );
}
