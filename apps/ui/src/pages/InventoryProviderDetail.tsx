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
import { Link, useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Boxes, History, Pencil, PlugZap, RefreshCw, Telescope, Trash2 } from 'lucide-react';

import {
  deleteInventoryProvider,
  getInventoryProvider,
  listInventoryProviderSyncHistory,
  listInventoryProviderTypes,
  discoverInventoryProviderObjectTypes,
  testInventoryProviderConnection,
  triggerInventoryProviderSync,
} from '@/api/client';
import type { InventorySyncHistoryItem } from '@/api/contract';
import { useInventoryObjectTypes } from '@/api/hooks/inventoryObjects';
import { useAuth } from '@/auth';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { StatusBadge } from '@/components/StatusBadge';
import { Badge } from '@/components/ui/badge';
import { PermissionButton } from '@/components/PermissionButton';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';
import { describeNextSync, describeSyncStatus } from '@/lib/inventorySync';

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
        queryClient.invalidateQueries({ queryKey: ['inventory', 'object-types'] }),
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
      await Promise.all([providerQuery.refetch(), historyQuery.refetch()]);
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

  const syncStatus = describeSyncStatus(provider.last_sync_status);
  const nextSync = describeNextSync(provider);
  // A partial run's per-type failures live on its history row; the newest
  // row is the run the status card describes.
  const latestFailures = failedObjectTypes(historyQuery.data?.items?.[0]?.error_detail);

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Inventory Provider"
        itemName={provider.name}
        backTo={{
          label: 'Inventory Providers',
          to: '/settings/inventory-providers',
        }}
      >
        <div className="flex items-center gap-2">
          <PermissionButton
            requires={{ method: 'PATCH', path: '/inventory/providers/{provider_id}' }}
            variant="outline"
            onClick={() => navigate(`/settings/inventory-providers/${provider.id}/edit`)}
          >
            <Pencil className="mr-2 h-4 w-4" />
            Edit
          </PermissionButton>
          <PermissionButton
            requires={{
              method: 'POST',
              path: '/inventory/providers/{provider_id}/test-connection',
            }}
            variant="outline"
            onClick={handleTest}
          >
            <PlugZap className="mr-2 h-4 w-4" />
            Test
          </PermissionButton>
          {canDiscover && (
            <PermissionButton
              requires={{ method: 'POST', path: '/inventory/providers/{provider_id}/discover' }}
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
            requires={{ method: 'POST', path: '/inventory/providers/{provider_id}/sync' }}
            variant="outline"
            onClick={handleSync}
            disabled={!provider.enabled || syncMutation.isPending}
          >
            <RefreshCw className={`mr-2 h-4 w-4${syncMutation.isPending ? ' animate-spin' : ''}`} />
            {syncMutation.isPending ? 'Syncing…' : 'Sync Now'}
          </PermissionButton>
          <PermissionButton
            requires={{ method: 'DELETE', path: '/inventory/providers/{provider_id}' }}
            variant="outline"
            className="text-destructive hover:text-destructive"
            onClick={() => setShowDeleteDialog(true)}
          >
            <Trash2 className="mr-2 h-4 w-4" />
            Delete
          </PermissionButton>
        </div>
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

      <div className="grid gap-6 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Provider Details</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Provider type</p>
              <p className="font-medium">{providerType?.display_name ?? provider.provider_type}</p>
            </div>
            <div className="flex flex-wrap gap-1">
              {(providerType?.capabilities ?? []).map((capability) => (
                <Badge key={capability} variant="secondary">
                  {capability}
                </Badge>
              ))}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Status</p>
              <StatusBadge status={provider.enabled ? 'active' : 'inactive'} showDot>
                {provider.enabled ? 'Enabled' : 'Disabled'}
              </StatusBadge>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Auto sync interval</p>
              <p className="font-medium">
                {(provider.sync_interval_seconds ?? 0) > 0
                  ? `${Math.round((provider.sync_interval_seconds ?? 0) / 60)} minutes`
                  : 'Disabled'}
              </p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Config version</p>
              <p className="font-medium">{provider.config_version ?? '—'}</p>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Sync & Test Status</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Last sync</p>
              <p className="font-medium">{formatDateWithOffset(provider.last_sync_at)}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Last sync status</p>
              <div className="mt-1">
                <StatusBadge status={syncStatus.badge} showDot>
                  {syncStatus.label}
                </StatusBadge>
              </div>
              {provider.last_sync_error && (
                <p className="mt-1 text-xs text-destructive">{provider.last_sync_error}</p>
              )}
              {latestFailures.length > 0 && (
                <ul className="mt-2 space-y-1 text-xs" data-testid="sync-failed-types">
                  {latestFailures.map(([objectType, detail]) => (
                    <li key={objectType} className="text-destructive">
                      <span className="font-medium">{objectType}</span>: {detail.code}
                      {detail.message ? ` — ${detail.message}` : ''}
                      {detail.retryable ? ' (retryable)' : ''}
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Next scheduled sync</p>
              <p className="font-medium" title={nextSync.title}>
                {nextSync.text}
              </p>
              {provider.next_sync_at && (provider.sync_interval_seconds ?? 0) > 0 && (
                <p className="mt-1 text-xs text-muted-foreground">{nextSync.title}</p>
              )}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Last connection test</p>
              <p className="font-medium">{formatDateWithOffset(provider.last_tested_at)}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Last test result</p>
              <p className="font-medium">
                {provider.last_test_ok === true
                  ? 'OK'
                  : provider.last_test_ok === false
                    ? 'Failed'
                    : 'Never tested'}
              </p>
              {provider.last_test_error && (
                <p className="mt-1 text-xs text-destructive">{provider.last_test_error}</p>
              )}
            </div>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Boxes className="h-5 w-5" />
            Synced Objects
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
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
              This provider type serves devices and sites only; it registers no other object types.
            </p>
          ) : (
            <>
              <p className="text-sm text-muted-foreground">
                Object lists show every provider&apos;s rows together. These open each list filtered
                to this provider.
              </p>
              <div className="flex flex-wrap gap-2">
                {syncedObjectTypes.map((type) => {
                  const synced =
                    provider.object_types == null || provider.object_types.includes(type.id);
                  return (
                    <span key={type.id} className="inline-flex items-center gap-1">
                      <Button
                        asChild
                        variant="outline"
                        size="sm"
                        className={synced ? undefined : 'text-muted-foreground'}
                      >
                        <Link
                          to={`/inventory/${encodeURIComponent(type.id)}?provider=${encodeURIComponent(provider.id)}`}
                        >
                          {type.plural ?? type.display_name}
                        </Link>
                      </Button>
                      {!synced && <Badge variant="outline">not synced</Badge>}
                    </span>
                  );
                })}
              </div>
            </>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Configuration (redacted)</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {provider.config_valid === false && (
            <div
              role="alert"
              className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm"
            >
              <p className="font-medium text-destructive">
                The stored configuration does not validate against the installed provider plugin.
                Edit the provider to fix it; until then it cannot sync or be exported.
              </p>
              <ul className="mt-2 list-disc pl-5 text-xs text-muted-foreground">
                {(provider.config_errors ?? []).map((error) => (
                  <li key={error}>{error}</li>
                ))}
              </ul>
            </div>
          )}
          <pre className="overflow-x-auto rounded-md border bg-muted p-3 text-xs">
            {JSON.stringify(provider.config_redacted ?? {}, null, 2)}
          </pre>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <History className="h-5 w-5" />
            Sync History
          </CardTitle>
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
          ) : (historyQuery.data?.items.length ?? 0) === 0 ? (
            <EmptyState
              title="No sync history"
              description="No sync runs have been recorded for this provider yet."
            />
          ) : (
            <DataTable
              columns={historyColumns()}
              data={historyQuery.data?.items ?? []}
              keyAccessor="id"
              emptyMessage="No sync history."
            />
          )}
        </CardContent>
      </Card>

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
