// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { ArrowRight, Boxes } from 'lucide-react';

import {
  useInventoryObjectTypeCounts,
  useInventoryObjectTypes,
  useInventoryObjects,
} from '../api/hooks/inventoryObjects';
import type {
  InventoryObjectListParams,
  InventoryObjectRead,
  InventoryObjectTypeManifest,
} from '../api/contract';
import {
  DataTable,
  hasActiveTableFilters,
  selectFilterValues,
  textFilters,
  type Column,
  type SortState,
  type TableFilterState,
} from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { PageHeader } from '../layout/PageHeader';
import { BadgeCell } from '../lib/table-cells';
import { useProviderFilterOptions, useProviderNames } from '../lib/useProviderNames';
import { Card, CardContent } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { SearchableSelect } from '@/components/ui/searchable-select';

const DEFAULT_PER_PAGE = 10;
/**
 * Query-string key that scopes a type list to one or more providers
 * (`?provider=netbox:lab`). A provider's page links here with its own id, and
 * the table's Provider filter writes its selection back, so the URL stays
 * shareable.
 */
const PROVIDER_PARAM = 'provider';
function propertySchema(
  manifest: InventoryObjectTypeManifest | undefined,
  field: string,
): Record<string, unknown> {
  const schema = manifest?.field_schema as { properties?: Record<string, Record<string, unknown>> };
  return schema?.properties?.[field] ?? {};
}

function scalarField(manifest: InventoryObjectTypeManifest | undefined, field: string): boolean {
  const declared = propertySchema(manifest, field).type;
  const types = Array.isArray(declared) ? declared : [declared];
  return !types.includes('array') && !types.includes('object');
}

function schemaType(manifest: InventoryObjectTypeManifest | undefined, field: string) {
  const declared = propertySchema(manifest, field).type;
  return Array.isArray(declared) ? declared.find((type) => type !== 'null') : declared;
}

function schemaFilterOptions(manifest: InventoryObjectTypeManifest | undefined, field: string) {
  const schema = propertySchema(manifest, field);
  const values = Array.isArray(schema.enum)
    ? schema.enum
    : schemaType(manifest, field) === 'boolean'
      ? [true, false]
      : [];
  return values.map((value) => ({ value: String(value), label: String(value) }));
}

function renderValue(raw: unknown): ReactNode {
  if (raw == null) return '—';
  if (typeof raw === 'boolean') {
    return <Badge variant={raw ? 'secondary' : 'outline'}>{raw ? 'Yes' : 'No'}</Badge>;
  }
  if (Array.isArray(raw)) {
    return raw.length === 0 ? '—' : raw.map((value) => String(value)).join(', ');
  }
  if (typeof raw === 'object') {
    return <code className="text-xs">{JSON.stringify(raw)}</code>;
  }

  return String(raw);
}
function humanize(field: string): string {
  return field.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

function fieldValue(row: InventoryObjectRead, field: string): ReactNode {
  const top = row as unknown as Record<string, unknown>;
  const raw = field in top ? top[field] : (row.attributes ?? {})[field];
  return renderValue(raw);
}

function statusBadge(row: InventoryObjectRead): ReactNode {
  const stale = row.sync_status === 'stale';
  const title = !stale
    ? undefined
    : row.last_seen_at
      ? `Not seen since ${new Date(row.last_seen_at).toLocaleString()}`
      : 'Not seen in the last provider sync';
  return (
    <Badge variant={row.sync_status === 'active' ? 'secondary' : 'outline'} title={title}>
      {row.sync_status}
    </Badge>
  );
}

function providersFromSearch(params: URLSearchParams): string[] {
  const ids = params
    .getAll(PROVIDER_PARAM)
    .flatMap((value) => value.split(','))
    .map((value) => value.trim())
    .filter(Boolean);
  return Array.from(new Set(ids)).sort();
}

function filtersFromSearch(params: URLSearchParams): TableFilterState {
  const filters: TableFilterState = {};
  for (const [key, value] of params.entries()) {
    if (key.startsWith('filter_') && value) {
      filters[key.slice('filter_'.length)] = value;
    }
  }
  return filters;
}

function sameFilters(a: TableFilterState, b: TableFilterState): boolean {
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length && keys.every((key) => a[key] === b[key]);
}

/**
 * Schema-driven list of generic inventory objects of one registered object type.
 * Columns come from the object-type manifest's UI hints (no per-type code),
 * plus a Provider column: one type page lists every provider's rows together,
 * and the same prefix from two NetBox instances is two rows that would
 * otherwise be told apart only by opening them.
 */
export default function InventoryObjectList() {
  const { objectType } = useParams<{ objectType: string }>();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const [page, setPage] = useState(1);
  const [perPage, setPerPage] = useState(DEFAULT_PER_PAGE);
  const [sortState, setSortState] = useState<SortState>({
    columnId: 'name',
    direction: 'asc',
  });
  // Text filters live here; the provider selection lives in the URL so a
  // provider page can link straight to its own rows.
  const [textFilterState, setTextFilterState] = useState<TableFilterState>(() =>
    filtersFromSearch(searchParams),
  );
  const selectedProviders = useMemo(() => providersFromSearch(searchParams), [searchParams]);
  const filterState = useMemo<TableFilterState>(
    () =>
      selectedProviders.length > 0
        ? { ...textFilterState, provider_id: selectedProviders }
        : textFilterState,
    [selectedProviders, textFilterState],
  );
  const providerName = useProviderNames();
  const { data: types, isError: typesFailed } = useInventoryObjectTypes();
  const {
    data: typeCounts,
    isSuccess: countsKnown,
    isFetched: countsSettled,
  } = useInventoryObjectTypeCounts(true);

  // One Objects page serves every type, and the picker offers the ones that actually
  // have rows -- a plugin registers every type it *can* serve (the NetBox one declares
  // every family NetBox models), which would otherwise make this a list of mostly empty
  // pages. Until the counts are known, or if that request failed, every registered type
  // is offered: a picker briefly too long beats one that hides a type someone synced.
  //
  // The counts include stale rows because the table does: untick a type and its rows
  // go stale rather than disappear, so counting only active ones would drop the type
  // out of the picker while its page still lists everything it holds.
  const syncedTypes = useMemo(
    () => (types ?? []).filter((type) => !countsKnown || (typeCounts?.[type.id] ?? 0) > 0),
    [countsKnown, typeCounts, types],
  );
  const typeOptions = useMemo(() => {
    const offered = [...syncedTypes];
    // Whatever the URL names is always offered, even with no rows, so that a bookmark
    // to an emptied type opens on itself rather than on the placeholder.
    if (objectType && !offered.some((type) => type.id === objectType)) {
      const current = types?.find((type) => type.id === objectType);
      if (current) {
        offered.push(current);
      }
    }
    return offered.map((type) => ({
      value: type.id,
      label: type.plural ?? type.display_name,
      description: type.description ?? undefined,
    }));
  }, [objectType, syncedTypes, types]);

  // Counts name a type that nothing registers when a plugin synced it and was then
  // removed or downgraded. Those rows are real but have no page: the list route answers
  // 404 without a spec to build columns from. They are deliberately NOT offered by the
  // picker -- every such option would lead straight to a failed load -- but they are the
  // difference between "nothing has ever synced" and "what synced has no plugin left".
  const orphanedTypes = useMemo(() => {
    if (!countsKnown || !typeCounts) {
      return [] as string[];
    }
    const registered = new Set((types ?? []).map((type) => type.id));
    return Object.entries(typeCounts)
      .filter(([id, count]) => count > 0 && !registered.has(id))
      .map(([id]) => id);
  }, [countsKnown, typeCounts, types]);

  // /inventory with no type picks the first synced one, so the menu entry always lands
  // on a table rather than on a chooser.
  //
  // It waits for the counts to settle first. While they are pending every registered
  // type still looks synced, and redirecting on that guess would strand the reader on an
  // empty type while another holds every row. The picker can afford that optimism -- you
  // just pick again -- but this redirect happens once and then sticks, because the effect
  // never re-runs after `objectType` is set. If the counts request fails, settled is
  // still true and the registered-type fallback stands: a guess beats going nowhere.
  const firstSyncedType = countsSettled ? syncedTypes[0]?.id : undefined;
  useEffect(() => {
    if (objectType || !firstSyncedType) {
      return;
    }
    const query = searchParams.toString();
    navigate(`/inventory/${firstSyncedType}${query ? `?${query}` : ''}`, { replace: true });
  }, [firstSyncedType, navigate, objectType, searchParams]);

  const handleTypeChange = (next: string | undefined) => {
    if (!next || next === objectType) {
      return;
    }
    // A provider scopes every type the same way, so that filter survives the switch.
    // Per-type text filters do not mean anything against another type's columns and
    // are dropped with the rest of the query string.
    const providers = searchParams.getAll(PROVIDER_PARAM);
    const query = new URLSearchParams();
    for (const provider of providers) {
      query.append(PROVIDER_PARAM, provider);
    }
    const suffix = query.toString();
    navigate(`/inventory/${next}${suffix ? `?${suffix}` : ''}`);
  };

  const manifest: InventoryObjectTypeManifest | undefined = useMemo(
    () => types?.find((t) => t.id === objectType),
    [types, objectType],
  );

  const queryParams: InventoryObjectListParams = useMemo(
    () => ({
      page,
      per_page: perPage,
      // Objects the provider stopped reporting stay in the store marked stale;
      // a list that hid them could only ever show "active" in its Status column.
      include_stale: true,
      sort_by: sortState.columnId || 'name',
      sort_dir: sortState.direction,
      provider_id: selectFilterValues(filterState, 'provider_id'),
      filters: textFilters(filterState),
    }),
    [filterState, page, perPage, sortState],
  );
  const { data: objects, isLoading, isError } = useInventoryObjects(objectType, queryParams);
  const items = useMemo(() => objects?.items ?? [], [objects?.items]);
  const [seenProviderIds, setSeenProviderIds] = useState<string[]>([]);

  // The sort belongs to the type: a new type has its own default order. A filter
  // keystroke is not a reason to lose the order the reader chose, so the URL is
  // deliberately not a dependency here.
  useEffect(() => {
    const configuredSort = manifest?.ui?.default_sort || 'name';
    setSortState({
      columnId: configuredSort.startsWith('-') ? configuredSort.slice(1) : configuredSort,
      direction: configuredSort.startsWith('-') ? 'desc' : 'asc',
    });
    setPage(1);
  }, [manifest?.ui?.default_sort, objectType]);

  // Text filters follow the URL, so back and forward bring back what was typed.
  // Typing writes the URL too (handleFilterStateChange), so this also runs after
  // every keystroke; it only swaps the state when the URL says something different,
  // which keeps the query key -- and the request -- the same.
  useEffect(() => {
    const next = filtersFromSearch(searchParams);
    setTextFilterState((previous) => (sameFilters(previous, next) ? previous : next));
    setPage(1);
  }, [searchParams]);

  useEffect(() => {
    setSeenProviderIds([]);
  }, [objectType]);

  const handleFilterStateChange = (next: TableFilterState) => {
    const { provider_id: providers, ...rest } = next;
    // The schema-driven select filters take one value each. The API ANDs repeated
    // filter_* params, so two ticked values would match rows that are both at once
    // -- nothing -- rather than either; the newest tick replaces the previous one.
    // Only the provider filter is a true multi-select (provider_id may repeat).
    const filters: TableFilterState = {};
    for (const [field, value] of Object.entries(rest)) {
      const chosen = Array.isArray(value) ? value[value.length - 1] : value;
      if (chosen) filters[field] = chosen;
    }
    setTextFilterState(filters);
    const ids = Array.isArray(providers) ? providers : providers ? [providers] : [];
    setSearchParams(
      (params) => {
        params.delete(PROVIDER_PARAM);
        for (const id of ids) params.append(PROVIDER_PARAM, id);
        for (const key of Array.from(params.keys())) {
          if (key.startsWith('filter_')) params.delete(key);
        }
        for (const [field, value] of Object.entries(filters)) {
          params.set(`filter_${field}`, String(value));
        }

        return params;
      },
      { replace: true },
    );
    setPage(1);
  };

  // Every provider id seen since the type last changed, not only the ones on screen.
  // A reader who cannot list providers gets their filter options from the rows, and a
  // provider filter narrows those rows: recomputed each time, the list would narrow with
  // them, so filtering to one provider would remove the others from the very control
  // that brings them back. The current selection is remembered too, so a link to a
  // provider with no rows of this type can still be cleared.
  useEffect(() => {
    setSeenProviderIds((previous) => {
      const ids = new Set(previous);
      for (const row of items) {
        ids.add(row.provider_id);
      }
      for (const id of selectedProviders) {
        ids.add(id);
      }
      return ids.size === previous.length ? previous : Array.from(ids).sort();
    });
  }, [items, selectedProviders]);
  const providerOptions = useProviderFilterOptions(seenProviderIds);

  const columnFields = manifest?.ui?.columns?.length
    ? manifest.ui.columns
    : ['name', 'external_id'];
  const hasStatusColumn = columnFields.includes('sync_status');
  const hasProviderColumn = columnFields.includes('provider_id');

  const columns: Column<InventoryObjectRead>[] = useMemo(() => {
    const providerColumn: Column<InventoryObjectRead> = {
      id: 'provider_id',
      header: 'Provider',
      accessor: (row) => (
        <span title={row.provider_id}>
          <BadgeCell uppercase={false}>{providerName(row.provider_id)}</BadgeCell>
        </span>
      ),
      sortable: true,
      filterable: true,
      filterType: 'select',
      filterOptions: providerOptions,
    };
    return [
      ...columnFields.map(
        (field): Column<InventoryObjectRead> =>
          field === 'provider_id'
            ? providerColumn
            : {
                id: field,
                header: field === 'sync_status' ? 'Status' : humanize(field),
                accessor: (row) =>
                  field === 'sync_status' ? statusBadge(row) : fieldValue(row, field),
                sortable: scalarField(manifest, field),
                filterable: scalarField(manifest, field),
                filterType: schemaFilterOptions(manifest, field).length > 0 ? 'select' : undefined,
                filterOptions: schemaFilterOptions(manifest, field),
              },
      ),
      ...(!hasProviderColumn ? [providerColumn] : []),
      ...(!hasStatusColumn
        ? [
            {
              id: 'sync_status',
              header: 'Status',
              accessor: (row: InventoryObjectRead) => statusBadge(row),
              sortable: true,
              filterable: true,
            } as Column<InventoryObjectRead>,
          ]
        : []),
      {
        id: 'open',
        header: 'Details',
        accessor: (row) => (
          <Link
            to={`/inventory/${objectType}/${row.id}`}
            className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-border text-muted-foreground transition-colors hover:border-primary/50 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            onClick={(event) => event.stopPropagation()}
            aria-label={`Open ${row.display_name ?? row.name}`}
          >
            <ArrowRight className="h-4 w-4" />
          </Link>
        ),
        sortable: false,
        filterable: false,
      },
    ];
  }, [
    columnFields,
    hasProviderColumn,
    hasStatusColumn,
    manifest,
    objectType,
    providerName,
    providerOptions,
  ]);

  const title = manifest ? (manifest.plural ?? manifest.display_name) : (objectType ?? 'Objects');
  const total = objects?.total ?? 0;
  const hasFilters = hasActiveTableFilters(filterState);
  // Counts have come back and named nothing, and the URL names no type either: no
  // provider has synced an object of any type, so there is nothing to pick or draw. A
  // URL that does name a type always renders that type, however empty.
  // A failed types load leaves no types to match the counts against, which is not the
  // same as nothing having synced: that case gets its own error below.
  const nothingSynced = !objectType && countsKnown && !typesFailed && syncedTypes.length === 0;

  return (
    <div className="space-y-4">
      <PageHeader
        title={
          <span className="flex flex-wrap items-center gap-2">
            <span>Objects</span>
            <span className="font-normal text-muted-foreground">—</span>
            <SearchableSelect
              options={typeOptions}
              value={objectType}
              onChange={handleTypeChange}
              placeholder="Select object type…"
              searchPlaceholder="Search object types…"
              emptyMessage="No synced object types"
              ariaLabel="Object type"
              // There is no "no type" state to clear back to: the page always shows one.
              allowClear={false}
              disabled={typeOptions.length === 0}
              className="w-[260px] text-base font-normal"
            />
          </span>
        }
      />
      <Card>
        <CardContent className="pt-6">
          {nothingSynced ? (
            <EmptyState
              icon={<Boxes className="h-12 w-12" />}
              title={orphanedTypes.length > 0 ? 'No object type to show' : 'No objects synced yet'}
              description={
                orphanedTypes.length > 0
                  ? `Objects are stored under ${orphanedTypes.join(', ')}, which no installed plugin describes — reinstall the plugin that synced them to browse them again.`
                  : 'Objects appear here once an inventory provider syncs something other than devices and sites.'
              }
            />
          ) : isError ? (
            <EmptyState
              icon={<Boxes className="h-12 w-12" />}
              title={manifest ? 'Failed to load objects' : 'No plugin describes this object type'}
              description={
                manifest
                  ? undefined
                  : `Rows synced as ${objectType} are still stored, but nothing installed declares how to list them.`
              }
            />
          ) : !objectType && typesFailed ? (
            // Without the types there is no page to redirect to, so say the load
            // failed rather than wait for a redirect that never comes.
            <EmptyState
              icon={<Boxes className="h-12 w-12" />}
              title="Failed to load object types"
            />
          ) : !objectType ? (
            <EmptyState icon={<Boxes className="h-12 w-12" />} title="Loading…" />
          ) : !objects || (total === 0 && !hasFilters) ? (
            <EmptyState
              icon={<Boxes className="h-12 w-12" />}
              title={isLoading ? 'Loading…' : `No ${title.toLowerCase()} found`}
              description={
                manifest
                  ? 'Objects appear here after a provider that serves this type syncs.'
                  : 'This object type is not registered.'
              }
            />
          ) : (
            <DataTable
              columns={columns}
              data={items}
              keyAccessor="id"
              onRowClick={(row) => navigate(`/inventory/${objectType}/${row.id}`)}
              emptyMessage={`No matching ${title.toLowerCase()} found.`}
              remoteOperations
              sortState={sortState}
              onSortStateChange={(next) => {
                setSortState({ columnId: next.columnId || 'name', direction: next.direction });
                setPage(1);
              }}
              filterState={filterState}
              onFilterStateChange={handleFilterStateChange}
              pagination={{
                currentPage: objects.page,
                pageSize: objects.per_page,
                total,
                onPageChange: setPage,
                onPageSizeChange: (size) => {
                  setPerPage(size);
                  setPage(1);
                },
              }}
            />
          )}
        </CardContent>
      </Card>
    </div>
  );
}
