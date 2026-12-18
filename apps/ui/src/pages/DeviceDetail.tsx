// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * DeviceDetail Page - Shows detailed view of a device
 */
import { InventoryReferencedBy } from '@/components/inventory/InventoryReferencedBy';
import { useEffect, useState } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import { ArrowLeft, Copy, Trash2, Pencil } from 'lucide-react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { getDevice, deleteDevice, listSites, updateDeviceOverlay } from '../api/client';
import { TagChipInput, chipsToTags, tagsToChips } from '../components/TagChipInput';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { usePermissions } from '@/auth';
import type { Device } from '@/api/contract';
import { TagList } from '../components/TagBadge';
import { PageHeader } from '../layout/PageHeader';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { formatDateWithOffset } from '@/lib/formatters';
import { isExternalSource, providerUrl } from '@/lib/inventory-source';
import { maintenanceStateLabel, maintenanceStateTitle } from '@/lib/deviceLabels';
import { OVERLAY_TAG_TITLE, effectiveTags, overlayKeys } from '@/lib/effective-tags';
import { useProviderNames } from '@/lib/useProviderNames';

import {
  InventoryAttributes,
  InventoryRelationships,
} from '@/components/inventory/InventoryAttributes';
import { useInventoryObjectTypes } from '@/api/hooks/inventoryObjects';
import { DeviceHostKeysCard, deviceHops } from '@/components/ssh-host-keys/DeviceHostKeysCard';

const FOLLOW_PROVIDER = 'follow-provider';

/**
 * The one write a provider-sourced device accepts: its local tag overlay and
 * the maintenance-state override. Provider truth stays read-only, so this sits
 * inside the source banner rather than on an edit page.
 */
function LocalOverlayCard({ device }: { device: Device }) {
  const queryClient = useQueryClient();
  const [chips, setChips] = useState<string[]>(() => tagsToChips(device.tags_local));
  const [override, setOverride] = useState<string>(
    device.maintenance_state_override ?? FOLLOW_PROVIDER,
  );
  const [message, setMessage] = useState<string | null>(null);
  useEffect(() => {
    setChips(tagsToChips(device.tags_local));
    setOverride(device.maintenance_state_override ?? FOLLOW_PROVIDER);
  }, [device.id, device.tags_local, device.maintenance_state_override]);

  const mutation = useMutation({
    mutationFn: () =>
      updateDeviceOverlay(device.id, {
        tags_local: chipsToTags(chips),
        maintenance_state_override:
          override === FOLLOW_PROVIDER ? null : (override as 'active' | 'maintenance' | 'disabled'),
      }),
    onSuccess: (updated) => {
      queryClient.setQueryData(['device', device.id], updated);
      queryClient.invalidateQueries({ queryKey: ['devices'] });
      setMessage('Overlay saved');
    },
    onError: (error) => {
      setMessage(error instanceof Error ? error.message : 'Failed to save the overlay');
    },
  });

  const providerState =
    typeof device.descriptive?.provider_maintenance_state === 'string'
      ? device.descriptive.provider_maintenance_state
      : null;

  return (
    <div
      className="mt-3 rounded-md border border-border bg-background px-4 py-3"
      data-testid="local-overlay-card"
    >
      <p className="font-medium">Local overlay</p>
      <p className="text-xs text-muted-foreground">
        Facts you know locally. The provider sync never writes these; a local tag wins over the
        provider&apos;s tag of the same key.
      </p>
      <div className="mt-3 grid gap-4 md:grid-cols-2">
        <div className="space-y-1.5">
          <Label htmlFor="overlay-tags">Local tags</Label>
          <TagChipInput
            id="overlay-tags"
            values={chips}
            onChange={setChips}
            placeholder="e.g., owner=noc"
            disabled={mutation.isPending}
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="overlay-state">Maintenance state</Label>
          <Select value={override} onValueChange={setOverride} disabled={mutation.isPending}>
            <SelectTrigger id="overlay-state" aria-label="Maintenance state override">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={FOLLOW_PROVIDER}>
                Follow provider{providerState ? ` (${providerState})` : ''}
              </SelectItem>
              <SelectItem value="active">Active (local override)</SelectItem>
              <SelectItem value="maintenance">Maintenance (local override)</SelectItem>
              <SelectItem value="disabled">Disabled (local override)</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>
      <div className="mt-3 flex items-center gap-3">
        <Button size="sm" onClick={() => mutation.mutate()} disabled={mutation.isPending}>
          {mutation.isPending ? 'Saving…' : 'Save overlay'}
        </Button>
        {message && <span className="text-xs text-muted-foreground">{message}</span>}
      </div>
    </div>
  );
}

export default function DeviceDetail() {
  const { deviceId } = useParams<{ deviceId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { can } = usePermissions();
  const providerName = useProviderNames();
  const { data: objectTypes } = useInventoryObjectTypes();

  const {
    data: device,
    isLoading,
    error,
  } = useQuery({
    queryKey: ['device', deviceId],
    queryFn: () => getDevice(deviceId!),
    enabled: !!deviceId,
  });

  const { data: allSites = [] } = useQuery({
    queryKey: ['sites'],
    queryFn: () => listSites(undefined, true),
  });

  const deleteMutation = useMutation({
    mutationFn: deleteDevice,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['devices'] });
      navigate('/devices');
    },
  });

  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const handleDelete = async () => {
    if (!deviceId) return;
    try {
      setActionError(null);
      await deleteMutation.mutateAsync(deviceId);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to delete device');
    }
  };

  const handleDeleteDialogChange = (open: boolean) => {
    setShowDeleteDialog(open);
    setActionError(null);
  };

  const handleCopyUuid = async () => {
    if (!device) return;
    if (!navigator.clipboard) {
      setActionError('Clipboard API is not available in this browser');
      return;
    }
    try {
      await navigator.clipboard.writeText(device.id);
      setActionError(null);
    } catch (err) {
      setActionError(
        `Failed to copy UUID ${device.id}: ${err instanceof Error ? err.message : String(err)}`,
      );
    }
  };

  // Build full path for site
  const getSitePath = (id: string): string => {
    const siteMap = new Map(allSites.map((s) => [s.id, s]));
    const path: string[] = [];
    let current = siteMap.get(id);
    const visited = new Set<string>();
    while (current && !visited.has(current.id)) {
      visited.add(current.id);
      path.unshift(current.name);
      current = current.parent_id ? siteMap.get(current.parent_id) : undefined;
    }
    return path.join(' / ');
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !device) {
    return (
      <div className="space-y-4">
        <Link to="/devices" className="inline-flex items-center gap-1 text-sm text-accent">
          <ArrowLeft className="h-3 w-3" />
          Back to Devices
        </Link>
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'Device not found'}
        </div>
      </div>
    );
  }

  const sourceId = device.provider_id || 'local';
  const isExternalDevice = isExternalSource(device);
  const canAnnotate = can('PATCH', '/devices/{device_id}/overlay');
  const providerLink = providerUrl(device?.descriptive);
  const descriptive = (device.descriptive || {}) as Record<string, unknown>;
  const isOrphaned = descriptive.orphaned === true;
  const accessConfig = (device.access_config || {}) as Record<string, unknown>;
  const ssh = (accessConfig.ssh || {}) as Record<string, unknown>;
  const enable = (accessConfig.enable || {}) as Record<string, unknown>;
  const jumpHost = (accessConfig.jump_host || {}) as Record<string, unknown>;
  const accessRefRows = [
    ['SSH transport', ssh.transport || 'netmiko'],
    ['ssh.username_ref', ssh.username_ref],
    ['ssh.password_ref', ssh.password_ref],
    ['ssh.private_key_ref', ssh.private_key_ref],
    ['enable.password_ref', enable.password_ref],
    // Bastion hop (docs/architecture/container-sandbox.md): host/port literals plus refs.
    ['jump_host.host', jumpHost.host],
    ['jump_host.port', jumpHost.port != null ? String(jumpHost.port) : undefined],
    ['jump_host.username_ref', jumpHost.username_ref],
    ['jump_host.password_ref', jumpHost.password_ref],
    ['jump_host.private_key_ref', jumpHost.private_key_ref],
    // Legacy SSH opt-ins, shown only when on.
    ['ssh.allow_legacy_ssh', ssh.allow_legacy_ssh === true ? 'true' : undefined],
    ['jump_host.allow_legacy_ssh', jumpHost.allow_legacy_ssh === true ? 'true' : undefined],
  ].filter((row): row is [string, string] => typeof row[1] === 'string' && row[1].length > 0);

  const canEdit = !isExternalDevice && !device.shared && can('PUT', '/devices/{device_id}');
  const canDelete = !isExternalDevice && !device.shared && can('DELETE', '/devices/{device_id}');
  const manifest = objectTypes?.find((type) => type.id === device.source_object_type);
  const attributes = device.attributes ?? {};

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Device"
        itemName={device.display_name || device.name}
        backTo={{ label: 'Devices', to: '/devices' }}
      >
        <div className="flex items-center gap-2">
          {canEdit && (
            <Button variant="outline" onClick={() => navigate(`/devices/${deviceId}/edit`)}>
              <Pencil className="mr-2 h-4 w-4" />
              Edit
            </Button>
          )}
          {can('POST', '/devices') && (
            <Button variant="outline" onClick={() => navigate(`/devices/${deviceId}/duplicate`)}>
              <Copy className="mr-2 h-4 w-4" />
              Duplicate
            </Button>
          )}
          {canDelete && (
            <Button variant="outline" onClick={() => handleDeleteDialogChange(true)}>
              <Trash2 className="mr-2 h-4 w-4" />
              Delete
            </Button>
          )}
        </div>
      </PageHeader>
      {actionError && (
        <p role="alert" className="text-sm text-destructive">
          {actionError}
        </p>
      )}
      <div className="space-y-3 rounded-md border border-border bg-muted/30 p-4">
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <Badge variant="secondary">
            {isExternalDevice ? 'External Source' : 'Local inventory'}
          </Badge>
          <span title={sourceId}>{providerName(sourceId)}</span>
          <Badge variant="outline" title={maintenanceStateTitle(device)}>
            {maintenanceStateLabel(device)}
          </Badge>
          {device.sync_status === 'stale' && <Badge variant="destructive">Stale</Badge>}
          {(ssh.allow_legacy_ssh === true || jumpHost.allow_legacy_ssh === true) && (
            <Badge
              variant="destructive"
              title={
                ssh.allow_legacy_ssh === true
                  ? 'Weak SSH algorithms and small keys are allowed for this device'
                  : 'Weak SSH algorithms and small keys are allowed for the jump host of this device'
              }
            >
              Legacy SSH allowed
            </Badge>
          )}
          {device.site_id && (
            <Link className="text-primary underline" to={`/sites/${device.site_id}`}>
              {getSitePath(device.site_id)}
            </Link>
          )}
          {device.last_seen_at && (
            <span className="text-muted-foreground">
              Last seen: {formatDateWithOffset(device.last_seen_at)}
            </span>
          )}
          {providerLink && (
            <a
              className="text-primary underline"
              href={providerLink}
              target="_blank"
              rel="noopener noreferrer"
            >
              Open in provider
            </a>
          )}
          {device.source_object_id && device.source_object_type && (
            <Link
              className="text-primary underline"
              to={`/inventory/${device.source_object_type}/${device.source_object_id}`}
            >
              Source inventory object
            </Link>
          )}
        </div>
        {isExternalDevice && (
          <p className="text-sm text-muted-foreground">
            Provider attributes are read-only. Edit them in the source inventory. Local controls
            below remain separate.
          </p>
        )}
        {device.shared && (
          <p className="text-sm text-muted-foreground">
            Shared inventory: read-only in this organization.
          </p>
        )}
        {isOrphaned && (
          <p className="text-sm text-destructive">
            This external identity is marked as orphaned by the provider.
          </p>
        )}
        <details className="text-sm">
          <summary className="cursor-pointer text-muted-foreground">
            Identity and synchronization details
          </summary>
          <dl className="mt-3 grid gap-2 md:grid-cols-2">
            <div>
              <dt>Name</dt>
              <dd>{device.name}</dd>
            </div>
            <div>
              <dt>UUID</dt>
              <dd className="flex items-center gap-2 font-mono">
                {device.id}
                <Button
                  size="sm"
                  variant="ghost"
                  aria-label="Copy device UUID"
                  onClick={handleCopyUuid}
                >
                  <Copy className="h-4 w-4" />
                </Button>
              </dd>
            </div>
            {device.external_id && (
              <div>
                <dt>External ID</dt>
                <dd>{device.external_id}</dd>
              </div>
            )}
            {device.hostname && (
              <div>
                <dt>Hostname</dt>
                <dd>{device.hostname}</dd>
              </div>
            )}
            <div>
              <dt>Created</dt>
              <dd>{formatDateWithOffset(device.created_at)}</dd>
            </div>
            {device.updated_at && (
              <div>
                <dt>Last Updated</dt>
                <dd>{formatDateWithOffset(device.updated_at)}</dd>
              </div>
            )}
          </dl>
        </details>
      </div>
      <Card>
        <CardHeader>
          <CardTitle>Connection</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <dl className="grid gap-4 md:grid-cols-3">
            <div>
              <dt className="text-xs text-muted-foreground">Management Host</dt>
              <dd className="font-mono text-sm">{device.mgmt_host}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">Management Port</dt>
              <dd>{device.mgmt_port}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">Connection platform</dt>
              <dd>{device.platform}</dd>
            </div>
            {!!device.mgmt_ips?.length && (
              <div>
                <dt className="text-xs text-muted-foreground">Additional management addresses</dt>
                <dd>{device.mgmt_ips.join(', ')}</dd>
              </div>
            )}
          </dl>
          {!ssh.username_ref && (
            <p className="text-sm text-muted-foreground">
              SSH username is not configured. SSH steps require a username and suitable
              authentication references.
            </p>
          )}
          <details>
            <summary className="cursor-pointer text-sm">Access configuration</summary>
            <dl className="mt-3 grid gap-3 md:grid-cols-2">
              {accessRefRows.map(([path, value]) => (
                <div key={path}>
                  <dt className="text-xs text-muted-foreground">{path}</dt>
                  <dd className="break-all font-mono text-xs">{value}</dd>
                </div>
              ))}
            </dl>
          </details>
        </CardContent>
      </Card>
      {device.mgmt_host && can('GET', '/ssh-host-keys') && (
        <DeviceHostKeysCard hops={deviceHops(device)} />
      )}
      <Card>
        <CardHeader>
          <CardTitle>Attributes</CardTitle>
          <p className="text-sm text-muted-foreground">
            {isExternalDevice
              ? `Reported by ${providerName(sourceId)}`
              : 'Locally managed inventory facts'}
            . Inventory-reported versions are not live upgrade observations.
          </p>
        </CardHeader>
        <CardContent>
          <InventoryAttributes attributes={attributes} schema={manifest?.field_schema} />
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>Relationships</CardTitle>
        </CardHeader>
        <CardContent>
          {device.site_id && (
            <p className="text-sm">
              Site:{' '}
              <Link className="text-primary underline" to={`/sites/${device.site_id}`}>
                {getSitePath(device.site_id)}
              </Link>
            </p>
          )}
          <InventoryRelationships
            providerId={sourceId}
            relationships={device.relationships ?? []}
          />
          {!device.site_id && !device.relationships?.length && (
            <p className="text-sm text-muted-foreground">No relationships available.</p>
          )}
        </CardContent>
      </Card>
      <InventoryReferencedBy
        objectType={device.source_object_type}
        objectId={device.source_object_id}
      />
      <Card>
        <CardHeader>
          <CardTitle>Local controls and tags</CardTitle>
        </CardHeader>
        <CardContent>
          <TagList
            tags={effectiveTags(device)}
            markedKeys={overlayKeys(device)}
            markTitle={OVERLAY_TAG_TITLE}
            showAll
          />
          {isExternalDevice && !device.shared && canAnnotate && (
            <LocalOverlayCard device={device} />
          )}
          {!isExternalDevice && (
            <p className="mt-3 text-sm text-muted-foreground">
              Edit this device to change its inventory tags.
            </p>
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={handleDeleteDialogChange}
        title="Delete Device"
        description={`Are you sure you want to delete "${device.name}"? This action can be undone from the deleted items view.`}
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleDelete}
        loading={deleteMutation.isPending}
      />
    </div>
  );
}
