// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as React from 'react';
import { Check, Loader2, Search, SlidersHorizontal, X } from 'lucide-react';
import { selectMatchingDeviceIds, type DeviceSearchParams } from '@/api/client';
import type { Device, InventoryProviderConfigRead } from '@/api/contract';
import { useDeviceSearch, useDevicesByIds, useInventoryProviders, useSites } from '@/lib/queries';
import {
  getDeviceDisplayLabel,
  getShortDeviceIdLabel,
  maintenanceStateLabel,
  maintenanceStateTitle,
} from '@/lib/deviceLabels';
import { providerSourceLabel } from '@/lib/inventory-source';
import { effectiveTags } from '@/lib/effective-tags';
import { cn } from '@/lib/utils';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

const PAGE_SIZE = 25;
const SELECT_ALL_LIMIT = 10_000;
const ALL_SITES_VALUE = '__all_sites__';
const ALL_SOURCES_VALUE = '__all_sources__';

/** Filters imposed by the form (a cascading `options_filter` edge or a fixed
 * filter on the field's option source) rather than chosen in this dialog.
 * They constrain the search and their controls are locked. */
export interface LockedDeviceFilters {
  site_id?: string;
  provider_id?: string;
  platform?: string;
  tags?: Record<string, string>;
}

interface TargetDevicePickerDialogProps {
  role: {
    role: string;
    description?: string | null;
    required: boolean;
    multiple: boolean;
  };
  selectedDeviceIds: string[];
  unavailableDefaultDeviceIds?: string[];
  onChange: (selectedDeviceIds: string[]) => void;
  disabled?: boolean;
  /** Form-imposed constraints; override and lock the matching controls. */
  lockedFilters?: LockedDeviceFilters;
  /** Human-readable reason shown next to the locked controls. */
  lockedFiltersHint?: string | null;
  /** What applies while no device is picked, shown instead of "No devices selected". */
  emptySummary?: string | null;
}

function useDebouncedValue<T>(value: T, delayMs: number): T {
  const [debouncedValue, setDebouncedValue] = React.useState(value);

  React.useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedValue(value), delayMs);
    return () => window.clearTimeout(timeout);
  }, [delayMs, value]);

  return debouncedValue;
}

function deviceLabel(deviceId: string, deviceCache: Record<string, Device>): string {
  const device = deviceCache[deviceId];
  if (!device) return getShortDeviceIdLabel(deviceId);
  return getDeviceDisplayLabel(device);
}

function deviceDescription(device: Device): string {
  return [device.mgmt_host, device.hostname, device.platform, device.attributes?.vendor]
    .filter(Boolean)
    .join(' · ');
}

function sourceLabel(
  providerId: string | null | undefined,
  providersById: Map<string, InventoryProviderConfigRead>,
): string {
  const normalizedProviderId = providerId || 'local';
  if (normalizedProviderId === 'local') return 'Local inventory';
  const provider = providersById.get(normalizedProviderId);
  // The providers list is admin-only; an operator sees the id without its
  // org suffix rather than forty characters of UUID.
  if (!provider) return providerSourceLabel(normalizedProviderId);
  return `${provider.name} (${provider.provider_type})`;
}

function sameIds(left: string[], right: string[]): boolean {
  if (left.length !== right.length) return false;
  return left.every((value, index) => value === right[index]);
}

function uniqueDeviceIds(deviceIds: string[]): string[] {
  return Array.from(new Set(deviceIds.filter(Boolean)));
}

export function TargetDevicePickerDialog({
  role,
  selectedDeviceIds,
  unavailableDefaultDeviceIds = [],
  onChange,
  disabled = false,
  lockedFilters,
  lockedFiltersHint,
  emptySummary,
}: TargetDevicePickerDialogProps) {
  const [open, setOpen] = React.useState(false);
  const [search, setSearch] = React.useState('');
  const [siteId, setSiteId] = React.useState('');
  const [includeSiteDescendants, setIncludeSiteDescendants] = React.useState(true);
  const [providerId, setProviderId] = React.useState('');
  const [platform, setPlatform] = React.useState('');
  const [vendor, setVendor] = React.useState('');
  const [tagKey, setTagKey] = React.useState('');
  const [tagValue, setTagValue] = React.useState('');
  const [page, setPage] = React.useState(1);
  const [deviceCache, setDeviceCache] = React.useState<Record<string, Device>>({});
  const [selectAllMessage, setSelectAllMessage] = React.useState<string | null>(null);
  const [selectAllError, setSelectAllError] = React.useState<string | null>(null);
  const [selectingAll, setSelectingAll] = React.useState(false);

  const debouncedSearch = useDebouncedValue(search.trim(), 250);
  const { data: sites = [] } = useSites();
  const { data: inventoryProviders = [] } = useInventoryProviders();

  const providersById = React.useMemo(
    () => new Map(inventoryProviders.map((provider) => [provider.id, provider])),
    [inventoryProviders],
  );

  const tagFilters = React.useMemo(() => {
    const key = tagKey.trim();
    const value = tagValue.trim();
    return key && value ? { [key]: value } : undefined;
  }, [tagKey, tagValue]);

  // Form-imposed filters win over the dialog's own controls: they are part of
  // the field's contract (a cascade or a fixed filter), not a user preference.
  const lockedSiteId = lockedFilters?.site_id;
  const lockedProviderId = lockedFilters?.provider_id;
  const lockedPlatform = lockedFilters?.platform;
  const lockedTags = lockedFilters?.tags;
  const effectiveSiteId = lockedSiteId ?? siteId;
  const lockedControlHint = lockedFiltersHint ?? 'Set by another field on the form.';

  const filters = React.useMemo<DeviceSearchParams>(() => {
    const mergedTags = { ...tagFilters, ...lockedTags };
    return {
      q: debouncedSearch || undefined,
      site_id: effectiveSiteId || undefined,
      // A cascade names one exact site; only the operator's own site choice
      // opts into the subtree.
      include_site_descendants: Boolean(siteId) && !lockedSiteId && includeSiteDescendants,
      provider_id: lockedProviderId ?? (providerId || undefined),
      platform: lockedPlatform ?? (platform.trim() || undefined),
      vendor: vendor.trim() || undefined,
      tags: Object.keys(mergedTags).length > 0 ? mergedTags : undefined,
    };
  }, [
    debouncedSearch,
    effectiveSiteId,
    includeSiteDescendants,
    lockedPlatform,
    lockedProviderId,
    lockedSiteId,
    lockedTags,
    platform,
    providerId,
    siteId,
    tagFilters,
    vendor,
  ]);

  const searchParams = React.useMemo<DeviceSearchParams>(
    () => ({
      ...filters,
      page,
      per_page: PAGE_SIZE,
      sort_by: 'name',
      sort_dir: 'asc',
    }),
    [filters, page],
  );

  const deviceSearch = useDeviceSearch(searchParams, open);
  const devices = deviceSearch.data?.items ?? [];
  const total = deviceSearch.data?.total ?? 0;
  const totalPages = deviceSearch.data?.total_pages ?? 1;
  const selectedSet = React.useMemo(() => new Set(selectedDeviceIds), [selectedDeviceIds]);
  const canSelectMultiple = role.multiple === true;
  const visibleSelectedBadges = React.useMemo(
    () => selectedDeviceIds.slice(0, canSelectMultiple ? 8 : 1),
    [canSelectMultiple, selectedDeviceIds],
  );
  const missingVisibleSelectedDeviceIds = React.useMemo(
    () => uniqueDeviceIds(visibleSelectedBadges.filter((deviceId) => !deviceCache[deviceId])),
    [deviceCache, visibleSelectedBadges],
  );
  const unavailableDefaultIds = React.useMemo(
    () =>
      uniqueDeviceIds(unavailableDefaultDeviceIds).filter((deviceId) => !selectedSet.has(deviceId)),
    [selectedSet, unavailableDefaultDeviceIds],
  );
  const sourceOptions = React.useMemo(() => {
    const optionIds = new Set<string>(['local']);
    for (const provider of inventoryProviders) {
      optionIds.add(provider.id);
    }
    for (const device of [...devices, ...Object.values(deviceCache)]) {
      optionIds.add(device.provider_id || 'local');
    }
    if (providerId) {
      optionIds.add(providerId);
    }
    return Array.from(optionIds).sort((left, right) => {
      if (left === 'local') return -1;
      if (right === 'local') return 1;
      return sourceLabel(left, providersById).localeCompare(sourceLabel(right, providersById));
    });
  }, [deviceCache, devices, inventoryProviders, providerId, providersById]);
  const selectedDeviceQueries = useDevicesByIds(
    missingVisibleSelectedDeviceIds,
    missingVisibleSelectedDeviceIds.length > 0,
  );
  const unavailableSelectedSet = React.useMemo(() => {
    const ids = new Set<string>();
    selectedDeviceQueries.forEach((query, index) => {
      if (query.isError) {
        ids.add(missingVisibleSelectedDeviceIds[index]);
      }
    });
    return ids;
  }, [missingVisibleSelectedDeviceIds, selectedDeviceQueries]);

  React.useEffect(() => {
    setPage(1);
    setSelectAllMessage(null);
    setSelectAllError(null);
  }, [filters]);

  React.useEffect(() => {
    if (devices.length === 0) return;
    setDeviceCache((previous) => {
      let changed = false;
      const next = { ...previous };
      for (const device of devices) {
        if (next[device.id] !== device) {
          next[device.id] = device;
          changed = true;
        }
      }
      return changed ? next : previous;
    });
  }, [devices]);

  React.useEffect(() => {
    const hydratedDevices = selectedDeviceQueries.flatMap((query) =>
      query.data ? [query.data] : [],
    );
    if (hydratedDevices.length === 0) return;
    setDeviceCache((previous) => {
      let changed = false;
      const next = { ...previous };
      for (const device of hydratedDevices) {
        if (next[device.id] !== device) {
          next[device.id] = device;
          changed = true;
        }
      }
      return changed ? next : previous;
    });
  }, [selectedDeviceQueries]);

  const selectedSummary =
    selectedDeviceIds.length === 0
      ? emptySummary ||
        (unavailableDefaultIds.length > 0 ? 'No available devices selected' : 'No devices selected')
      : canSelectMultiple
        ? `${selectedDeviceIds.length} selected`
        : unavailableSelectedSet.has(selectedDeviceIds[0])
          ? `${getShortDeviceIdLabel(selectedDeviceIds[0], { withEllipsis: true })} unavailable`
          : deviceLabel(selectedDeviceIds[0], deviceCache);

  // Unlike a device label, this text appears nowhere else, so it wraps instead
  // of being cut off.
  const wrapSummary = selectedDeviceIds.length === 0 && Boolean(emptySummary);

  const updateSelection = (nextIds: string[]) => {
    if (!sameIds(nextIds, selectedDeviceIds)) {
      onChange(nextIds);
    }
  };

  const toggleDevice = (device: Device) => {
    setDeviceCache((previous) => ({ ...previous, [device.id]: device }));

    if (!canSelectMultiple) {
      updateSelection([device.id]);
      setOpen(false);
      return;
    }

    if (selectedSet.has(device.id)) {
      updateSelection(selectedDeviceIds.filter((id) => id !== device.id));
    } else {
      updateSelection([...selectedDeviceIds, device.id]);
    }
  };

  const clearSelection = () => updateSelection([]);

  const handleSelectAllMatching = async () => {
    if (!canSelectMultiple) return;

    setSelectingAll(true);
    setSelectAllMessage(null);
    setSelectAllError(null);
    try {
      const response = await selectMatchingDeviceIds({
        ...filters,
        limit: SELECT_ALL_LIMIT,
      });
      const nextIds = Array.from(new Set([...selectedDeviceIds, ...response.ids]));
      updateSelection(nextIds);
      setSelectAllMessage(
        response.truncated
          ? `Selected ${response.returned} of ${response.total} matching devices. Narrow filters to select the rest.`
          : `Selected all ${response.total} matching devices.`,
      );
    } catch (error) {
      setSelectAllError(
        error instanceof Error ? error.message : 'Failed to select matching devices.',
      );
    } finally {
      setSelectingAll(false);
    }
  };

  const hiddenSelectedCount = Math.max(0, selectedDeviceIds.length - visibleSelectedBadges.length);

  return (
    <div className="space-y-2">
      <Button
        type="button"
        variant="outline"
        className={cn(
          'w-full justify-between gap-3 font-normal',
          selectedDeviceIds.length === 0 && 'text-muted-foreground',
          wrapSummary && 'h-auto min-h-9 whitespace-normal',
        )}
        disabled={disabled}
        onClick={() => setOpen(true)}
      >
        <span className={cn('min-w-0 text-left', wrapSummary ? 'wrap-anywhere' : 'truncate')}>
          {selectedSummary}
        </span>
        <SlidersHorizontal className="h-4 w-4 shrink-0 opacity-60" />
      </Button>

      {selectedDeviceIds.length > 0 && (
        <div className="flex flex-wrap gap-1">
          {visibleSelectedBadges.map((deviceId) => {
            const unavailable = unavailableSelectedSet.has(deviceId);
            const label = deviceLabel(deviceId, deviceCache);
            return (
              <Badge
                key={deviceId}
                variant={unavailable ? 'warning' : 'secondary'}
                className="gap-1"
              >
                {label}
                {unavailable && (
                  <span className="font-normal opacity-90">(not currently available)</span>
                )}
                <button
                  type="button"
                  aria-label={`Remove ${label}`}
                  onClick={() => updateSelection(selectedDeviceIds.filter((id) => id !== deviceId))}
                >
                  <X className="h-3 w-3 hover:text-destructive" />
                </button>
              </Badge>
            );
          })}
          {hiddenSelectedCount > 0 && <Badge variant="outline">+{hiddenSelectedCount} more</Badge>}
        </div>
      )}

      {unavailableDefaultIds.length > 0 && (
        <div className="flex flex-wrap gap-1">
          {unavailableDefaultIds.map((deviceId) => (
            <Badge key={deviceId} variant="warning" className="gap-1">
              {getShortDeviceIdLabel(deviceId, { withEllipsis: true })}
              <span className="font-normal opacity-90">(default not currently available)</span>
            </Badge>
          ))}
        </div>
      )}

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-[95vw]! flex h-[90vh] w-[1040px] flex-col overflow-hidden">
          <DialogHeader>
            <DialogTitle>Select devices for {role.role}</DialogTitle>
            <DialogDescription>
              {role.description || 'Filter the inventory, then select the devices for this role.'}{' '}
              {role.required ? 'This role is required.' : 'This role is optional.'}{' '}
              {canSelectMultiple ? 'Multiple devices are allowed.' : 'Choose one device.'}
            </DialogDescription>
          </DialogHeader>

          <div className="grid gap-3 border-y border-border py-3 lg:grid-cols-[1.5fr_1fr_1fr_1fr]">
            <div className="space-y-1.5">
              <Label htmlFor={`device-search-${role.role}`}>Search devices</Label>
              <div className="relative">
                <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-muted-foreground" />
                <Input
                  id={`device-search-${role.role}`}
                  value={search}
                  onChange={(event) => setSearch(event.target.value)}
                  placeholder="Name, hostname, or management host"
                  className="pl-9"
                />
              </div>
            </div>

            <div className="space-y-1.5">
              <Label htmlFor={`device-site-${role.role}`}>Site</Label>
              <Select
                value={effectiveSiteId || ALL_SITES_VALUE}
                disabled={Boolean(lockedSiteId)}
                onValueChange={(value) => setSiteId(value === ALL_SITES_VALUE ? '' : value)}
              >
                <SelectTrigger id={`device-site-${role.role}`}>
                  <SelectValue placeholder="All sites" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={ALL_SITES_VALUE}>All sites</SelectItem>
                  {sites.map((site) => (
                    <SelectItem key={site.id} value={site.id}>
                      {site.display_name || site.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {lockedSiteId ? (
                <p className="pt-1 text-xs text-muted-foreground">{lockedControlHint}</p>
              ) : (
                <div className="flex items-center gap-2 pt-1">
                  <Checkbox
                    id={`site-descendants-${role.role}`}
                    checked={includeSiteDescendants}
                    disabled={!siteId}
                    onCheckedChange={(checked) => setIncludeSiteDescendants(checked === true)}
                  />
                  <Label
                    htmlFor={`site-descendants-${role.role}`}
                    className="text-xs font-normal text-muted-foreground"
                  >
                    Include child sites
                  </Label>
                </div>
              )}
            </div>

            <div className="space-y-1.5">
              <Label htmlFor={`device-source-${role.role}`}>Inventory source</Label>
              <Select
                value={lockedProviderId ?? (providerId || ALL_SOURCES_VALUE)}
                disabled={Boolean(lockedProviderId)}
                onValueChange={(value) => setProviderId(value === ALL_SOURCES_VALUE ? '' : value)}
              >
                <SelectTrigger id={`device-source-${role.role}`}>
                  <SelectValue placeholder="All sources" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={ALL_SOURCES_VALUE}>All sources</SelectItem>
                  {sourceOptions.map((sourceId) => (
                    <SelectItem key={sourceId} value={sourceId}>
                      {sourceLabel(sourceId, providersById)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {lockedProviderId && (
                <p className="text-xs text-muted-foreground">{lockedControlHint}</p>
              )}
            </div>

            <div className="grid grid-cols-2 gap-2">
              <div className="space-y-1.5">
                <Label htmlFor={`device-platform-${role.role}`}>Platform</Label>
                <Input
                  id={`device-platform-${role.role}`}
                  value={lockedPlatform ?? platform}
                  disabled={Boolean(lockedPlatform)}
                  onChange={(event) => setPlatform(event.target.value)}
                  placeholder="ios-xe"
                />
                {lockedPlatform && (
                  <p className="text-xs text-muted-foreground">{lockedControlHint}</p>
                )}
              </div>
              <div className="space-y-1.5">
                <Label htmlFor={`device-vendor-${role.role}`}>Vendor</Label>
                <Input
                  id={`device-vendor-${role.role}`}
                  value={vendor}
                  onChange={(event) => setVendor(event.target.value)}
                  placeholder="Cisco"
                />
              </div>
            </div>

            <div className="grid gap-2 lg:col-span-4 lg:grid-cols-[1fr_1fr_auto]">
              <div className="space-y-1.5">
                <Label htmlFor={`device-tag-key-${role.role}`}>Tag key</Label>
                <Input
                  id={`device-tag-key-${role.role}`}
                  value={tagKey}
                  onChange={(event) => setTagKey(event.target.value)}
                  placeholder="role"
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor={`device-tag-value-${role.role}`}>Tag value</Label>
                <Input
                  id={`device-tag-value-${role.role}`}
                  value={tagValue}
                  onChange={(event) => setTagValue(event.target.value)}
                  placeholder="core"
                />
              </div>
              <div className="flex items-end gap-2">
                <Button
                  type="button"
                  variant="secondary"
                  onClick={() => {
                    setSearch('');
                    setSiteId('');
                    setProviderId('');
                    setPlatform('');
                    setVendor('');
                    setTagKey('');
                    setTagValue('');
                  }}
                >
                  Clear filters
                </Button>
              </div>
            </div>
          </div>

          <div className="flex min-h-0 flex-1 flex-col gap-3">
            <div className="flex flex-wrap items-center justify-between gap-2 text-sm text-muted-foreground">
              <span>
                {deviceSearch.isLoading
                  ? 'Searching devices...'
                  : `${total} matching device${total === 1 ? '' : 's'}`}
              </span>
              <div className="flex items-center gap-2">
                {selectedDeviceIds.length > 0 && (
                  <Button type="button" variant="ghost" size="sm" onClick={clearSelection}>
                    Clear selection
                  </Button>
                )}
                {canSelectMultiple && (
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={handleSelectAllMatching}
                    disabled={selectingAll || deviceSearch.isLoading || total === 0}
                  >
                    {selectingAll && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                    Select all matching
                  </Button>
                )}
              </div>
            </div>

            {(selectAllMessage || selectAllError) && (
              <div
                className={cn(
                  'rounded-md border px-3 py-2 text-sm',
                  selectAllError
                    ? 'border-destructive/30 bg-destructive/10 text-destructive'
                    : 'border-border bg-muted text-muted-foreground',
                )}
              >
                {selectAllError || selectAllMessage}
              </div>
            )}

            <div className="min-h-0 flex-1 overflow-auto rounded-md border border-border">
              {deviceSearch.error ? (
                <div className="p-6 text-sm text-destructive">
                  {deviceSearch.error instanceof Error
                    ? deviceSearch.error.message
                    : 'Failed to load devices.'}
                </div>
              ) : deviceSearch.isLoading ? (
                <div className="flex h-full items-center justify-center gap-2 p-6 text-sm text-muted-foreground">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  Loading devices...
                </div>
              ) : devices.length === 0 ? (
                <div className="p-6 text-center text-sm text-muted-foreground">
                  No devices match the current filters.
                </div>
              ) : (
                <div className="divide-y divide-border">
                  {devices.map((device) => {
                    const selected = selectedSet.has(device.id);
                    return (
                      <div
                        key={device.id}
                        role="button"
                        tabIndex={0}
                        className={cn(
                          'flex w-full items-start gap-3 px-4 py-3 text-left transition-colors hover:bg-muted/60',
                          selected && 'bg-muted',
                        )}
                        onClick={() => toggleDevice(device)}
                        onKeyDown={(event) => {
                          if (event.key === 'Enter' || event.key === ' ') {
                            event.preventDefault();
                            toggleDevice(device);
                          }
                        }}
                      >
                        {canSelectMultiple ? (
                          <Checkbox
                            className="mt-1"
                            checked={selected}
                            aria-label={`Select ${device.name}`}
                            onCheckedChange={() => toggleDevice(device)}
                            onClick={(event) => event.stopPropagation()}
                          />
                        ) : (
                          <span
                            className={cn(
                              'mt-1 flex h-4 w-4 items-center justify-center rounded-full border border-border',
                              selected && 'border-primary bg-primary text-primary-foreground',
                            )}
                          >
                            {selected && <Check className="h-3 w-3" />}
                          </span>
                        )}
                        <span className="min-w-0 flex-1">
                          <span className="block truncate font-medium text-foreground">
                            {device.display_name || device.name}
                          </span>
                          <span className="block truncate text-xs text-muted-foreground">
                            {deviceDescription(device)}
                          </span>
                          <span className="mt-1 flex flex-wrap gap-1">
                            <Badge variant="secondary" className="text-xs">
                              Source: {sourceLabel(device.provider_id, providersById)}
                            </Badge>
                            {device.sync_status === 'stale' && (
                              <Badge
                                variant="outline"
                                className="text-xs"
                                title="Not seen in the provider's latest sync"
                              >
                                Stale
                              </Badge>
                            )}
                            {device.maintenance_state && device.maintenance_state !== 'active' && (
                              <Badge
                                variant="outline"
                                className="text-xs"
                                title={maintenanceStateTitle(device)}
                              >
                                {maintenanceStateLabel(device)}
                              </Badge>
                            )}
                          </span>
                          {Object.keys(effectiveTags(device)).length > 0 && (
                            <span className="mt-1 flex flex-wrap gap-1">
                              {Object.entries(effectiveTags(device))
                                .slice(0, 4)
                                .map(([key, value]) => (
                                  <Badge key={key} variant="outline" className="text-xs">
                                    {key}={String(value)}
                                  </Badge>
                                ))}
                            </span>
                          )}
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            <div className="flex items-center justify-between text-sm text-muted-foreground">
              <span>
                Page {Math.min(page, totalPages)} of {totalPages}
              </span>
              <div className="flex gap-2">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={page <= 1 || deviceSearch.isLoading}
                  onClick={() => setPage((current) => Math.max(1, current - 1))}
                >
                  Previous
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={page >= totalPages || deviceSearch.isLoading}
                  onClick={() => setPage((current) => current + 1)}
                >
                  Next
                </Button>
              </div>
            </div>
          </div>

          <DialogFooter className="border-t border-border pt-3">
            <Button type="button" variant="secondary" onClick={() => setOpen(false)}>
              Done
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
