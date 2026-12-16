// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * InventoryProviderDetail - one inventory provider's config, sync history, and
 * actions.
 *
 * Test and sync are mutations that talk to the external system on request.
 * Sync history is what makes a provider debuggable: per-run counts and the
 * error message, if any, rather than a single last-status flag.
 */

import { Fragment, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Boxes, History, Pencil, PlugZap, RefreshCw, Telescope, Trash2 } from 'lucide-react';

import {
  deleteInventoryProvider,
  getInventoryProvider,
  listInventoryProviderInventorySummaries,
  listInventoryProviderSyncHistory,
  listInventoryProviderTypes,
  discoverInventoryProviderObjectTypes,
  testInventoryProviderConnection,
  triggerInventoryProviderSync,
} from '@/api/client';
import type { InventorySyncHistoryItem } from '@/api/contract';
import {
  useInventoryObjectTypeCounts,
  useInventoryObjectTypes,
} from '@/api/hooks/inventoryObjects';
import { useAuth } from '@/auth';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { ObjectTypeCoverage } from '@/components/inventory-providers/ObjectTypeCoverage';
import { ProviderConfigView } from '@/components/inventory-providers/ProviderConfigView';
import { RecentSyncRuns } from '@/components/inventory-providers/RecentSyncRuns';
import { SyncTimeline } from '@/components/inventory-providers/SyncTimeline';
import { RowActions } from '@/components/RowActions';
import { StatusBadge } from '@/components/StatusBadge';
import { Badge } from '@/components/ui/badge';
import { PermissionButton } from '@/components/PermissionButton';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
import { Label } from '@/components/ui/label';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset, formatTimeAgo } from '@/lib/formatters';
import {
  describeNextSync,
  describeProviderHealth,
  describeSyncInterval,
  describeSyncStatus,
  isConnectionTestStale,
  syncRunChanged,
} from '@/lib/inventorySync';

type ActionMessage = {
  tone: 'success' | 'warning' | 'error';
  text: string;
  details?: ConnectionDetail[];
};

type ConnectionDetail = { label: string; value: string };

/**
 * A connection test's `safe_details` as rows to show under the result.
 *
 * The contents belong to the provider: core does not know what a NetBox release or a
 * Git revision is, only that the provider said this much was safe to display. So the
 * shape is rendered generically rather than interpreted -- a scalar becomes one row, a
 * flat object or list becomes one row listing its entries, and anything deeper is left
 * out rather than guessed at.
 */
function connectionDetails(safeDetails: unknown): ConnectionDetail[] {
  if (!safeDetails || typeof safeDetails !== 'object' || Array.isArray(safeDetails)) return [];
  const rows: ConnectionDetail[] = [];
  for (const [key, value] of Object.entries(safeDetails as Record<string, unknown>)) {
    const label = key.replace(/_/g, ' ').replace(/^./, (first: string) => first.toUpperCase());
    if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
      rows.push({ label, value: String(value) });
      continue;
    }
    if (Array.isArray(value)) {
      const items = value.filter(isScalar).map(String);
      if (items.length > 0) rows.push({ label, value: items.join(', ') });
      continue;
    }
    if (value && typeof value === 'object') {
      const entries = Object.entries(value as Record<string, unknown>)
        .filter((entry): entry is [string, string | number | boolean] => isScalar(entry[1]))
        .map(([name, version]) => `${name} ${String(version)}`);
      if (entries.length > 0) rows.push({ label, value: entries.join(', ') });
    }
  }
  return rows;
}

/** Values a provider's details may carry that render as one readable cell.
 *
 * Booleans included: a provider reporting `{ tls_verified: true }` means to say
 * something, and dropping the row would report nothing at all rather than "false".
 */
function isScalar(value: unknown): value is string | number | boolean {
  return typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean';
}

type ObjectTypeFailure = {
  code: string;
  message?: string;
  retryable?: boolean;
};

/** The per-type failures of a partial run, as `[objectType, failure]` pairs in type order. */
function failedObjectTypes(detail: unknown): Array<[string, ObjectTypeFailure]> {
  if (!detail || typeof detail !== 'object') return [];
  return Object.entries(detail as Record<string, unknown>)
    .filter((entry): entry is [string, Record<string, unknown>] => {
      const [, value] = entry;
      return !!value && typeof value === 'object' && typeof (value as any).code === 'string';
    })
    .map(([objectType, value]): [string, ObjectTypeFailure] => [
      objectType,
      {
        code: String(value.code),
        message: typeof value.message === 'string' ? value.message : undefined,
        retryable: value.retryable === true,
      },
    ])
    .sort(([a], [b]) => a.localeCompare(b));
}

function historyColumns(): Column<InventorySyncHistoryItem>[] {
  return [
    {
      id: 'started_at',
      header: 'Started',
      accessor: (row) => formatDateWithOffset(row.started_at),
      sortValue: (row) => row.started_at,
      filterable: false,
    },
    {
      id: 'trigger_source',
      header: 'Trigger',
      accessor: 'trigger_source',
      filterType: 'select',
    },
    {
      id: 'status',
      header: 'Status',
      accessor: (row) => (
        <StatusBadge
          status={row.status === 'ok' ? 'success' : row.status === 'error' ? 'error' : 'running'}
          showDot
        >
          {row.status}
        </StatusBadge>
      ),
      sortValue: (row) => row.status,
      filterValue: (row) => row.status,
      filterType: 'select',
    },
    {
      id: 'items_added',
      header: 'Added',
      accessor: 'items_added',
      className: 'text-right',
    },
    {
      id: 'items_updated',
      header: 'Updated',
      accessor: 'items_updated',
      className: 'text-right',
    },
    {
      id: 'items_stale',
      header: 'Stale',
      accessor: 'items_stale',
      className: 'text-right',
    },
    {
      id: 'items_restored',
      header: 'Restored',
      accessor: 'items_restored',
      className: 'text-right',
    },
    {
      id: 'sites',
      header: 'Sites',
      accessor: (row) => {
        const parts = [
          row.sites_added ? `+${row.sites_added}` : null,
          row.sites_updated ? `~${row.sites_updated}` : null,
          row.sites_stale ? `${row.sites_stale} stale` : null,
          row.sites_restored ? `${row.sites_restored} restored` : null,
        ].filter(Boolean);
        return parts.length ? parts.join(' · ') : '—';
      },
      filterable: false,
      className: 'text-right whitespace-nowrap',
    },
    {
      id: 'duration_ms',
      header: 'Duration',
      accessor: (row) => (typeof row.duration_ms === 'number' ? `${row.duration_ms} ms` : '—'),
      sortValue: (row) => row.duration_ms ?? -1,
      filterable: false,
      className: 'text-right',
    },
    {
      id: 'error_message',
      header: 'Error',
      accessor: (row) =>
        row.error_message ? (
          <span className="block max-w-md truncate text-destructive" title={row.error_message}>
            {row.error_message}
          </span>
        ) : (
          '—'
        ),
      sortValue: (row) => row.error_message ?? '',
      filterValue: (row) => row.error_message ?? '',
    },
  ];
}

export default function InventoryProviderDetail() {
  const { providerId } = useParams<{ providerId: string }>();
  const { hasRole } = useAuth();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionMessage, setActionMessage] = useState<ActionMessage | null>(null);
  const [hideQuietRuns, setHideQuietRuns] = useState(false);
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = searchParams.get('tab') ?? 'overview';
  const setTab = (value: string) =>
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);
        if (value === 'overview') next.delete('tab');
        else next.set('tab', value);
        return next;
      },
      { replace: true },
    );

  const providerQuery = useQuery({
    queryKey: ['inventory-provider', providerId],
    queryFn: () => getInventoryProvider(providerId!),
    enabled: !!providerId,
  });

  const typesQuery = useQuery({
    queryKey: ['inventory-provider-types'],
    queryFn: listInventoryProviderTypes,
  });

  const historyQuery = useQuery({
    queryKey: ['inventory-provider-sync-history', providerId],
    queryFn: () => listInventoryProviderSyncHistory(providerId!, { limit: 25 }),
    enabled: !!providerId,
  });

  const summaryQuery = useQuery({
    queryKey: ['inventory-provider-inventory'],
    queryFn: listInventoryProviderInventorySummaries,
  });
  const summary = summaryQuery.data?.find((item) => item.provider_id === providerId);

  // Record counts are per object type across the organization; with the lists
  // they link to filtered by provider, they say which types hold data at all.
  const countsQuery = useInventoryObjectTypeCounts();

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteInventoryProvider(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['inventory-providers'] });
      navigate('/settings/inventory-providers');
    },
  });

  const provider = providerQuery.data;
  const providerType = useMemo(
    () => (typesQuery.data ?? []).find((entry) => entry.provider_type === provider?.provider_type),
    [provider?.provider_type, typesQuery.data],
  );

  // Object lists are per type, not per provider; these are the type pages this
  // provider can have rows on, each linked with the provider filter preset.
  const objectTypesQuery = useInventoryObjectTypes();
  // What *this* provider can sync, not what its type declares. The plugin's list is
  // identical for every provider of a type, so on its own it can never name the family
  // an instance found when it described itself -- which would leave a discovered type
  // reported as new by the Discover button and then missing from the list below it.
  const servedResources = provider?.served_object_types ?? providerType?.supported_resources;
  // Only a provider type that can describe its own instance gets the control. For one
  // with a fixed shape -- Git -- there is nothing to ask, and the route says
  // so with a 409; offering the button anyway would be offering a guaranteed error.
  const canDiscover = providerType?.capabilities?.includes('discover') ?? false;
  const syncedObjectTypes = useMemo(() => {
    const registered = objectTypesQuery.data ?? [];
    return servedResources
      ? registered.filter((type) => servedResources.includes(type.id))
      : registered;
  }, [objectTypesQuery.data, servedResources]);

  const handleDelete = async () => {
    if (!providerId) return;

    try {
      setActionError(null);
      await deleteMutation.mutateAsync(providerId);
    } catch (deleteError) {
      const message =
        deleteError instanceof Error ? deleteError.message : 'Failed to delete provider';
      setActionError(message);
      throw deleteError instanceof Error ? deleteError : new Error(message);
    }
  };

  const handleTest = async () => {
    if (!providerId) return;

    try {
      setActionError(null);
      const result = await testInventoryProviderConnection(providerId);
      const providerErrorMessage =
        result.error &&
        typeof result.error === 'object' &&
        'message' in result.error &&
        typeof result.error.message === 'string'
          ? result.error.message
          : null;

      setActionMessage({
        tone: result.ok ? 'success' : 'error',
        text: result.ok
          ? result.message || 'Connection test succeeded.'
          : result.message || providerErrorMessage || 'Connection test failed.',
        details: connectionDetails(result.safe_details),
      });
      await providerQuery.refetch();
    } catch (testError) {
      setActionMessage(null);
      setActionError(testError instanceof Error ? testError.message : 'Connection test failed');
    }
  };

  // A mutation, like sync below, so the button shows the run is in flight. The ref
  // is what actually stops a double click: the mutation's pending flag reaches this
  // component on a later tick, and a second click can land before it does.
  const discoverInFlight = useRef(false);
  const discoverMutation = useMutation({
    mutationFn: (id: string) => discoverInventoryProviderObjectTypes(id),
    onMutate: () => {
      setActionError(null);
    },
    onSuccess: async (result) => {
      const added = result.added ?? [];
      const updated = result.updated ?? [];
      const removed = result.removed ?? [];
      const warnings = result.warnings ?? [];
      // What changed is the whole answer here. A discovery that found nothing new is
      // the common case and has to read as success rather than as nothing happening.
      const changes = [
        added.length > 0 ? `${added.length} new` : null,
        updated.length > 0 ? `${updated.length} already known` : null,
        removed.length > 0 ? `${removed.length} no longer served` : null,
      ].filter((part): part is string => part !== null);
      // What the next sync will do to devices and sites, while it is still only a plan.
      // Discovery stores the bindings and the next scheduled sync starts writing from
      // them, so this message is the one place an operator can see a re-keying coming
      // rather than find it the next morning as an estate that went stale.
      const planTargets = result.projection_plan?.targets ?? [];
      const supersededTotal = planTargets.reduce((sum, target) => sum + target.superseded, 0);
      const planDetails = planTargets.map((target) => ({
        label:
          target.target === 'device' ? 'Existing device projection' : 'Existing site projection',
        value: [
          `${target.kept} kept`,
          `${target.created} new`,
          target.superseded > 0 ? `${target.superseded} superseded` : null,
        ]
          .filter((part): part is string => part !== null)
          .join(', '),
      }));
      setActionMessage({
        tone: supersededTotal > 0 || warnings.length > 0 ? 'warning' : 'success',
        text: result.source_version
          ? `This instance reports version ${result.source_version}.`
          : 'This instance described what it serves.',
        details: [
          {
            label: 'Object types',
            value: changes.length > 0 ? changes.join(', ') : 'no change',
          },
          ...(added.length > 0 ? [{ label: 'New', value: added.join(', ') }] : []),
          ...(removed.length > 0 ? [{ label: 'No longer served', value: removed.join(', ') }] : []),
          {
            label: 'Inventory records',
            value:
              'Discovery reads the schema. Run Sync to import records; projection counts below use only data already synced.',
          },
          ...planDetails,
          ...(supersededTotal > 0
            ? [
                {
                  label: 'Before the next sync',
                  value:
                    `${supersededTotal} existing row(s) are keyed differently from what ` +
                    'this provider now describes. They are not deleted — the next sync ' +
                    'stops reporting them, so they go stale.',
                },
              ]
            : []),
          ...warnings.map((warning, index) => ({
            label: `Warning ${index + 1}`,
            value: warning,
          })),
        ],
      });
      // Both: the manifest is a separate query with its own freshness window, and it
      // is what Synced Objects reads. Refetching only the provider would leave the
      // types this discovery just found off the page that reported finding them.
      // The manifest is invalidated by key prefix rather than refetched by one key:
      // the edit form asks for it scoped to this provider, under its own key, and
      // keeps that answer fresh for a minute -- long enough to open the form after
      // a discovery and not see the family the discovery just reported.
      await Promise.all([
        providerQuery.refetch(),
        queryClient.invalidateQueries({
          queryKey: ['inventory', 'object-types'],
        }),
      ]);
    },
    onError: (discoverError) => {
      setActionMessage(null);
      setActionError(discoverError instanceof Error ? discoverError.message : 'Discovery failed');
    },
    onSettled: () => {
      discoverInFlight.current = false;
    },
  });

  const handleDiscover = () => {
    if (!providerId || discoverInFlight.current) return;
    discoverInFlight.current = true;
    discoverMutation.mutate(providerId);
  };

  // A mutation rather than a plain handler so the button can show the run is
  // in flight: a sync talks to the external system and can take minutes.
  const syncMutation = useMutation({
    mutationFn: (id: string) => triggerInventoryProviderSync(id),
    onMutate: () => {
      setActionError(null);
    },
    onSuccess: async (result) => {
      setActionMessage({
        tone: result.status === 'ok' ? 'success' : result.status === 'error' ? 'error' : 'warning',
        text:
          result.status === 'ok'
            ? `Sync completed: added ${result.items_added}, updated ${result.items_updated}, stale ${result.items_stale}, restored ${result.items_restored}.${
                result.sites_stale || result.sites_restored
                  ? ` Sites: ${result.sites_stale} stale, ${result.sites_restored} restored.`
                  : ''
              }`
            : result.status === 'error'
              ? result.error_message || 'Provider sync failed.'
              : 'Provider sync is running.',
      });
      // The imported totals and per-type counts change with a sync too; without this the
      // page reports a finished import next to the counts from before it.
      await Promise.all([
        providerQuery.refetch(),
        historyQuery.refetch(),
        summaryQuery.refetch(),
        queryClient.invalidateQueries({ queryKey: ['inventory', 'object-type-counts'] }),
      ]);
    },
    onError: (syncError) => {
      setActionMessage(null);
      setActionError(syncError instanceof Error ? syncError.message : 'Failed to sync provider');
    },
  });

  const handleSync = () => {
    if (!providerId) return;
    syncMutation.mutate(providerId);
  };

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Settings." />;
  }

  if (providerQuery.isLoading || typesQuery.isLoading) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (providerQuery.error || !provider) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {providerQuery.error instanceof Error ? providerQuery.error.message : 'Provider not found'}
      </div>
    );
  }

  const health = describeProviderHealth(provider);
  const syncStatus = describeSyncStatus(provider.last_sync_status);
  const nextSync = describeNextSync(provider);
  const testStale = isConnectionTestStale(provider.last_tested_at);
  const historyItems = historyQuery.data?.items ?? [];
  const latestRun = historyItems[0];
  // A partial run's per-type failures live on its history row; the newest
  // row is the run the status card describes.
  const latestFailures = failedObjectTypes(latestRun?.error_detail);
  const providerUrl =
    typeof provider.config_redacted?.url === 'string' ? provider.config_redacted.url : null;
  const counts = countsQuery.data ?? {};
  const typesWithRecords = syncedObjectTypes.filter((type) => (counts[type.id] ?? 0) > 0);
  const topTypes = [...typesWithRecords]
    .sort((a, b) => (counts[b.id] ?? 0) - (counts[a.id] ?? 0))
    .slice(0, 6);
  const topMax = topTypes.length ? (counts[topTypes[0].id] ?? 1) : 1;
  // A failure is never "quiet": hiding no-change runs keeps every run that did not succeed.
  const visibleHistory = hideQuietRuns
    ? historyItems.filter((run) => run.status !== 'ok' || syncRunChanged(run))
    : historyItems;

  return (
    <div className="space-y-6">
      <PageHeader
        title={provider.name}
        itemContent={
          <span className="flex flex-wrap items-center gap-2 text-sm">
            <Badge variant="outline">{providerType?.display_name ?? provider.provider_type}</Badge>
            <StatusBadge status={health.badge} showDot>
              {health.label}
            </StatusBadge>
            {providerUrl && (
              <span className="font-mono text-xs text-muted-foreground">{providerUrl}</span>
            )}
          </span>
        }
        backTo={{
          label: 'Inventory Providers',
          to: '/settings/inventory-providers',
        }}
      >
        <PermissionButton
          requires={{
            method: 'POST',
            path: '/inventory/providers/{provider_id}/test-connection',
          }}
          variant="outline"
          onClick={handleTest}
        >
          <PlugZap className="mr-2 h-4 w-4" />
          Test connection
        </PermissionButton>
        {canDiscover && (
          <PermissionButton
            requires={{
              method: 'POST',
              path: '/inventory/providers/{provider_id}/discover',
            }}
            variant="outline"
            onClick={handleDiscover}
            disabled={!provider.enabled || discoverMutation.isPending}
          >
            <Telescope
              className={`mr-2 h-4 w-4${discoverMutation.isPending ? ' animate-pulse' : ''}`}
            />
            {discoverMutation.isPending ? 'Discovering…' : 'Discover'}
          </PermissionButton>
        )}
        <PermissionButton
          requires={{
            method: 'POST',
            path: '/inventory/providers/{provider_id}/sync',
          }}
          onClick={handleSync}
          disabled={!provider.enabled || syncMutation.isPending}
        >
          <RefreshCw className={`mr-2 h-4 w-4${syncMutation.isPending ? ' animate-spin' : ''}`} />
          {syncMutation.isPending ? 'Syncing…' : 'Sync Now'}
        </PermissionButton>
        <PermissionButton
          requires={{ method: 'PATCH', path: '/inventory/providers/{provider_id}' }}
          variant="outline"
          onClick={() => navigate(`/settings/inventory-providers/${provider.id}/edit`)}
        >
          <Pencil className="mr-2 h-4 w-4" />
          Edit
        </PermissionButton>
        <RowActions
          actions={[
            {
              label: 'Delete',
              icon: <Trash2 className="h-4 w-4" />,
              variant: 'destructive',
              onClick: () => setShowDeleteDialog(true),
            },
          ]}
        />
      </PageHeader>

      {actionError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {actionError}
        </div>
      )}

      {actionMessage && (
        <div
          className={
            actionMessage.tone === 'success'
              ? 'rounded-md border border-primary/20 bg-primary/10 px-4 py-3 text-sm text-foreground'
              : actionMessage.tone === 'warning'
                ? 'rounded-md border border-yellow-500/30 bg-yellow-500/10 px-4 py-3 text-sm text-yellow-700 dark:text-yellow-300'
                : 'rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive'
          }
        >
          {actionMessage.text}
          {actionMessage.details && actionMessage.details.length > 0 && (
            <dl className="mt-2 grid gap-x-3 gap-y-1 text-xs sm:grid-cols-[max-content_1fr]">
              {actionMessage.details.map((detail) => (
                <Fragment key={detail.label}>
                  <dt className="text-muted-foreground">{detail.label}</dt>
                  <dd className="font-medium break-words">{detail.value}</dd>
                </Fragment>
              ))}
            </dl>
          )}
        </div>
      )}

      {provider.config_valid === false && (
        <div
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm"
        >
          <p className="font-medium text-destructive">
            The stored configuration does not validate against the installed provider plugin. Edit
            the provider to fix it; until then it cannot sync or be exported.
          </p>
          <ul className="mt-2 list-disc pl-5 text-xs text-muted-foreground">
            {(provider.config_errors ?? []).map((error) => (
              <li key={error}>{error}</li>
            ))}
          </ul>
        </div>
      )}

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <TabsTrigger value="overview">Overview</TabsTrigger>
          <TabsTrigger value="objects">
            Objects
            <span className="ml-1.5 text-xs text-muted-foreground">{syncedObjectTypes.length}</span>
          </TabsTrigger>
          <TabsTrigger value="history">
            Sync history
            <span className="ml-1.5 text-xs text-muted-foreground">{historyItems.length}</span>
          </TabsTrigger>
          <TabsTrigger value="configuration">
            Configuration
            <span className="ml-1.5 text-xs text-muted-foreground">
              v{provider.config_version ?? '—'}
            </span>
          </TabsTrigger>
        </TabsList>

        <TabsContent value="overview" className="mt-4 space-y-6">
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <Card>
              <CardContent className="space-y-1 pt-6">
                <p className="text-xs text-muted-foreground">Last sync</p>
                <p className="flex items-center gap-2 text-xl font-semibold">
                  {provider.last_sync_at ? formatTimeAgo(provider.last_sync_at) : 'Never'}
                  <StatusBadge status={syncStatus.badge} showDot>
                    {syncStatus.label}
                  </StatusBadge>
                </p>
                <p className="text-xs text-muted-foreground">
                  {formatDateWithOffset(provider.last_sync_at)}
                  {typeof latestRun?.duration_ms === 'number'
                    ? ` · took ${(latestRun.duration_ms / 1000).toFixed(1)} s`
                    : ''}
                </p>
                {provider.last_sync_error && (
                  <p className="text-xs text-destructive">{provider.last_sync_error}</p>
                )}
                {latestFailures.length > 0 && (
                  <ul className="space-y-1 text-xs" data-testid="sync-failed-types">
                    {latestFailures.map(([objectType, detail]) => (
                      <li key={objectType} className="text-destructive">
                        <span className="font-medium">{objectType}</span>: {detail.code}
                        {detail.message ? ` — ${detail.message}` : ''}
                        {detail.retryable ? ' (retryable)' : ''}
                      </li>
                    ))}
                  </ul>
                )}
              </CardContent>
            </Card>
            <Card>
              <CardContent className="space-y-1 pt-6">
                <p className="text-xs text-muted-foreground">Next scheduled sync</p>
                <p className="text-xl font-semibold" title={nextSync.title}>
                  {nextSync.text}
                </p>
                <p className="text-xs text-muted-foreground">
                  {(provider.sync_interval_seconds ?? 0) > 0
                    ? describeSyncInterval(provider.sync_interval_seconds)
                    : 'Automatic sync is off'}
                  {provider.delta_sync_enabled ? ' · delta' : ''}
                  {provider.next_sync_at && (provider.sync_interval_seconds ?? 0) > 0
                    ? ` · ${nextSync.title}`
                    : ''}
                </p>
              </CardContent>
            </Card>
            <Card
              className={testStale || provider.last_test_ok === false ? 'border-warning/50' : ''}
            >
              <CardContent className="space-y-1 pt-6">
                <p className="text-xs text-muted-foreground">Connection test</p>
                <p className="flex items-center gap-2 text-xl font-semibold">
                  {provider.last_test_ok === true
                    ? 'OK'
                    : provider.last_test_ok === false
                      ? 'Failed'
                      : 'Never tested'}
                  {testStale && (
                    <span className="text-sm font-medium text-warning">
                      {formatTimeAgo(provider.last_tested_at)}
                    </span>
                  )}
                </p>
                <p className="text-xs text-muted-foreground">
                  {formatDateWithOffset(provider.last_tested_at)}
                  {testStale ? ' · result may be out of date' : ''}
                </p>
                {provider.last_test_error && (
                  <p className="text-xs text-destructive">{provider.last_test_error}</p>
                )}
              </CardContent>
            </Card>
            <Card>
              <CardContent className="space-y-1 pt-6">
                <p className="text-xs text-muted-foreground">Imported</p>
                <p className="text-xl font-semibold">
                  {(summary?.total_count ?? 0).toLocaleString()}{' '}
                  <span className="text-sm font-normal text-muted-foreground">records</span>
                </p>
                <p className="text-xs text-muted-foreground">
                  {(summary?.device_count ?? 0).toLocaleString()} devices ·{' '}
                  {(summary?.site_count ?? 0).toLocaleString()} sites · {typesWithRecords.length}{' '}
                  object types
                </p>
              </CardContent>
            </Card>
          </div>

          <div className="grid gap-6 lg:grid-cols-3">
            <Card className="lg:col-span-2">
              <CardHeader>
                <CardTitle className="flex items-center gap-2">
                  <History className="h-5 w-5" />
                  Recent syncs
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-4">
                {historyQuery.isLoading ? (
                  <div className="py-8 text-center text-muted-foreground">Loading history…</div>
                ) : historyQuery.error ? (
                  <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
                    {historyQuery.error instanceof Error
                      ? historyQuery.error.message
                      : 'Failed to load sync history'}
                  </div>
                ) : historyItems.length === 0 ? (
                  <EmptyState
                    title="No sync history"
                    description="No sync runs have been recorded for this provider yet."
                  />
                ) : (
                  <>
                    <SyncTimeline runs={historyItems} />
                    <RecentSyncRuns runs={historyItems} />
                    <Button variant="link" className="h-auto p-0" onClick={() => setTab('history')}>
                      Full sync history →
                    </Button>
                  </>
                )}
              </CardContent>
            </Card>

            <div className="space-y-6">
              <Card>
                <CardHeader>
                  <CardTitle className="flex items-center gap-2">
                    <Boxes className="h-5 w-5" />
                    Top object types
                  </CardTitle>
                </CardHeader>
                <CardContent className="space-y-3">
                  {topTypes.length === 0 ? (
                    <p className="text-sm text-muted-foreground">No records imported yet.</p>
                  ) : (
                    topTypes.map((type) => (
                      <div key={type.id} className="space-y-1">
                        <div className="flex justify-between text-sm">
                          <Link
                            to={`/inventory/${encodeURIComponent(type.id)}?provider=${encodeURIComponent(provider.id)}`}
                            className="hover:underline"
                          >
                            {type.plural ?? type.display_name}
                          </Link>
                          <span className="text-muted-foreground tabular-nums">
                            {(counts[type.id] ?? 0).toLocaleString()}
                          </span>
                        </div>
                        <div className="h-1 rounded-full bg-muted">
                          <div
                            className="h-1 rounded-full bg-muted-foreground"
                            style={{
                              width: `${Math.max(2, Math.round(((counts[type.id] ?? 0) / topMax) * 100))}%`,
                            }}
                          />
                        </div>
                      </div>
                    ))
                  )}
                  <Button variant="link" className="h-auto p-0" onClick={() => setTab('objects')}>
                    All {syncedObjectTypes.length} object types →
                  </Button>
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <CardTitle>Settings</CardTitle>
                </CardHeader>
                <CardContent>
                  <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-2 text-sm">
                    <dt className="text-muted-foreground">Status</dt>
                    <dd>{provider.enabled ? 'Enabled' : 'Disabled'}</dd>
                    <dt className="text-muted-foreground">Auto sync</dt>
                    <dd>
                      {describeSyncInterval(provider.sync_interval_seconds)}
                      {provider.delta_sync_enabled ? ', delta' : ''}
                    </dd>
                    <dt className="text-muted-foreground">Full reconcile</dt>
                    <dd>
                      {(provider.full_reconcile_interval_seconds ?? 0) > 0
                        ? describeSyncInterval(provider.full_reconcile_interval_seconds)
                        : 'Off'}
                    </dd>
                    <dt className="text-muted-foreground">Capabilities</dt>
                    <dd className="flex flex-wrap gap-1">
                      {(providerType?.capabilities ?? []).map((capability) => (
                        <Badge key={capability} variant="secondary">
                          {capability}
                        </Badge>
                      ))}
                    </dd>
                    <dt className="text-muted-foreground">Config</dt>
                    <dd>
                      v{provider.config_version ?? '—'}
                      {provider.updated_by ? ` · by ${provider.updated_by}` : ''}
                    </dd>
                  </dl>
                </CardContent>
              </Card>
            </div>
          </div>
        </TabsContent>

        <TabsContent value="objects" className="mt-4">
          <Card>
            <CardHeader>
              <CardTitle>Synced objects</CardTitle>
              <CardDescription>
                Object types this provider can sync, by group. Each opens its list filtered to this
                provider.
              </CardDescription>
            </CardHeader>
            <CardContent>
              {objectTypesQuery.isLoading ? (
                <div className="py-4 text-center text-sm text-muted-foreground">
                  Loading object types…
                </div>
              ) : objectTypesQuery.error ? (
                <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
                  {objectTypesQuery.error instanceof Error
                    ? objectTypesQuery.error.message
                    : 'Failed to load object types'}
                </div>
              ) : syncedObjectTypes.length === 0 ? (
                <p className="text-sm text-muted-foreground">
                  This provider type serves devices and sites only; it registers no other object
                  types.
                </p>
              ) : (
                <ObjectTypeCoverage
                  types={syncedObjectTypes}
                  counts={counts}
                  providerId={provider.id}
                  syncedTypes={provider.object_types}
                />
              )}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="history" className="mt-4">
          <Card>
            <CardHeader className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
              <CardTitle className="flex items-center gap-2">
                <History className="h-5 w-5" />
                Sync history
              </CardTitle>
              <div className="flex items-center gap-2">
                <Checkbox
                  id="hide-quiet-runs"
                  checked={hideQuietRuns}
                  onCheckedChange={(checked) => setHideQuietRuns(checked === true)}
                />
                <Label htmlFor="hide-quiet-runs" className="font-normal">
                  Hide runs with no changes
                </Label>
              </div>
            </CardHeader>
            <CardContent>
              {historyQuery.isLoading ? (
                <div className="py-8 text-center text-muted-foreground">Loading history…</div>
              ) : historyQuery.error ? (
                <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
                  {historyQuery.error instanceof Error
                    ? historyQuery.error.message
                    : 'Failed to load sync history'}
                </div>
              ) : historyItems.length === 0 ? (
                <EmptyState
                  title="No sync history"
                  description="No sync runs have been recorded for this provider yet."
                />
              ) : (
                <DataTable
                  columns={historyColumns()}
                  data={visibleHistory}
                  keyAccessor="id"
                  emptyMessage="No run changed anything."
                />
              )}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="configuration" className="mt-4">
          <ProviderConfigView
            config={provider.config_redacted ?? {}}
            caption={
              <>
                Version {provider.config_version ?? '—'} · saved{' '}
                {formatDateWithOffset(provider.updated_at)}
                {provider.updated_by ? ` by ${provider.updated_by}` : ''} · values that are secrets
                are shown as references only
              </>
            }
          />
        </TabsContent>
      </Tabs>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={setShowDeleteDialog}
        title="Delete Inventory Provider"
        description={`Delete provider "${provider.name}"? This action cannot be undone.`}
        confirmLabel="Delete"
        variant="destructive"
        loading={deleteMutation.isPending}
        onConfirm={handleDelete}
      />
    </div>
  );
}
