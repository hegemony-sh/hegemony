// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as React from 'react';

import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ArrowUpDown,
  ArrowUp,
  ArrowDown,
  Check,
  ChevronsUpDown,
  X,
} from 'lucide-react';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
} from '@/components/ui/command';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { Checkbox } from '@/components/ui/checkbox';
import { cn } from '@/lib/utils';

export interface ColumnFilterOption {
  value: string;
  /** Display label; defaults to the raw value. */
  label?: string;
}

export interface Column<T> {
  id?: string;
  header: string;
  accessor: keyof T | ((row: T) => React.ReactNode);
  className?: string;
  sortable?: boolean;
  filterable?: boolean;
  sortValue?: (row: T) => string | number;
  filterValue?: (row: T) => string;
  /**
   * 'text' (default) renders a substring-match input; 'select' renders a
   * multi-select dropdown of existing values (rows match when their filter
   * value equals any checked value). Use 'select' for columns with a small
   * set of distinct values (status, type, ...).
   */
  filterType?: 'text' | 'select';
  /**
   * Options for 'select' filters. When omitted, distinct values are derived
   * from the table data — only valid with client-side filtering; tables with
   * remoteOperations must provide options (data holds just the current page).
   */
  filterOptions?: ColumnFilterOption[];
}

export interface PaginationInfo {
  currentPage: number;
  pageSize: number;
  total: number;
  onPageChange?: (page: number) => void;
  /**
   * Called when the page size changes. The handler owns resetting the page to
   * 1: the table does not also call onPageChange, since a URL-backed handler
   * would compute both updates from the same stale query string and the
   * second navigation would undo the first.
   */
  onPageSizeChange?: (size: number) => void;
}

export interface SortState {
  columnId: string | null;
  direction: 'asc' | 'desc';
}

/** One heading in a grouped table, as returned for each row by `groupOf`. */
export interface TableRowGroup {
  /** Identity of the group: rows sharing it sit together under one heading. */
  key: string;
  /** Heading text; defaults to the key. */
  label?: string;
  /** Muted text after the heading — a path, a qualifier, a source. */
  hint?: string;
  /** Groups sort by rank first, then label. Use it to park catch-all
      groups ("Local", "No prefix") after the meaningful ones. */
  rank?: number;
}

export interface TableGrouping<T> {
  /** The group a row belongs to. Called once per row, after sorting. */
  groupOf: (row: T) => TableRowGroup;
}

/** Where a row's expanded content sits, so its own rows can line up with the table. */
export interface TableExpandedLayout {
  /** Cells the table puts before the first column (selection, the toggle). */
  leadingCells: number;
  /** Cells a row must span to cover the whole table. */
  colSpan: number;
}

/**
 * Rows that open in place to show what belongs to them (a run's child runs).
 *
 * The table adds a leading column holding each expandable row's toggle. An
 * open row and what it shows are framed together, so they read as one group.
 * Works with `remoteOperations`: the content belongs to one row, not to the
 * page, so paging and sorting are unaffected.
 */
export interface TableRowExpansion<T> {
  /** Whether the row has anything to show; a row that has not gets no toggle. */
  canExpand: (row: T) => boolean;
  /** Keys (as `keyAccessor` gives them) of the rows that are open. */
  expandedKeys: ReadonlySet<string>;
  /** Open or close one row. */
  onExpandedChange: (key: string, expanded: boolean) => void;
  /** The toggle's accessible name, e.g. "Expand the runs inside renew-01". */
  toggleLabel: (row: T, expanded: boolean) => string;
  /**
   * What an open row shows beneath it: table rows (`TableRow`) of the
   * caller's own. To line up with the columns they start with
   * `layout.leadingCells` cells, then one cell per column; a message row
   * spans `layout.colSpan`.
   */
  renderExpanded: (row: T, layout: TableExpandedLayout) => React.ReactNode;
}

/** Per-column filter value: substring for text filters, checked values for select filters. */
export type TableFilterValue = string | string[];
export type TableFilterState = Record<string, TableFilterValue>;

/** Read a text filter's value from filter state (undefined when unset/empty). */
export function textFilterValue(state: TableFilterState, key: string): string | undefined {
  const value = state[key];
  return typeof value === 'string' && value.trim() !== '' ? value : undefined;
}

/** Read a select filter's checked values from filter state (undefined when none checked). */
export function selectFilterValues(state: TableFilterState, key: string): string[] | undefined {
  const value = state[key];
  if (Array.isArray(value)) {
    // Sorted copy so the same selection produces identical request params and
    // query-cache keys regardless of the order values were checked in.
    return value.length > 0 ? [...value].sort() : undefined;
  }
  // Tolerate a plain string (e.g. state persisted before a column became a select filter).
  return typeof value === 'string' && value.trim() !== '' ? [value] : undefined;
}

/** Narrow filter state to its text filters (for APIs that accept only substring filters). */
export function textFilters(state: TableFilterState): Record<string, string> {
  const result: Record<string, string> = {};
  for (const [key, value] of Object.entries(state)) {
    if (typeof value === 'string') result[key] = value;
  }
  return result;
}

/** True when any filter in the state is active (non-empty text or checked values). */
export function hasActiveTableFilters(state: TableFilterState): boolean {
  return Object.values(state).some((value) => isFilterValueActive(value));
}

function isFilterValueActive(value: TableFilterValue | undefined): boolean {
  if (value === undefined) return false;
  return Array.isArray(value) ? value.length > 0 : value.trim() !== '';
}

/** Compact multi-select dropdown used in the table filter row. */
function TableSelectFilter({
  columnLabel,
  options,
  selected,
  onChange,
}: {
  columnLabel: string;
  options: ColumnFilterOption[];
  selected: string[];
  onChange: (next: string[]) => void;
}) {
  const [open, setOpen] = React.useState(false);

  const toggle = (value: string) => {
    onChange(selected.includes(value) ? selected.filter((v) => v !== value) : [...selected, value]);
  };

  const triggerLabel =
    selected.length === 0
      ? 'All'
      : selected.length === 1
        ? (options.find((o) => o.value === selected[0])?.label ?? selected[0])
        : `${selected.length} selected`;

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <div className="relative">
        <PopoverTrigger asChild>
          <Button
            variant="outline"
            size="sm"
            role="combobox"
            aria-expanded={open}
            aria-label={`Filter ${columnLabel}`}
            className={cn(
              'h-8 w-full justify-between px-2 text-xs font-normal',
              selected.length === 0 && 'text-muted-foreground',
            )}
          >
            <span className="truncate">{triggerLabel}</span>
            {/* Widened while the clear control is shown so the label never
                runs under it (the control overlays the trigger). */}
            <span
              className={cn('flex shrink-0 items-center justify-end', selected.length > 0 && 'w-9')}
            >
              <ChevronsUpDown className="h-3.5 w-3.5 opacity-50" />
            </span>
          </Button>
        </PopoverTrigger>
        {/* Clearing is a separate focusable control — never nested inside the
            trigger button, where `[&_svg]:pointer-events-none` would swallow
            the click and the markup would be invalid. */}
        {selected.length > 0 && (
          <button
            type="button"
            aria-label={`Clear ${columnLabel} filter`}
            onClick={() => onChange([])}
            className="absolute right-6 top-1/2 -translate-y-1/2 rounded p-0.5 opacity-60 hover:opacity-100 focus:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        )}
      </div>
      <PopoverContent className="w-(--radix-popover-trigger-width) min-w-48 p-0" align="start">
        <Command>
          {options.length > 8 && <CommandInput placeholder="Search..." />}
          <CommandList>
            <CommandEmpty>No values found.</CommandEmpty>
            <CommandGroup>
              {options.map((option) => (
                <CommandItem
                  key={option.value}
                  value={option.label ?? option.value}
                  onSelect={() => toggle(option.value)}
                  className="text-xs"
                >
                  {/* Decorative indicator (matches MultiSelect); CommandItem
                      itself carries the selection state for assistive tech. */}
                  <div
                    aria-hidden="true"
                    className={cn(
                      'mr-2 flex h-4 w-4 items-center justify-center rounded-sm border border-primary',
                      selected.includes(option.value)
                        ? 'bg-primary text-primary-foreground'
                        : 'opacity-50 [&_svg]:invisible',
                    )}
                  >
                    <Check className="h-3 w-3" />
                  </div>
                  <span className="truncate">{option.label ?? option.value}</span>
                </CommandItem>
              ))}
            </CommandGroup>
            {selected.length > 0 && (
              <>
                <CommandSeparator />
                <CommandGroup>
                  {/* forceMount keeps the clear action available while a
                      search query matches no options. */}
                  <CommandItem
                    forceMount
                    onSelect={() => onChange([])}
                    className="justify-center text-xs text-muted-foreground"
                  >
                    Clear filter
                  </CommandItem>
                </CommandGroup>
              </>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

interface DataTableProps<T> {
  columns: Column<T>[];
  data: T[];
  keyAccessor: keyof T | ((row: T) => string);
  onRowClick?: (row: T) => void;
  className?: string;
  emptyMessage?: string;
  pagination?: PaginationInfo;
  getRowClassName?: (row: T) => string;
  remoteOperations?: boolean;
  /**
   * Group rows under collapsible headings. Grouping replaces paging: the
   * whole (filtered, sorted) list renders in one pass, because a page break
   * inside a collapsed group has no sensible meaning. Only for client-side
   * tables — with `remoteOperations` the data holds just the current page.
   */
  grouping?: TableGrouping<T>;
  /** Rows that open in place; see TableRowExpansion. Not combined with `grouping`. */
  expansion?: TableRowExpansion<T>;
  sortState?: SortState;
  onSortStateChange?: (next: SortState) => void;
  filterState?: TableFilterState;
  onFilterStateChange?: (next: TableFilterState) => void;
  selectedRowIds?: Set<string>;
  onSelectedRowIdsChange?: (next: Set<string>) => void;
  isRowSelectable?: (row: T) => boolean;
  getSelectionLabel?: (row: T) => string;
  /** How a row that cannot be selected shows: a disabled checkbox, or none. */
  unselectableRows?: 'disabled' | 'hidden';
  /**
   * False shows every row with no page controls, for a caller that loads
   * rows in batches and shows its own count (e.g. "Load more").
   */
  paged?: boolean;
  selectAllLabel?: string;
  /**
   * Wraps each body row, e.g. in a RowContextMenu for right-click actions.
   * The row element takes a ref, so a Radix `asChild` trigger can wrap it.
   */
  wrapRow?: (row: T, rowElement: React.ReactElement) => React.ReactNode;
}

/**
 * DataTable - Reusable table component for list views.
 *
 * Features:
 * - Flexible column definitions with custom accessors
 * - Optional pagination controls
 * - Optional row-level custom className support
 * - Click handling for row navigation
 * - Optional controlled checkbox selection for bulk actions
 *
 * Usage:
 * ```tsx
 * <DataTable
 *   columns={[
 *     { header: 'Name', accessor: 'name' },
 *     { header: 'Status', accessor: (row) => <StatusBadge status={row.status}>{row.status}</StatusBadge> },
 *   ]}
 *   data={devices}
 *   keyAccessor="id"
 *   onRowClick={(device) => navigate(`/devices/${device.id}`)}
 *   pagination={{
 *     currentPage: page,
 *     pageSize: 10,
 *     total: totalCount,
 *     onPageChange: setPage,
 *   }}
 * />
 * ```
 */
export function DataTable<T>({
  columns,
  data,
  keyAccessor,
  onRowClick,
  className,
  emptyMessage = 'No data available.',
  pagination,
  getRowClassName,
  remoteOperations = false,
  grouping,
  expansion,
  sortState,
  onSortStateChange,
  filterState,
  onFilterStateChange,
  selectedRowIds,
  onSelectedRowIdsChange,
  isRowSelectable,
  getSelectionLabel,
  unselectableRows = 'disabled',
  paged = true,
  selectAllLabel = 'Select all visible rows',
  wrapRow,
}: DataTableProps<T>) {
  const [localPage, setLocalPage] = React.useState(1);
  const [localPageSize, setLocalPageSize] = React.useState(10);
  const [sortBy, setSortBy] = React.useState<string | null>(null);
  const [sortDirection, setSortDirection] = React.useState<'asc' | 'desc'>('asc');
  const [filters, setFilters] = React.useState<TableFilterState>({});

  const useRemoteSort = remoteOperations && !!sortState && !!onSortStateChange;
  const useRemoteFilter = remoteOperations && !!filterState && !!onFilterStateChange;
  const activeSortBy = useRemoteSort ? sortState.columnId : sortBy;
  const activeSortDirection = useRemoteSort ? sortState.direction : sortDirection;
  const activeFilters = useRemoteFilter ? filterState : filters;

  // Get unique key for column - prefers explicit id, falls back to header
  // Note: If multiple columns have the same header without explicit id, React will warn about duplicate keys
  const getColumnKey = (column: Column<T>, index?: number): string =>
    column.id ?? (typeof column.header === 'string' ? column.header : `col-${index ?? 0}`);

  const getKey = (row: T): string => {
    if (typeof keyAccessor === 'function') {
      return keyAccessor(row);
    }
    return String(row[keyAccessor]);
  };

  const getCellValue = (row: T, column: Column<T>): React.ReactNode => {
    if (typeof column.accessor === 'function') {
      return column.accessor(row);
    }
    const value = row[column.accessor];
    return value == null ? '-' : String(value);
  };

  const getRawValue = (row: T, column: Column<T>): string | number | null => {
    if (column.sortValue) return column.sortValue(row);
    if (typeof column.accessor === 'function') {
      const rendered = column.accessor(row);
      if (typeof rendered === 'string' || typeof rendered === 'number') return rendered;
      return null;
    }
    const value = row[column.accessor];
    if (typeof value === 'string' || typeof value === 'number') return value;
    return value == null ? null : String(value);
  };

  const getFilterValue = (row: T, column: Column<T>): string => {
    if (column.filterValue) return column.filterValue(row);
    const raw = getRawValue(row, column);
    return raw == null ? '' : String(raw);
  };

  const isSortable = (column: Column<T>): boolean => {
    if (column.sortable === false) return false;
    if (column.sortable === true) return true;
    if (column.sortValue) return true;
    return typeof column.accessor !== 'function';
  };

  const isFilterable = (column: Column<T>): boolean => {
    if (column.filterable === false) return false;
    if (column.filterable === true) return true;
    if (column.filterType === 'select') return true;
    if (column.filterValue) return true;
    return typeof column.accessor !== 'function';
  };

  React.useEffect(() => {
    if (grouping && expansion) {
      throw new Error(
        'DataTable grouping and expansion do not combine: a group heading and an open row would both claim the rows beneath them.',
      );
    }
  }, [expansion, grouping]);

  React.useEffect(() => {
    if (!remoteOperations) return;

    if (grouping) {
      throw new Error(
        'DataTable grouping is client-side only: with remoteOperations the data holds one page, so its groups and counts would be wrong.',
      );
    }

    const invalidColumns = columns.filter((column) => {
      const sortable =
        column.sortable === true ||
        (column.sortable !== false &&
          (column.sortValue !== undefined || typeof column.accessor !== 'function'));
      const filterable =
        column.filterable === true ||
        (column.filterable !== false &&
          (column.filterType === 'select' ||
            column.filterValue !== undefined ||
            typeof column.accessor !== 'function'));
      return (sortable || filterable) && !column.id;
    });

    if (invalidColumns.length > 0) {
      const headers = invalidColumns.map((column) => column.header).join(', ');
      throw new Error(
        `DataTable remoteOperations requires explicit column.id for sortable/filterable columns. Missing id on: ${headers}`,
      );
    }

    const optionlessSelects = columns.filter(
      (column) =>
        column.filterable !== false &&
        column.filterType === 'select' &&
        column.filterOptions === undefined,
    );
    if (optionlessSelects.length > 0) {
      const headers = optionlessSelects.map((column) => column.header).join(', ');
      throw new Error(
        `DataTable remoteOperations requires filterOptions for select filters (data holds only the current page). Missing filterOptions on: ${headers}`,
      );
    }
  }, [columns, grouping, remoteOperations]);

  const handleSort = (column: Column<T>) => {
    if (!isSortable(column)) return;
    const key = getColumnKey(column);
    if (activeSortBy === key) {
      const nextDirection: 'asc' | 'desc' = activeSortDirection === 'asc' ? 'desc' : 'asc';
      if (useRemoteSort) {
        onSortStateChange({ columnId: key, direction: nextDirection });
      } else {
        setSortDirection(nextDirection);
      }
    } else {
      if (useRemoteSort) {
        onSortStateChange({ columnId: key, direction: 'asc' });
      } else {
        setSortBy(key);
        setSortDirection('asc');
      }
    }
  };

  const filteredData = React.useMemo(() => {
    if (useRemoteFilter) return data;

    const filtersToApply = Object.entries(activeFilters).filter(([, value]) =>
      isFilterValueActive(value),
    );
    if (filtersToApply.length === 0) return data;
    return data.filter((row) =>
      filtersToApply.every(([key, value]) => {
        const column = columns.find((col) => getColumnKey(col) === key);
        if (!column) return true;
        const cellValue = getFilterValue(row, column).toLowerCase();
        if (Array.isArray(value)) {
          return value.some((checked) => checked.toLowerCase() === cellValue);
        }
        return cellValue.includes(value.toLowerCase());
      }),
    );
  }, [activeFilters, columns, data, useRemoteFilter]);

  // Options per select-filter column: explicit filterOptions, or the distinct
  // values present in the data. Checked values missing from either are kept
  // visible so an active filter can always be seen and cleared.
  const selectFilterOptions = React.useMemo(() => {
    const optionsByColumn = new Map<string, ColumnFilterOption[]>();
    columns.forEach((column, colIdx) => {
      if (column.filterType !== 'select' || !isFilterable(column)) return;
      const key = getColumnKey(column, colIdx);
      const options: ColumnFilterOption[] = [];
      const seen = new Set<string>();
      const push = (option: ColumnFilterOption) => {
        if (seen.has(option.value)) return;
        seen.add(option.value);
        options.push(option);
      };
      if (column.filterOptions) {
        column.filterOptions.forEach(push);
      } else {
        const distinct = new Set<string>();
        for (const row of data) {
          const value = getFilterValue(row, column);
          if (value !== '') distinct.add(value);
        }
        [...distinct].sort((a, b) => a.localeCompare(b)).forEach((value) => push({ value }));
      }
      const checked = activeFilters[key];
      if (Array.isArray(checked)) checked.forEach((value) => push({ value }));
      optionsByColumn.set(key, options);
    });
    return optionsByColumn;
  }, [activeFilters, columns, data]);

  const sortedData = React.useMemo(() => {
    if (useRemoteSort) return filteredData;

    if (!activeSortBy) return filteredData;
    const column = columns.find((col) => getColumnKey(col) === activeSortBy);
    if (!column || !isSortable(column)) return filteredData;
    return [...filteredData].sort((a, b) => {
      const aKey = getKey(a);
      const bKey = getKey(b);
      if (aKey === '..') return -1;
      if (bKey === '..') return 1;

      const aValue = getRawValue(a, column);
      const bValue = getRawValue(b, column);
      if (aValue == null && bValue == null) return 0;
      if (aValue == null) return 1;
      if (bValue == null) return -1;
      if (typeof aValue === 'number' && typeof bValue === 'number') {
        return activeSortDirection === 'asc' ? aValue - bValue : bValue - aValue;
      }
      const aStr = String(aValue).toLowerCase();
      const bStr = String(bValue).toLowerCase();
      if (aStr === bStr) return 0;
      return activeSortDirection === 'asc' ? (aStr > bStr ? 1 : -1) : aStr > bStr ? -1 : 1;
    });
  }, [activeSortBy, activeSortDirection, columns, filteredData, keyAccessor, useRemoteSort]);

  const pageSize = pagination?.pageSize ?? localPageSize;
  const safePageSize = pageSize > 0 ? pageSize : 1;
  const totalItems = pagination?.total ?? sortedData.length;
  const currentPage = pagination?.currentPage ?? localPage;
  const onPageChange = pagination?.onPageChange ?? setLocalPage;
  const onPageSizeChange = pagination?.onPageSizeChange ?? setLocalPageSize;
  const totalPages = Math.max(1, Math.ceil(totalItems / safePageSize));
  const clampedPage = Math.max(1, Math.min(currentPage, totalPages));
  const startItem = totalItems === 0 ? 0 : (clampedPage - 1) * safePageSize + 1;
  const endItem = totalItems === 0 ? 0 : Math.min(clampedPage * safePageSize, totalItems);

  React.useEffect(() => {
    if (!pagination) {
      setLocalPage(1);
    }
  }, [activeFilters, activeSortBy, activeSortDirection, sortedData.length, pagination]);

  const pagedData = React.useMemo(() => {
    if (pagination || !paged) return sortedData;
    const startIndex = (clampedPage - 1) * safePageSize;
    return sortedData.slice(startIndex, startIndex + safePageSize);
  }, [clampedPage, safePageSize, pagination, paged, sortedData]);

  // Groups are built from the sorted rows, so the column sort still decides
  // the order inside every group. Null when the table is not grouped.
  const groups = React.useMemo(() => {
    if (!grouping) return null;
    const byKey = new Map<string, { group: TableRowGroup; rows: T[] }>();
    for (const row of sortedData) {
      const group = grouping.groupOf(row);
      const existing = byKey.get(group.key);
      if (existing) {
        existing.rows.push(row);
      } else {
        byKey.set(group.key, { group, rows: [row] });
      }
    }
    return [...byKey.values()].sort((a, b) => {
      const byRank = (a.group.rank ?? 0) - (b.group.rank ?? 0);
      if (byRank !== 0) return byRank;
      return (a.group.label ?? a.group.key).localeCompare(b.group.label ?? b.group.key);
    });
  }, [grouping, sortedData]);

  const [collapsedGroups, setCollapsedGroups] = React.useState<ReadonlySet<string>>(new Set());

  const toggleGroup = (key: string) => {
    setCollapsedGroups((previous) => {
      const next = new Set(previous);
      if (!next.delete(key)) next.add(key);
      return next;
    });
  };

  // Only the groups on screen count: collapsed keys left behind by a previous
  // grouping mode must not make "Expand all" the label of an expanded table.
  const allGroupsCollapsed =
    groups !== null &&
    groups.length > 0 &&
    groups.every(({ group }) => collapsedGroups.has(group.key));

  // The rows actually on screen: the current page when ungrouped (the same
  // array, so nothing downstream re-runs), or every expanded group's rows.
  const visibleRows = React.useMemo(
    () =>
      groups
        ? groups.flatMap(({ group, rows }) => (collapsedGroups.has(group.key) ? [] : rows))
        : pagedData,
    [collapsedGroups, groups, pagedData],
  );

  const selectionEnabled = selectedRowIds !== undefined && onSelectedRowIdsChange !== undefined;
  const isSelectable = React.useCallback(
    (row: T): boolean => !isRowSelectable || isRowSelectable(row),
    [isRowSelectable],
  );
  const selectablePageIds = React.useMemo(
    () => (selectionEnabled ? visibleRows.filter(isSelectable).map(getKey) : []),
    [isSelectable, keyAccessor, visibleRows, selectionEnabled],
  );
  const selectedOnPage = React.useMemo(
    () => selectablePageIds.filter((id) => selectedRowIds?.has(id) ?? false),
    [selectablePageIds, selectedRowIds],
  );
  const allVisibleSelected =
    selectablePageIds.length > 0 && selectedOnPage.length === selectablePageIds.length;
  const someVisibleSelected = selectedOnPage.length > 0 && !allVisibleSelected;

  const setRowSelected = React.useCallback(
    (row: T, selected: boolean) => {
      if (!selectionEnabled || !selectedRowIds || !onSelectedRowIdsChange || !isSelectable(row)) {
        return;
      }
      const next = new Set(selectedRowIds);
      const rowId = getKey(row);
      if (selected) {
        next.add(rowId);
      } else {
        next.delete(rowId);
      }
      onSelectedRowIdsChange(next);
    },
    [isSelectable, keyAccessor, onSelectedRowIdsChange, selectedRowIds, selectionEnabled],
  );

  const setAllVisibleSelected = React.useCallback(
    (selected: boolean) => {
      if (!selectionEnabled || !selectedRowIds || !onSelectedRowIdsChange) return;
      const next = new Set(selectedRowIds);
      for (const rowId of selectablePageIds) {
        if (selected) {
          next.add(rowId);
        } else {
          next.delete(rowId);
        }
      }
      onSelectedRowIdsChange(next);
    },
    [onSelectedRowIdsChange, selectablePageIds, selectedRowIds, selectionEnabled],
  );

  const leadingCells = (selectionEnabled ? 1 : 0) + (expansion ? 1 : 0);
  const fullRowColSpan = columns.length + leadingCells;

  const renderRow = (row: T, expanded = false) => {
    const rowElement = renderRowElement(row, expanded);
    if (!wrapRow) return rowElement;
    return <React.Fragment key={getKey(row)}>{wrapRow(row, rowElement)}</React.Fragment>;
  };

  const renderRowElement = (row: T, expanded: boolean) => (
    <TableRow
      key={getKey(row)}
      onClick={onRowClick ? () => onRowClick(row) : undefined}
      className={cn(
        onRowClick && 'cursor-pointer',
        expanded && 'bg-muted/40',
        getRowClassName && getRowClassName(row),
      )}
    >
      {expansion && (
        <TableCell className="w-8 pr-0" onClick={(event) => event.stopPropagation()}>
          {expansion.canExpand(row) && (
            <button
              type="button"
              aria-expanded={expanded}
              aria-label={expansion.toggleLabel(row, expanded)}
              onClick={() => expansion.onExpandedChange(getKey(row), !expanded)}
              className="flex h-6 w-6 items-center justify-center rounded-sm text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <ChevronRight
                aria-hidden="true"
                className={cn('h-4 w-4 transition-transform', expanded && 'rotate-90')}
              />
            </button>
          )}
        </TableCell>
      )}
      {selectionEnabled && (
        <TableCell className="w-10" onClick={(event) => event.stopPropagation()}>
          {(unselectableRows === 'disabled' || isSelectable(row)) && (
            <Checkbox
              aria-label={`Select ${getSelectionLabel?.(row) ?? getKey(row)}`}
              checked={selectedRowIds?.has(getKey(row)) ?? false}
              disabled={!isSelectable(row)}
              onCheckedChange={(checked) => setRowSelected(row, checked === true)}
            />
          )}
        </TableCell>
      )}
      {columns.map((column, colIdx) => (
        <TableCell key={getColumnKey(column, colIdx)} className={column.className}>
          {getCellValue(row, column)}
        </TableCell>
      ))}
    </TableRow>
  );

  // With expansion the rows sit in several bodies: each open row shares one
  // with what it shows, so the pair can be framed as a single group, and the
  // closed rows between open ones share one each.
  const renderExpandableBodies = (rowExpansion: TableRowExpansion<T>): React.ReactNode[] => {
    const bodies: React.ReactNode[] = [];
    let closed: T[] = [];
    const flushClosed = () => {
      if (closed.length === 0) return;
      bodies.push(
        <TableBody key={`rows-${getKey(closed[0])}`}>
          {closed.map((row) => renderRow(row))}
        </TableBody>,
      );
      closed = [];
    };
    for (const row of pagedData) {
      const key = getKey(row);
      if (!rowExpansion.canExpand(row) || !rowExpansion.expandedKeys.has(key)) {
        closed.push(row);
        continue;
      }
      flushClosed();
      bodies.push(
        <TableBody key={`open-${key}`} className="border border-foreground/25">
          {renderRow(row, true)}
          {rowExpansion.renderExpanded(row, { leadingCells, colSpan: fullRowColSpan })}
        </TableBody>,
      );
    }
    flushClosed();
    return bodies;
  };

  return (
    <div className="space-y-4">
      <Table className={className}>
        <TableHeader>
          <TableRow>
            {expansion && (
              <TableHead className="w-8 pr-0">
                <span className="sr-only">Expand</span>
              </TableHead>
            )}
            {selectionEnabled && (
              <TableHead className="w-10">
                <Checkbox
                  aria-label={selectAllLabel}
                  checked={someVisibleSelected ? 'indeterminate' : allVisibleSelected}
                  disabled={selectablePageIds.length === 0}
                  onCheckedChange={(checked) => setAllVisibleSelected(checked === true)}
                  onClick={(event) => event.stopPropagation()}
                />
              </TableHead>
            )}
            {columns.map((column, colIdx) => (
              <TableHead key={getColumnKey(column, colIdx)} className={column.className}>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => handleSort(column)}
                    className={cn(
                      'inline-flex items-center gap-1 text-sm font-medium',
                      isSortable(column) && 'hover:text-foreground',
                    )}
                  >
                    {column.header}
                    {isSortable(column) && (
                      <span className="text-muted-foreground">
                        {activeSortBy === getColumnKey(column) ? (
                          activeSortDirection === 'asc' ? (
                            <ArrowUp className="h-3 w-3" />
                          ) : (
                            <ArrowDown className="h-3 w-3" />
                          )
                        ) : (
                          <ArrowUpDown className="h-3 w-3" />
                        )}
                      </span>
                    )}
                  </button>
                </div>
              </TableHead>
            ))}
          </TableRow>
          {/* No filter row when no column can be filtered. */}
          {columns.some(isFilterable) && (
            <TableRow>
              {expansion && <TableHead className="w-8 pr-0" />}
              {selectionEnabled && (
                <TableHead className="w-10">
                  <div className="h-8" />
                </TableHead>
              )}
              {columns.map((column, colIdx) => {
                const columnKey = getColumnKey(column, colIdx);
                const applyFilters = (next: TableFilterState) => {
                  if (useRemoteFilter) {
                    onFilterStateChange(next);
                  } else {
                    setFilters(next);
                  }
                };
                const filterValue = activeFilters[columnKey];
                return (
                  <TableHead key={`${columnKey}-filter`} className={column.className}>
                    {!isFilterable(column) ? (
                      <div className="h-8" />
                    ) : column.filterType === 'select' ? (
                      <TableSelectFilter
                        columnLabel={column.header}
                        options={selectFilterOptions.get(columnKey) ?? []}
                        selected={
                          Array.isArray(filterValue)
                            ? filterValue
                            : filterValue
                              ? [filterValue]
                              : []
                        }
                        onChange={(nextChecked) => {
                          const next = { ...activeFilters };
                          if (nextChecked.length === 0) {
                            delete next[columnKey];
                          } else {
                            next[columnKey] = nextChecked;
                          }
                          applyFilters(next);
                        }}
                      />
                    ) : (
                      <Input
                        value={typeof filterValue === 'string' ? filterValue : ''}
                        onChange={(e) => {
                          applyFilters({
                            ...activeFilters,
                            [columnKey]: e.target.value,
                          });
                        }}
                        placeholder="Filter"
                        className="h-8 text-xs"
                      />
                    )}
                  </TableHead>
                );
              })}
            </TableRow>
          )}
        </TableHeader>
        {expansion && !groups && pagedData.length > 0 ? (
          renderExpandableBodies(expansion)
        ) : (
          <TableBody>
            {(groups ? groups.length === 0 : pagedData.length === 0) ? (
              <TableRow>
                <TableCell
                  colSpan={fullRowColSpan}
                  className="py-8 text-center text-muted-foreground"
                >
                  {emptyMessage}
                </TableCell>
              </TableRow>
            ) : groups ? (
              groups.map(({ group, rows }) => {
                const collapsed = collapsedGroups.has(group.key);
                return (
                  <React.Fragment key={group.key}>
                    <TableRow className="bg-muted/50 hover:bg-muted/50">
                      <TableCell colSpan={fullRowColSpan} className="py-2">
                        <button
                          type="button"
                          onClick={() => toggleGroup(group.key)}
                          aria-expanded={!collapsed}
                          className="flex items-center gap-2 rounded-sm text-sm font-medium text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          {collapsed ? (
                            <ChevronRight className="h-4 w-4 text-muted-foreground" />
                          ) : (
                            <ChevronDown className="h-4 w-4 text-muted-foreground" />
                          )}
                          <span>{group.label ?? group.key}</span>
                          {group.hint && (
                            <span className="text-xs font-normal text-muted-foreground">
                              {group.hint}
                            </span>
                          )}
                          <span className="text-xs font-normal text-muted-foreground">
                            ({rows.length})
                          </span>
                        </button>
                      </TableCell>
                    </TableRow>
                    {!collapsed && rows.map((row) => renderRow(row))}
                  </React.Fragment>
                );
              })
            ) : (
              pagedData.map((row) => renderRow(row))
            )}
          </TableBody>
        )}
      </Table>

      {/* Grouped tables render every row at once, so they summarise instead
          of paging. */}
      {groups ? (
        <div className="flex items-center justify-between px-2 py-4 text-sm text-muted-foreground">
          <span>
            Showing all {sortedData.length} results in {groups.length}{' '}
            {groups.length === 1 ? 'group' : 'groups'}
          </span>
          {groups.length > 0 && (
            <Button
              size="sm"
              variant="outline"
              className="h-8"
              onClick={() =>
                setCollapsedGroups(
                  allGroupsCollapsed ? new Set() : new Set(groups.map(({ group }) => group.key)),
                )
              }
            >
              {allGroupsCollapsed ? 'Expand all' : 'Collapse all'}
            </Button>
          )}
        </div>
      ) : !paged && !pagination ? null : (
        <div className="flex items-center justify-between px-2 py-4 text-sm text-muted-foreground">
          <div className="flex items-center gap-4">
            <span>
              Showing {startItem} to {endItem} of {totalItems} results
            </span>
            <div className="flex items-center gap-2">
              <span>Show:</span>
              <Select
                value={String(pageSize)}
                onValueChange={(v) => {
                  const newSize = parseInt(v, 10);
                  onPageSizeChange(newSize);
                  // A caller's own handler resets the page (see PaginationInfo).
                  if (!pagination?.onPageSizeChange) onPageChange(1);
                }}
              >
                <SelectTrigger className="h-8 w-[80px]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="10">10</SelectItem>
                  <SelectItem value="50">50</SelectItem>
                  <SelectItem value="100">100</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              disabled={clampedPage === 1}
              onClick={() => onPageChange(Math.max(1, clampedPage - 1))}
              className="h-8 w-8 p-0"
            >
              <ChevronLeft className="h-4 w-4" />
            </Button>
            <span className="px-2">
              Page {clampedPage} of {totalPages}
            </span>
            <Button
              size="sm"
              variant="outline"
              disabled={clampedPage === totalPages}
              onClick={() => onPageChange(Math.min(totalPages, clampedPage + 1))}
              className="h-8 w-8 p-0"
            >
              <ChevronRight className="h-4 w-4" />
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
