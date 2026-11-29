// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * InventoryProviderForm - create and edit form for an inventory provider.
 *
 * The config fields are not hard-coded: the chosen provider type's JSON Schema
 * comes from the registry and is rendered from it, so a plugin-supplied
 * provider gets a real form with no UI change. A dirty form guards navigation
 * away.
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ChevronDown, ChevronRight } from 'lucide-react';

import { useInventoryObjectTypes } from '../api/hooks/inventoryObjects';

import {
  createInventoryProvider,
  getInventoryProvider,
  listGitRepositories,
  listInventoryProviderTypes,
  updateInventoryProvider,
} from '@/api/client';
import type {
  InventoryProviderConfigCreate,
  InventoryProviderConfigUpdate,
  InventoryProviderTypeInfo,
} from '@/api/contract';
import {
  buildInitialConfig,
  hydrateConfig,
  SchemaForm,
  type JsonSchema,
  type ReferenceOption,
  type ReferenceState,
} from '@/components/SchemaForm';
import { useAuth } from '@/auth';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { InventoryFilterBuilder } from '@/components/inventory/InventoryFilterBuilder';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Textarea } from '@/components/ui/textarea';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { PageHeader } from '@/layout/PageHeader';

type Mode = 'create' | 'edit';

/** Heading for types whose plugin names no family. */
const UNGROUPED = 'Other';
const NETBOX_FILTER_FIELDS = ['inventory_filter'] as const;

/**
 * Devices and sites are the platform's own tables, with their own pages, targeting and
 * site tree, so every provider reads them and `object_types` never names them. They are
 * still shown in the picker: a list that silently omitted them would read as "this
 * provider syncs nothing" for the default selection, which is exactly wrong.
 */
const ALWAYS_SYNCED = [
  { id: 'device', label: 'Devices', hint: undefined },
  {
    id: 'site',
    label: 'Sites',
    // A provider's sites arrive with whatever it puts above them: the NetBox one reads
    // regions or site groups on every sync and stores them as the sites its own sites
    // hang from. They are not a separate object type and cannot be deselected, so a
    // list naming only "Sites" understates what this pulls.
    hint: 'and the hierarchy each provider places above them',
  },
] as const;

function isJsonObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function providerTypeSchema(
  types: InventoryProviderTypeInfo[],
  providerType: string,
): InventoryProviderTypeInfo | undefined {
  return types.find((entry) => entry.provider_type === providerType);
}

export default function InventoryProviderForm() {
  const { providerId } = useParams<{ providerId: string }>();
  const { hasRole } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const mode: Mode = location.pathname.includes('/edit') ? 'edit' : 'create';
  const isEditing = mode === 'edit';

  const typesQuery = useQuery({
    queryKey: ['inventory-provider-types'],
    queryFn: listInventoryProviderTypes,
  });

  const providerQuery = useQuery({
    queryKey: ['inventory-provider', providerId],
    queryFn: () => getInventoryProvider(providerId!),
    enabled: isEditing && !!providerId,
  });

  const gitRepositoriesQuery = useQuery({
    queryKey: ['git-repositories'],
    queryFn: listGitRepositories,
  });

  const [providerType, setProviderType] = useState('');
  const [providerName, setProviderName] = useState('');
  const [enabled, setEnabled] = useState(true);
  const [syncIntervalMinutes, setSyncIntervalMinutes] = useState('30');
  const [deltaSyncEnabled, setDeltaSyncEnabled] = useState(false);
  const [stepSyncEnabled, setStepSyncEnabled] = useState(false);
  const [fullReconcileHours, setFullReconcileHours] = useState('24');
  // null = every object type the provider serves (including ones a plugin
  // upgrade adds); a list restricts the sync to those types. A new provider
  // starts at [] -- devices and sites only -- because a plugin can serve fifty
  // families and syncing all of them is a decision, not a default.
  const [objectTypes, setObjectTypes] = useState<string[] | null>([]);
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>({});
  const [config, setConfig] = useState<Record<string, unknown>>({});
  const [configErrors, setConfigErrors] = useState<Record<string, string>>({});
  // Inventory filter rules are edited beside the schema form, not by it, so their
  // errors arrive separately; Save waits on both.
  const [filterErrors, setFilterErrors] = useState<Record<string, string>>({});
  const [initialConfigJson, setInitialConfigJson] = useState('{}');
  const [rawMode, setRawMode] = useState(false);
  const [rawText, setRawText] = useState('{}');
  const [rawError, setRawError] = useState<string | null>(null);
  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const selectedProviderType = useMemo(
    () => providerTypeSchema(typesQuery.data ?? [], providerType),
    [providerType, typesQuery.data],
  );
  const objectTypeManifests = useInventoryObjectTypes(
    isEditing ? providerId : undefined,
    isEditing ? undefined : providerType || undefined,
  );
  // What this provider can sync, and only for a provider that exists: on create there is
  // no instance to have described itself yet, so the plugin's list is all there is. Once
  // one has, its own families -- a NetBox plugin's models, a later release's tables --
  // are here too, and the plugin's list could never have named them.
  const servedObjectTypes = useMemo<string[]>(() => {
    const offered: string[] =
      providerQuery.data?.served_object_types ?? selectedProviderType?.supported_resources ?? [];
    return offered.filter((resource) => resource !== 'device' && resource !== 'site').sort();
  }, [providerQuery.data?.served_object_types, selectedProviderType]);
  const objectTypeLabel = (typeId: string): string => {
    const manifest = (objectTypeManifests.data ?? []).find((type) => type.id === typeId);
    return manifest ? (manifest.plural ?? manifest.display_name) : typeId;
  };

  // A plugin that reads a whole source system registers a type per family -- the NetBox
  // one registers fifty -- and fifty checkboxes in a row are not a choice anyone can
  // make. Each type names the family it belongs to, and the picker is that grouping.
  const objectTypeGroups = useMemo(() => {
    const manifests = objectTypeManifests.data ?? [];
    const byGroup = new Map<string, string[]>();
    for (const typeId of servedObjectTypes) {
      const group = manifests.find((type) => type.id === typeId)?.group || UNGROUPED;
      const members = byGroup.get(group);
      if (members) {
        members.push(typeId);
      } else {
        byGroup.set(group, [typeId]);
      }
    }
    return (
      [...byGroup.entries()]
        .map(([group, typeIds]) => ({
          group,
          // Sorted by what the reader sees, not by the id behind it.
          typeIds: [...typeIds].sort((a, b) =>
            objectTypeLabel(a).localeCompare(objectTypeLabel(b)),
          ),
        }))
        // Whatever the plugin did not place goes last, under one heading.
        .sort((a, b) =>
          a.group === UNGROUPED ? 1 : b.group === UNGROUPED ? -1 : a.group.localeCompare(b.group),
        )
    );
  }, [objectTypeManifests.data, servedObjectTypes]);

  const isObjectTypeSelected = (typeId: string) =>
    objectTypes === null || objectTypes.includes(typeId);

  const applyObjectTypes = (next: Set<string>) => {
    const selected = servedObjectTypes.filter((id) => next.has(id));
    // Everything ticked is stored as null, which means "every type this provider
    // serves" -- so a family a plugin upgrade adds is synced without a visit here.
    setObjectTypes(selected.length === servedObjectTypes.length ? null : selected);
  };

  const toggleObjectType = (typeId: string, group: string) => {
    // Acting inside a group pins it open: it would otherwise fold shut under the
    // reader the moment they unticked its last type.
    setExpandedGroups((current) => ({ ...current, [group]: true }));
    const active = new Set(objectTypes ?? servedObjectTypes);
    if (active.has(typeId)) {
      active.delete(typeId);
    } else {
      active.add(typeId);
    }
    applyObjectTypes(active);
  };

  const toggleObjectTypeGroup = (group: string, typeIds: readonly string[]) => {
    setExpandedGroups((current) => ({ ...current, [group]: true }));
    const active = new Set(objectTypes ?? servedObjectTypes);
    const everyMemberSelected = typeIds.every((id) => active.has(id));
    for (const id of typeIds) {
      if (everyMemberSelected) {
        active.delete(id);
      } else {
        active.add(id);
      }
    }
    applyObjectTypes(active);
  };

  // A different provider type serves different object types: start from "none".
  useEffect(() => {
    if (!isEditing) setObjectTypes([]);
  }, [isEditing, providerType]);
  const configSchema = (selectedProviderType?.config_schema ?? {}) as JsonSchema;
  const builtForTypeRef = useRef<string | null>(null);

  const references = useMemo<Record<string, ReferenceOption[]>>(
    () => ({
      git_repository: (gitRepositoriesQuery.data ?? []).map((repo) => ({
        value: repo.id,
        label: repo.name,
      })),
    }),
    [gitRepositoriesQuery.data],
  );
  const referenceStates = useMemo<Record<string, ReferenceState>>(
    () => ({
      git_repository: {
        loading: gitRepositoriesQuery.isLoading,
        error: gitRepositoriesQuery.error
          ? gitRepositoriesQuery.error instanceof Error
            ? gitRepositoriesQuery.error.message
            : 'Failed to load Git repositories.'
          : undefined,
      },
    }),
    [gitRepositoriesQuery.error, gitRepositoriesQuery.isLoading],
  );

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({
        providerType,
        providerName,
        enabled,
        syncIntervalMinutes,
        deltaSyncEnabled,
        fullReconcileHours,
        stepSyncEnabled,
        objectTypes,
        config,
      }),
    [
      config,
      deltaSyncEnabled,
      enabled,
      fullReconcileHours,
      objectTypes,
      providerName,
      providerType,
      stepSyncEnabled,
      syncIntervalMinutes,
    ],
  );

  const isDirty = useFormDirtyState(formSnapshot, {
    isReady: formInitialized,
    resetKey: `${mode}:${providerId ?? 'new'}:${location.key}`,
  });

  const detailPath = providerId
    ? `/settings/inventory-providers/${providerId}`
    : '/settings/inventory-providers';
  const cancelPath = isEditing ? detailPath : '/settings/inventory-providers';
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${providerId ?? 'new'}:${location.key}`,
  });

  useEffect(() => {
    setProviderType('');
    setProviderName('');
    setEnabled(true);
    setSyncIntervalMinutes('30');
    setDeltaSyncEnabled(false);
    setStepSyncEnabled(false);
    setFullReconcileHours('24');
    setConfig({});
    setConfigErrors({});
    setFilterErrors({});
    setInitialConfigJson('{}');
    setRawMode(false);
    setRawText('{}');
    setRawError(null);
    builtForTypeRef.current = null;
    setFormInitialized(false);
    setSaving(false);
    setError(null);
  }, [location.key, providerId]);

  useEffect(() => {
    if (formInitialized || typesQuery.isLoading) {
      return;
    }

    if (mode === 'create') {
      const firstType = typesQuery.data?.[0];
      const providerTypeId = firstType?.provider_type ?? '';
      setProviderType(providerTypeId);
      setProviderName('');
      setEnabled(true);
      setSyncIntervalMinutes('30');
      if (firstType) {
        const initial = buildInitialConfig(
          firstType.config_schema as JsonSchema,
          firstType.default_config as Record<string, unknown>,
        );
        setConfig(initial);
        setInitialConfigJson(JSON.stringify(initial));
        setRawText(JSON.stringify(initial, null, 2));
        builtForTypeRef.current = providerTypeId;
      }
      setFormInitialized(true);
      return;
    }

    if (!providerQuery.data) {
      return;
    }

    const provider = providerQuery.data;
    const existing = isJsonObject(provider.config_redacted) ? provider.config_redacted : {};
    const providerTypeInfo = providerTypeSchema(typesQuery.data ?? [], provider.provider_type);
    const initial = providerTypeInfo
      ? hydrateConfig(
          (providerTypeInfo.config_schema ?? {}) as JsonSchema,
          isJsonObject(providerTypeInfo.default_config) ? providerTypeInfo.default_config : {},
          existing,
        )
      : existing;
    setProviderType(provider.provider_type);
    setProviderName(provider.name);
    setEnabled(provider.enabled);
    setSyncIntervalMinutes(String(Math.round((provider.sync_interval_seconds ?? 0) / 60)));
    setDeltaSyncEnabled(provider.delta_sync_enabled ?? false);
    setStepSyncEnabled(provider.step_sync_enabled ?? false);
    setFullReconcileHours(
      String(Math.round((provider.full_reconcile_interval_seconds ?? 86400) / 3600)),
    );
    setObjectTypes(provider.object_types ?? null);
    setConfig(initial);
    setInitialConfigJson(JSON.stringify(initial));
    setRawText(JSON.stringify(initial, null, 2));
    builtForTypeRef.current = provider.provider_type;
    setFormInitialized(true);
  }, [formInitialized, mode, providerQuery.data, typesQuery.data, typesQuery.isLoading]);

  // Create mode: rebuild the config defaults when the user switches provider type.
  useEffect(() => {
    if (!formInitialized || mode !== 'create' || !providerType || !selectedProviderType) {
      return;
    }
    if (builtForTypeRef.current === providerType) {
      return;
    }
    const initial = buildInitialConfig(
      configSchema,
      selectedProviderType.default_config as Record<string, unknown>,
    );
    setConfig(initial);
    setInitialConfigJson(JSON.stringify(initial));
    setRawText(JSON.stringify(initial, null, 2));
    setRawError(null);
    builtForTypeRef.current = providerType;
  }, [configSchema, formInitialized, mode, providerType, selectedProviderType]);

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Settings." />;
  }

  if (typesQuery.isLoading || (isEditing && providerQuery.isLoading)) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (typesQuery.error) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {typesQuery.error instanceof Error
          ? typesQuery.error.message
          : 'Failed to load provider types'}
      </div>
    );
  }

  if (isEditing && (providerQuery.error || !providerQuery.data)) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {providerQuery.error instanceof Error ? providerQuery.error.message : 'Provider not found'}
      </div>
    );
  }

  if ((typesQuery.data?.length ?? 0) === 0) {
    return (
      <div className="rounded-md border border-border bg-muted px-4 py-3 text-sm text-foreground">
        No inventory provider types are available.
      </div>
    );
  }

  const configValid = rawMode
    ? rawError === null
    : Object.keys(configErrors).length === 0 && Object.keys(filterErrors).length === 0;
  const canSubmit = !!providerType && !!providerName.trim() && configValid;

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);

    if (rawMode && rawError) {
      setError('Configuration JSON is invalid.');
      return;
    }
    if (!rawMode && Object.keys(filterErrors).length > 0) {
      setError('Fix the inventory filter rules before saving.');
      return;
    }

    const intervalText = syncIntervalMinutes.trim();
    const parsedMinutes = Number(intervalText);
    if (
      !intervalText ||
      !Number.isInteger(parsedMinutes) ||
      parsedMinutes < 0 ||
      parsedMinutes > 10080
    ) {
      setError('Auto sync interval must be a whole number of minutes between 0 and 10080.');
      return;
    }

    const reconcileText = fullReconcileHours.trim();
    const parsedHours = Number(reconcileText);
    if (!reconcileText || !Number.isInteger(parsedHours) || parsedHours < 0 || parsedHours > 168) {
      setError('Full reconcile interval must be a whole number of hours between 0 and 168.');
      return;
    }

    setSaving(true);

    try {
      const intervalSeconds = parsedMinutes * 60;
      const reconcileSeconds = parsedHours * 3600;
      let nextPath = detailPath;
      const configChanged = JSON.stringify(config) !== initialConfigJson;

      if (isEditing && providerId) {
        const payload: InventoryProviderConfigUpdate = {
          enabled,
          sync_interval_seconds: intervalSeconds,
          delta_sync_enabled: deltaSyncEnabled,
          full_reconcile_interval_seconds: reconcileSeconds,
          step_sync_enabled: stepSyncEnabled,
          object_types: objectTypes,
          ...(configChanged ? { config } : {}),
        };
        await updateInventoryProvider(providerId, payload);
        queryClient.invalidateQueries({ queryKey: ['inventory-provider', providerId] });
      } else {
        const payload: InventoryProviderConfigCreate = {
          provider_type: providerType as InventoryProviderConfigCreate['provider_type'],
          name: providerName.trim(),
          enabled,
          config,
          sync_interval_seconds: intervalSeconds,
          delta_sync_enabled: deltaSyncEnabled,
          full_reconcile_interval_seconds: reconcileSeconds,
          step_sync_enabled: stepSyncEnabled,
          object_types: objectTypes,
        };
        const created = await createInventoryProvider(payload);
        nextPath = `/settings/inventory-providers/${created.id}`;
      }

      queryClient.invalidateQueries({ queryKey: ['inventory-providers'] });
      allowNextNavigation(() => navigate(nextPath));
    } catch (submitError) {
      setError(submitError instanceof Error ? submitError.message : 'Failed to save provider');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction={isEditing ? 'Edit' : 'New'}
        titleEntity="Inventory Provider"
        itemName={isEditing ? providerQuery.data?.name : undefined}
        backTo={{ label: 'Inventory Providers', to: '/settings/inventory-providers' }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit} className="space-y-6">
        <Card>
          <CardHeader>
            <CardTitle>Provider Details</CardTitle>
            <CardDescription>
              Configure the provider connection and sync cadence for external inventory.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-6">
            <div className="grid gap-4 md:grid-cols-3">
              <div className="space-y-2">
                <Label htmlFor="provider-type">Provider Type</Label>
                <Select value={providerType} onValueChange={setProviderType} disabled={isEditing}>
                  <SelectTrigger id="provider-type">
                    <SelectValue placeholder="Select provider type" />
                  </SelectTrigger>
                  <SelectContent>
                    {(typesQuery.data ?? []).map((type) => (
                      <SelectItem key={type.provider_type} value={type.provider_type}>
                        {type.display_name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              <div className="space-y-2">
                <Label htmlFor="provider-name">
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="provider-name"
                  value={providerName}
                  onChange={(event) => setProviderName(event.target.value)}
                  placeholder="primary"
                  disabled={isEditing}
                />
              </div>

              <div className="flex items-end pb-2">
                <label className="flex items-center gap-2 text-sm">
                  <Checkbox
                    checked={enabled}
                    onCheckedChange={(checked) => setEnabled(checked === true)}
                  />
                  Enabled
                </label>
              </div>
            </div>

            <div className="space-y-2">
              <Label htmlFor="provider-sync-interval">Auto sync interval (minutes)</Label>
              <Input
                id="provider-sync-interval"
                type="number"
                min={0}
                max={10080}
                value={syncIntervalMinutes}
                onChange={(event) => setSyncIntervalMinutes(event.target.value)}
              />
              <p className="text-xs text-muted-foreground">
                Set to 0 to disable scheduled syncs. Missing resources are marked stale and restored
                if they reappear later.
              </p>
            </div>

            <div className="space-y-2">
              <label className="flex items-center gap-2 text-sm">
                <Checkbox
                  checked={deltaSyncEnabled}
                  onCheckedChange={(checked) => setDeltaSyncEnabled(checked === true)}
                />
                Read only what changed
              </label>
              <p className="text-xs text-muted-foreground">
                Ask this source what changed since the last sync instead of re-reading everything,
                where it can answer that. A source that cannot is read in full regardless.
              </p>
            </div>

            <div className="space-y-2">
              <Label htmlFor="provider-full-reconcile">Full reconcile every (hours)</Label>
              <Input
                id="provider-full-reconcile"
                type="number"
                min={0}
                max={168}
                value={fullReconcileHours}
                onChange={(event) => setFullReconcileHours(event.target.value)}
              />
              <p className="text-xs text-muted-foreground">
                A source cannot report what was deleted — a deleted record appears in no answer — so
                Hegemony re-reads everything on this cadence to notice. This is the longest a
                deleted record can linger. Set to 0 to reconcile on every sync.
              </p>
            </div>

            <div className="space-y-2">
              <label className="flex items-center gap-2 text-sm">
                <Checkbox
                  checked={stepSyncEnabled}
                  onCheckedChange={(checked) => setStepSyncEnabled(checked === true)}
                />
                Flows may sync this provider
              </label>
              <p className="text-xs text-muted-foreground">
                Lets an inventory.sync step start a sync of this provider while a run is going, so a
                flow sees a device the source has just created. Starting a sync is otherwise an
                admin action, and any operator who can edit a flow can add such a step.
              </p>
            </div>

            {servedObjectTypes.length > 0 && (
              <fieldset className="space-y-3">
                <legend className="text-sm font-medium">Object types to sync</legend>
                <p className="text-xs text-muted-foreground">
                  Devices and sites are always synced. Nothing else is until you tick it here, and
                  unticking a type stops fetching it and marks its rows stale on the next sync. With
                  every type ticked, a type a plugin upgrade adds is synced as well.
                </p>

                <div className="space-y-1 rounded-md border border-border p-3">
                  <p className="text-sm font-medium text-muted-foreground">Always synced</p>
                  <div className="ml-6 flex flex-wrap gap-x-6 gap-y-2">
                    {ALWAYS_SYNCED.map((entry) => (
                      <label
                        key={entry.id}
                        className="flex items-center gap-2 text-sm text-muted-foreground"
                        title="Devices and sites are the platform's own tables and cannot be deselected"
                      >
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-border"
                          checked
                          disabled
                          readOnly
                        />
                        {entry.label}
                        {entry.hint && <span className="text-xs">{entry.hint}</span>}
                      </label>
                    ))}
                  </div>
                </div>

                {objectTypeGroups.map(({ group, typeIds }) => {
                  const selectedCount = typeIds.filter(isObjectTypeSelected).length;
                  const expanded = expandedGroups[group] ?? selectedCount > 0;
                  return (
                    <div key={group} className="space-y-1 rounded-md border border-border p-3">
                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          className="text-muted-foreground hover:text-foreground"
                          aria-expanded={expanded}
                          aria-label={`${expanded ? 'Collapse' : 'Expand'} ${group}`}
                          onClick={() =>
                            setExpandedGroups((current) => ({ ...current, [group]: !expanded }))
                          }
                        >
                          {expanded ? (
                            <ChevronDown className="h-4 w-4" />
                          ) : (
                            <ChevronRight className="h-4 w-4" />
                          )}
                        </button>
                        <label className="flex items-center gap-2 text-sm font-medium">
                          <input
                            type="checkbox"
                            className="h-4 w-4 rounded border-border"
                            checked={selectedCount === typeIds.length}
                            ref={(element) => {
                              if (element) {
                                // The only way to show a partly-selected group: a tick would
                                // claim the whole family is synced, an empty box that none of
                                // it is.
                                element.indeterminate =
                                  selectedCount > 0 && selectedCount < typeIds.length;
                              }
                            }}
                            onChange={() => toggleObjectTypeGroup(group, typeIds)}
                          />
                          {group}
                        </label>
                        <span className="text-xs text-muted-foreground">
                          {selectedCount} of {typeIds.length}
                        </span>
                      </div>
                      {expanded && (
                        <div className="ml-6 flex flex-wrap gap-x-6 gap-y-2 pt-1">
                          {typeIds.map((typeId) => (
                            <label key={typeId} className="flex items-center gap-2 text-sm">
                              <input
                                type="checkbox"
                                className="h-4 w-4 rounded border-border"
                                checked={isObjectTypeSelected(typeId)}
                                onChange={() => toggleObjectType(typeId, group)}
                              />
                              {objectTypeLabel(typeId)}
                            </label>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })}
              </fieldset>
            )}

            <div className="space-y-3 border-t border-border pt-4">
              <div className="flex items-start justify-between gap-4">
                <div>
                  <p className="text-sm font-medium">Configuration</p>
                  {selectedProviderType && (
                    <p className="text-xs text-muted-foreground">
                      {selectedProviderType.display_name} — capabilities:{' '}
                      {selectedProviderType.capabilities.join(', ') || 'none'}.
                    </p>
                  )}
                </div>
                <label className="flex shrink-0 items-center gap-2 text-xs text-muted-foreground">
                  <Checkbox
                    checked={rawMode}
                    onCheckedChange={(checked) => {
                      const next = checked === true;
                      if (next) {
                        setRawText(JSON.stringify(config, null, 2));
                        setRawError(null);
                      }
                      setRawMode(next);
                    }}
                  />
                  Edit as raw JSON
                </label>
              </div>

              {rawMode ? (
                <div className="space-y-2">
                  <Textarea
                    id="provider-config"
                    value={rawText}
                    onChange={(event) => {
                      const next = event.target.value;
                      setRawText(next);
                      try {
                        const parsed: unknown = JSON.parse(next || '{}');
                        if (isJsonObject(parsed)) {
                          setConfig(parsed);
                          setRawError(null);
                        } else {
                          setRawError('Configuration must be a JSON object.');
                        }
                      } catch {
                        setRawError('Configuration must be valid JSON.');
                      }
                    }}
                    rows={14}
                    className="font-mono text-xs"
                    placeholder="{}"
                  />
                  {rawError && <p className="text-xs text-destructive">{rawError}</p>}
                </div>
              ) : selectedProviderType ? (
                <div className="space-y-4">
                  {providerType === 'netbox' && (
                    <InventoryFilterBuilder
                      config={config}
                      onChange={setConfig}
                      manifests={objectTypeManifests.data ?? []}
                      servedObjectTypes={servedObjectTypes}
                      selectedObjectTypes={objectTypes}
                      onValidityChange={setFilterErrors}
                    />
                  )}
                  <SchemaForm
                    key={providerType}
                    schema={configSchema}
                    value={config}
                    onChange={setConfig}
                    allowEnvAndFile
                    providerDefaults={
                      (selectedProviderType.default_config as Record<string, unknown>) ?? {}
                    }
                    references={references}
                    referenceStates={referenceStates}
                    omitFields={providerType === 'netbox' ? NETBOX_FILTER_FIELDS : undefined}
                    onValidityChange={setConfigErrors}
                  />
                </div>
              ) : (
                <p className="text-sm text-muted-foreground">
                  Select a provider type to configure it.
                </p>
              )}

              {isEditing && (
                <p className="text-xs text-muted-foreground">
                  Saved configuration is shown in redacted form; secret references are stored, not
                  the secret values themselves.
                </p>
              )}
            </div>

            <div className="flex gap-2 border-t border-border pt-4">
              <Button type="button" variant="secondary" onClick={() => navigate(cancelPath)}>
                Cancel
              </Button>
              <Button type="submit" disabled={saving || !canSubmit || (isEditing && !isDirty)}>
                {saving ? 'Saving…' : isEditing ? 'Save Changes' : 'Create Provider'}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
