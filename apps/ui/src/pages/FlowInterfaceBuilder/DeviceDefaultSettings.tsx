// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * DeviceDefaultSettings - a device field's default in the form editor: devices
 * picked now, or a query the API resolves each time a run starts, with the
 * settings that allow and limit queries.
 */

import { useId, useMemo, useState } from 'react';
import { Plus, Trash2 } from 'lucide-react';

import { ConfirmDialog } from '../../components/ConfirmDialog';
import { TargetDeviceDefaultBadges } from '../../components/flow/TargetDeviceDefaultBadges';
import { TargetDevicePickerDialog } from '../../components/flow/TargetDevicePickerDialog';
import { Button } from '../../components/ui/button';
import { ChipInput } from '../../components/ui/chip-input';
import { Input } from '../../components/ui/input';
import { Label } from '../../components/ui/label';
import { MultiSelect, type MultiSelectOption } from '../../components/ui/multi-select';
import { RadioGroup, RadioGroupItem } from '../../components/ui/radio-group';
import { normalizeDeviceIdList } from '../../lib/deviceIdList';
import {
  MAINTENANCE_STATES,
  SCALAR_FILTERS,
  SYNC_STATUSES,
  TAG_PREFIX,
  deviceQueryIssues,
  deviceQuerySettingsIssues,
  hasQueryKey,
  queryFilters,
} from '../../lib/deviceQuery';
import { effectiveTags } from '../../lib/effective-tags';
import { useDeviceSearch, usePreviewResolve, useSites } from '../../lib/queries';
import { useProviderFilterOptions } from '../../lib/useProviderNames';
import { Setting, Switch } from './FileFieldSettings';
import { NULL_FILTER_VALUE } from './optionSourceAuthoring';

interface DeviceDefaultSettingsProps {
  data: Record<string, unknown>;
  config: Record<string, unknown>;
  update: (patch: Record<string, unknown>) => void;
  flowId?: string;
  /** The field's config as last saved, which the match check runs against. */
  savedConfig?: Record<string, unknown>;
}

type DefaultKind = 'devices' | 'query';

export function DeviceDefaultSettings({
  data,
  config,
  update,
  flowId,
  savedConfig,
}: DeviceDefaultSettingsProps) {
  const value = data.default_value;
  const kind: DefaultKind = hasQueryKey(value) ? 'query' : 'devices';
  const deviceIds = normalizeDeviceIdList(value);
  const filterCount = queryFilters(value).length;
  const multiple = !!config.multiple;
  const allowQuery = config.allow_query === true;
  const settingsIssues = deviceQuerySettingsIssues(config, value);
  // The kind waiting for confirmation, because switching to it drops the default.
  const [pendingKind, setPendingKind] = useState<DefaultKind | null>(null);

  const switchTo = (next: DefaultKind) => {
    if (next === 'query') {
      update({ default_value: { query: {} }, config: { ...config, allow_query: true } });
    } else {
      // Queries stay allowed: a schedule or webhook may already send one.
      update({ default_value: undefined });
    }
  };
  const requestKind = (next: DefaultKind) => {
    if (next === kind) return;
    if (deviceIds.length > 0 || filterCount > 0) setPendingKind(next);
    else switchTo(next);
  };

  return (
    <>
      <Setting label="Default">
        <RadioGroup
          aria-label="Default"
          className="grid-cols-2"
          value={kind}
          onValueChange={(next) => requestKind(next as DefaultKind)}
        >
          <div className="flex items-center gap-2">
            <RadioGroupItem value="devices" id="device-default-devices" />
            <Label htmlFor="device-default-devices" className="text-sm font-normal">
              Preselected devices
            </Label>
          </div>
          <div className="flex items-center gap-2">
            <RadioGroupItem value="query" id="device-default-query" />
            <Label htmlFor="device-default-query" className="text-sm font-normal">
              Device query
            </Label>
          </div>
        </RadioGroup>

        {hasQueryKey(value) ? (
          <DeviceQueryEditor
            value={value}
            onChange={(filters) => update({ default_value: { query: filters } })}
          />
        ) : (
          <>
            <TargetDevicePickerDialog
              role={{
                role: (config.role as string) || (data.field_id as string) || 'target',
                description: (data.description as string | undefined) ?? null,
                required: false,
                multiple,
              }}
              selectedDeviceIds={deviceIds}
              onChange={(ids) =>
                update({
                  default_value: multiple
                    ? ids.length > 0
                      ? ids
                      : undefined
                    : (ids[0] ?? undefined),
                })
              }
            />
            <p className="text-xs text-muted-foreground">
              Defaults are selected only when the device is still available at run time.
            </p>
          </>
        )}
      </Setting>

      {hasQueryKey(value) && (
        <>
          {!multiple && (
            <p className="rounded-md bg-warning/10 px-3 py-2 text-xs text-warning">
              This target takes one device, so a query that matches more refuses the run. Turn on
              Multiple devices to allow several.
            </p>
          )}
          <DeviceQueryMatches
            data={data}
            config={config}
            value={value}
            flowId={flowId}
            savedConfig={savedConfig}
          />
        </>
      )}

      <Switch
        label="Allow device queries"
        description={
          kind === 'query' && allowQuery
            ? 'On because the default is a query.'
            : 'A schedule, a webhook or an API request may send a query instead of devices.'
        }
        checked={allowQuery}
        // Turning it off under a query default would make the form invalid.
        disabled={kind === 'query' && allowQuery}
        onToggle={() => update({ config: { ...config, allow_query: !allowQuery } })}
      />
      <IssueText message={settingsIssues.allowQuery} />

      {(allowQuery || config.query_max_devices != null) && (
        <Setting label="Most devices a query may match" htmlFor="query-max-devices">
          <Input
            id="query-max-devices"
            type="number"
            min={1}
            step={1}
            className="h-8 text-sm"
            value={config.query_max_devices == null ? '' : String(config.query_max_devices)}
            onChange={(e) =>
              update({
                config: {
                  ...config,
                  query_max_devices: e.target.value === '' ? undefined : Number(e.target.value),
                },
              })
            }
            aria-invalid={settingsIssues.maxDevices ? true : undefined}
            placeholder="Platform limit"
          />
          <IssueText message={settingsIssues.maxDevices} />
          <p className="text-xs text-muted-foreground">
            A query that matches more refuses the run. The platform limit always applies.
          </p>
        </Setting>
      )}

      <ConfirmDialog
        open={pendingKind !== null}
        onOpenChange={(open) => {
          if (!open) setPendingKind(null);
        }}
        title={pendingKind === 'query' ? 'Replace the default devices?' : 'Replace the query?'}
        description={
          pendingKind === 'query'
            ? `This removes the preselected devices (${deviceIds.length}). You then build a query instead.`
            : `This removes the query and its filters (${filterCount}). You then pick devices instead.`
        }
        confirmLabel="Replace"
        onConfirm={() => {
          if (pendingKind) switchTo(pendingKind);
        }}
      />
    </>
  );
}

function IssueText({ message }: { message: string | null | undefined }) {
  return message ? (
    <p role="alert" className="text-xs text-destructive">
      {message}
    </p>
  ) : null;
}

const FILTER_LABELS: Record<(typeof SCALAR_FILTERS)[number], string> = {
  site_id: 'Site',
  provider_id: 'Inventory source',
  platform: 'Platform',
  maintenance_state: 'Maintenance state',
  sync_status: 'Sync status',
};

/** A filter's stored value as the list its control shows. */
function filterValues(value: unknown): string[] {
  return (Array.isArray(value) ? value : [value])
    .filter((item) => item != null && item !== '')
    .map((item) => (typeof item === 'object' ? JSON.stringify(item) : String(item)));
}

/**
 * The query's filters, one block each. An unfinished filter is stored as it is
 * and reported: leaving it out would widen the query without a word.
 */
function DeviceQueryEditor({
  value,
  onChange,
}: {
  value: { query: unknown };
  onChange: (filters: Record<string, unknown>) => void;
}) {
  const entries = editorFilters(value);
  const issues = deviceQueryIssues({ ...value, query: Object.fromEntries(entries) });
  const keys = entries.map(([key]) => key.trim());

  // A tag name another filter has cannot be stored (keys are unique). It waits
  // here while its filter is stored with a blank name, so the query is invalid
  // rather than wrong. Only one filter can have the blank name, so this belongs
  // to that filter wherever it moves.
  const [takenName, setTakenName] = useState<string | null>(null);

  const store = (next: [string, unknown][], waiting: string | null) => {
    let stillWaiting = next.some(([key]) => key === TAG_PREFIX) ? waiting : null;
    let stored = next;
    if (stillWaiting !== null && !hasTag(next, stillWaiting)) {
      const freed = `${TAG_PREFIX}${stillWaiting}`;
      stored = next.map(([key, v]) => [key === TAG_PREFIX ? freed : key, v]);
      stillWaiting = null;
    }
    setTakenName(stillWaiting);
    onChange(Object.fromEntries(stored));
  };
  const replaceEntry = (index: number, key: string, filterValue: unknown) =>
    entries.map((entry, i): [string, unknown] => (i === index ? [key, filterValue] : entry));

  const renameTag = (index: number, name: string) => {
    const [key, filterValue] = entries[index];
    const others = entries.filter((_, i) => i !== index);
    const waiting = key === TAG_PREFIX ? null : takenName;
    if (!hasTag(others, name)) {
      store(replaceEntry(index, `${TAG_PREFIX}${name}`, filterValue), waiting);
    } else if (!others.some(([other]) => other === TAG_PREFIX)) {
      store(replaceEntry(index, TAG_PREFIX, filterValue), name);
    }
  };

  return (
    <div className="space-y-2" data-testid="device-query-editor">
      <p className="text-xs text-muted-foreground">
        A run started without picked devices targets the ones that match at that moment. A device
        must match all filters, and any one value of each.
      </p>
      {entries.map(([key, filterValue], index) => (
        <QueryFilterRow
          key={index}
          filterKey={key}
          values={filterValues(filterValue)}
          otherKeys={keys.filter((_, i) => i !== index)}
          issue={issues.find((issue) => issue.filter === key)?.message}
          takenName={key === TAG_PREFIX ? takenName : null}
          onKindChange={(nextKey) =>
            store(replaceEntry(index, nextKey, []), key === TAG_PREFIX ? null : takenName)
          }
          onTagNameChange={(name) => renameTag(index, name)}
          onValuesChange={(values) =>
            store(replaceEntry(index, key, values.length === 1 ? values[0] : values), takenName)
          }
          onRemove={() =>
            store(
              entries.filter((_, i) => i !== index),
              takenName,
            )
          }
        />
      ))}
      {issues
        .filter((issue) => issue.filter === null)
        .map((issue) => (
          <IssueText key={issue.message} message={issue.message} />
        ))}
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="w-full gap-1.5 text-xs"
        // One unnamed filter at a time: a second would overwrite the first.
        disabled={keys.includes('')}
        onClick={() => onChange({ ...Object.fromEntries(entries), '': [] })}
      >
        <Plus className="h-3.5 w-3.5" />
        Add filter
      </Button>
    </div>
  );
}

/**
 * The filters under the names the server reads: it ignores spaces around a name,
 * and of two that then agree the later one counts. A tag name keeps its trailing
 * space, which may be the middle of a name being typed.
 */
function editorFilters(value: { query: unknown }): [string, unknown][] {
  const byName = new Map<string, [string, unknown]>();
  for (const [key, filterValue] of queryFilters(value)) {
    const name = key.trim();
    byName.set(name, [name.startsWith(TAG_PREFIX) ? key.trimStart() : name, filterValue]);
  }
  return [...byName.values()];
}

/** Whether a filter already uses this tag; the server ignores spaces around the name. */
function hasTag(entries: [string, unknown][], name: string): boolean {
  return entries.some(([key]) => key.trim() === `${TAG_PREFIX}${name.trim()}`);
}

/** What the inventory's first devices offer as platforms, tags and sources. */
function useInventorySuggestions() {
  const { data } = useDeviceSearch({ page: 1, per_page: 200, sort_by: 'name', sort_dir: 'asc' });
  return useMemo(() => {
    const platforms = new Set<string>();
    const providers = new Set<string>(['local']);
    const tags = new Map<string, Set<string>>();
    for (const device of data?.items ?? []) {
      if (device.platform) platforms.add(device.platform);
      if (device.provider_id) providers.add(device.provider_id);
      for (const [name, tagValue] of Object.entries(effectiveTags(device))) {
        if (!tags.has(name)) tags.set(name, new Set());
        if (tagValue != null && tagValue !== '') tags.get(name)!.add(String(tagValue));
      }
    }
    return { platforms: [...platforms].sort(), providers: [...providers], tags };
  }, [data]);
}

function QueryFilterRow({
  filterKey,
  values,
  otherKeys,
  issue,
  takenName,
  onKindChange,
  onTagNameChange,
  onValuesChange,
  onRemove,
}: {
  filterKey: string;
  values: string[];
  otherKeys: string[];
  issue: string | undefined;
  /** The name typed for this tag filter that another filter already has. */
  takenName: string | null;
  onKindChange: (key: string) => void;
  onTagNameChange: (name: string) => void;
  onValuesChange: (values: string[]) => void;
  onRemove: () => void;
}) {
  const suggestions = useInventorySuggestions();
  const isTag = filterKey.startsWith(TAG_PREFIX);
  const known = (SCALAR_FILTERS as readonly string[]).includes(filterKey);
  const tagName = takenName ?? filterKey.slice(TAG_PREFIX.length);
  const tagNames = [...suggestions.tags.keys()].sort();
  const listId = useId();
  const label = isTag
    ? `Tag ${tagName}`
    : known
      ? FILTER_LABELS[filterKey as (typeof SCALAR_FILTERS)[number]]
      : filterKey;

  return (
    <div
      role="group"
      aria-label={`Filter ${label}`.trim()}
      className="space-y-2 rounded-md border border-border p-2"
    >
      <div className="flex items-center gap-2">
        <select
          aria-label="Filter by"
          className="h-8 min-w-0 flex-1 rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
          value={isTag ? TAG_PREFIX : filterKey}
          onChange={(e) => onKindChange(e.target.value)}
        >
          {filterKey === '' && <option value="">Choose a filter…</option>}
          {!known && !isTag && filterKey !== '' && <option value={filterKey}>{filterKey}</option>}
          {SCALAR_FILTERS.map((name) => (
            <option key={name} value={name} disabled={otherKeys.includes(name)}>
              {FILTER_LABELS[name]}
            </option>
          ))}
          <option value={TAG_PREFIX} disabled={otherKeys.includes(TAG_PREFIX)}>
            Tag
          </option>
        </select>
        {isTag && (
          <>
            <Input
              aria-label="Tag name"
              className="h-8 min-w-0 flex-1 text-sm font-mono"
              value={tagName}
              list={listId}
              onChange={(e) => onTagNameChange(e.target.value)}
              // Spaces stay while typing, since a tag name may hold them.
              onBlur={(e) => {
                const trimmed = e.target.value.trim();
                if (trimmed !== e.target.value) onTagNameChange(trimmed);
              }}
              placeholder="tag name"
            />
            <datalist id={listId}>
              {tagNames.map((name) => (
                <option key={name} value={name} />
              ))}
            </datalist>
          </>
        )}
        <button
          type="button"
          onClick={onRemove}
          className="shrink-0 p-1 text-muted-foreground hover:text-destructive"
          aria-label={`Remove filter ${label}`.trim()}
        >
          <Trash2 className="h-3.5 w-3.5" />
        </button>
      </div>

      {filterKey !== '' && (
        <FilterValues
          filterKey={filterKey}
          label={label}
          values={values}
          onChange={onValuesChange}
          suggestions={suggestions}
        />
      )}
      {filterKey === 'platform' && (
        <p className="text-xs text-muted-foreground">
          Part of a platform name is enough: ios also matches ios-xe.
        </p>
      )}
      <IssueText
        message={takenName !== null ? `Another filter already uses the tag "${takenName}".` : issue}
      />
    </div>
  );
}

function FilterValues({
  filterKey,
  label,
  values,
  onChange,
  suggestions,
}: {
  filterKey: string;
  label: string;
  values: string[];
  onChange: (values: string[]) => void;
  suggestions: ReturnType<typeof useInventorySuggestions>;
}) {
  const { data: sites = [] } = useSites();
  const seenProviders = useMemo(
    () =>
      filterKey === 'provider_id'
        ? [...new Set([...suggestions.providers, ...values])]
        : suggestions.providers,
    [filterKey, suggestions.providers, values],
  );
  const providerOptions = useProviderFilterOptions(seenProviders);

  let options: MultiSelectOption[] | null = null;
  if (filterKey === 'site_id') {
    options = [
      { value: NULL_FILTER_VALUE, label: 'No site' },
      ...sites.map((site) => ({ value: site.id, label: site.display_name || site.name })),
    ];
  } else if (filterKey === 'provider_id') {
    options = providerOptions.map(({ value, label }) => ({ value, label: label ?? value }));
  } else if (filterKey === 'maintenance_state') {
    options = MAINTENANCE_STATES.map((state) => ({ value: state, label: state }));
  } else if (filterKey === 'sync_status') {
    options = SYNC_STATUSES.map((status) => ({ value: status, label: status }));
  }

  if (options) {
    const offered = options;
    // A stored value the lists do not have (a deleted site) stays visible.
    const missing = values.filter((v) => !offered.some((option) => option.value === v));
    return (
      <MultiSelect
        ariaLabel={`${label} values`}
        placeholder="Choose values"
        options={[...offered, ...missing.map((v) => ({ value: v, label: v }))]}
        selected={values}
        onChange={(next) => {
          // "No site" stands alone: choosing it replaces the sites, and the other way round.
          if (filterKey !== 'site_id' || !next.includes(NULL_FILTER_VALUE)) onChange(next);
          else if (!values.includes(NULL_FILTER_VALUE)) onChange([NULL_FILTER_VALUE]);
          else onChange(next.length > 1 ? next.filter((v) => v !== NULL_FILTER_VALUE) : next);
        }}
      />
    );
  }

  const known =
    filterKey === 'platform'
      ? suggestions.platforms
      : [...(suggestions.tags.get(filterKey.slice(TAG_PREFIX.length).trim()) ?? [])].sort();
  return (
    <ChipInput
      aria-label={`${label} values`}
      placeholder="Type a value, then Enter"
      values={values}
      onChange={onChange}
      // Values may hold spaces.
      separators={[',']}
      getSuggestions={(pending) =>
        known.filter((v) => v.toLowerCase().includes(pending.toLowerCase()) && !values.includes(v))
      }
    />
  );
}

const SHOWN_MATCHES = 10;

/**
 * Which devices the query matches now, answered by the server's own dry run.
 * The dry run reads the saved form, so it is offered once the field's settings
 * are saved; the query itself is sent along and need not be.
 */
function DeviceQueryMatches({
  data,
  config,
  value,
  flowId,
  savedConfig,
}: Pick<DeviceDefaultSettingsProps, 'data' | 'config' | 'flowId' | 'savedConfig'> & {
  value: { query: unknown };
}) {
  const preview = usePreviewResolve();
  const [checked, setChecked] = useState<string | null>(null);
  const role = typeof config.role === 'string' ? config.role.trim() : '';
  const fieldId = (data.field_id as string) || role;
  const settingsSaved =
    !!flowId &&
    savedConfig?.allow_query === true &&
    JSON.stringify(savedConfig) === JSON.stringify(config);
  const queryValid = deviceQueryIssues(value).length === 0;
  const signature = JSON.stringify([value, savedConfig]);
  const current = settingsSaved && checked === signature;

  const matches = preview.data?.related_targets?.[role || fieldId] ?? [];
  // The dry run judges the whole form; only this field's answers belong here.
  const errors = (preview.data?.errors ?? []).filter((error) =>
    [`Field '${fieldId}'`, `Target field '${fieldId}'`, `Target field '${data.label}'`].some(
      (prefix) => error.startsWith(prefix),
    ),
  );

  return (
    <div className="space-y-1.5" aria-live="polite">
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="text-xs"
        disabled={!settingsSaved || !queryValid || preview.isPending}
        onClick={() => {
          setChecked(signature);
          preview.mutate({
            flowId: flowId!,
            body: { submitted_values: { [fieldId]: value } },
          });
        }}
      >
        {preview.isPending ? 'Checking…' : 'Show matching devices'}
      </Button>
      {!settingsSaved && (
        <p className="text-xs text-muted-foreground">
          Save the flow to check which devices match now.
        </p>
      )}
      {current && preview.isError && <IssueText message={preview.error.message} />}
      {current && preview.isSuccess && (
        <>
          {errors.map((error) => (
            <IssueText key={error} message={error} />
          ))}
          {matches.length > 0 ? (
            <>
              <p className="text-xs text-foreground">
                {matches.length === 1 ? '1 device matches' : `${matches.length} devices match`} now.
              </p>
              <TargetDeviceDefaultBadges value={matches.slice(0, SHOWN_MATCHES)} label="" />
              {matches.length > SHOWN_MATCHES && (
                <p className="text-xs text-muted-foreground">
                  and {matches.length - SHOWN_MATCHES} more
                </p>
              )}
            </>
          ) : (
            errors.length === 0 && (
              <p className="text-xs text-muted-foreground">
                The query matches no device, or more than it may target.
              </p>
            )
          )}
        </>
      )}
    </div>
  );
}
