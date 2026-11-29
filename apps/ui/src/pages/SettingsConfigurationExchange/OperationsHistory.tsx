// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * OperationsHistory — unified projection view (techspec §10).
 *
 * Reads from `GET /config-exchange/projection`, renders the most recent
 * operations across Platform Sync, Flow Git, and single-YAML Configuration Exchange.
 *
 * Uses the shared `DataTable` primitive with standard table paging controls
 * for consistency with the rest of the admin UI.
 */
import { useMemo } from 'react';
import { Loader2, RefreshCw } from 'lucide-react';

import type { ConfigExchangeOperationRecord } from '@/api/contract';
import { useConfigExchangeProjection } from '@/api/hooks/configExchange';
import { DataTable, type Column } from '@/components/DataTable';
import { StatusBadge } from '@/components/StatusBadge';
import { Button } from '@/components/ui/button';
import { formatDateWithOffset } from '@/lib/formatters';

const STATUS_VARIANT: Record<
  string,
  'success' | 'failed' | 'running' | 'paused' | 'cancelled' | 'default'
> = {
  SUCCESS: 'success',
  FAILED: 'failed',
  CONFLICT: 'failed',
  BLOCKED: 'paused',
  RUNNING: 'running',
  PENDING: 'running',
  CANCELLED: 'cancelled',
};

const HISTORY_FETCH_LIMIT = 200;

function formatDuration(ms: number | null | undefined): string {
  if (ms == null) return '—';
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

function nullableText(value: string | null | undefined): string {
  return value ?? '—';
}

function nullableSortValue(value: string | null | undefined): string {
  return value ?? '';
}

function historyColumns(): Column<ConfigExchangeOperationRecord>[] {
  return [
    {
      id: 'started',
      header: 'Started',
      accessor: (row) => (
        <span className="text-xs text-muted-foreground">
          {formatDateWithOffset(row.started_at)}
        </span>
      ),
      sortValue: (row) => row.started_at,
      filterValue: (row) => row.started_at,
    },
    {
      id: 'operation',
      header: 'Operation',
      accessor: (row) => nullableText(row.operation),
      sortValue: (row) => nullableSortValue(row.operation),
      filterValue: (row) => nullableSortValue(row.operation),
    },
    {
      id: 'scope',
      header: 'Scope',
      accessor: (row) => nullableText(row.scope),
      sortValue: (row) => nullableSortValue(row.scope),
      filterValue: (row) => nullableSortValue(row.scope),
    },
    {
      id: 'layout',
      header: 'Layout',
      accessor: (row) => nullableText(row.layout),
      sortValue: (row) => nullableSortValue(row.layout),
      filterValue: (row) => nullableSortValue(row.layout),
    },
    {
      id: 'transport',
      header: 'Transport',
      accessor: (row) => nullableText(row.transport),
      sortValue: (row) => nullableSortValue(row.transport),
      filterValue: (row) => nullableSortValue(row.transport),
    },
    {
      id: 'status',
      header: 'Status',
      accessor: (row) => {
        const status = nullableText(row.status);
        return <StatusBadge status={STATUS_VARIANT[status] ?? 'default'}>{status}</StatusBadge>;
      },
      sortValue: (row) => nullableSortValue(row.status),
      filterValue: (row) => nullableSortValue(row.status),
      filterType: 'select',
    },
    {
      id: 'actor',
      header: 'Actor',
      accessor: (row) => row.actor ?? '—',
      sortValue: (row) => row.actor ?? '',
      filterValue: (row) => row.actor ?? '',
    },
    {
      id: 'duration',
      header: 'Duration',
      accessor: (row) => (
        <span className="text-xs text-muted-foreground">{formatDuration(row.duration_ms)}</span>
      ),
      sortValue: (row) => row.duration_ms ?? -1,
      filterValue: (row) => formatDuration(row.duration_ms),
    },
  ];
}

export function OperationsHistory() {
  const query = useConfigExchangeProjection({ limit: HISTORY_FETCH_LIMIT });
  const columns = useMemo(() => historyColumns(), []);

  if (query.isLoading) {
    return (
      <div className="flex items-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" />
        Loading operations…
      </div>
    );
  }

  if (query.isError) {
    return (
      <div
        role="alert"
        className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive"
      >
        Failed to load operations:{' '}
        {query.error instanceof Error ? query.error.message : String(query.error)}
      </div>
    );
  }

  const items = query.data?.items ?? [];
  const nextCursor = query.data?.next_cursor;

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <h2 className="text-base font-medium text-foreground">Operations history</h2>
        <Button
          variant="outline"
          size="sm"
          onClick={() => {
            void query.refetch();
          }}
          className="gap-1"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          Refresh
        </Button>
      </div>

      <DataTable
        columns={columns}
        data={items}
        keyAccessor={(row) =>
          `${row.correlation_id}-${row.started_at}-${nullableSortValue(row.operation)}`
        }
        emptyMessage="No operations recorded yet."
      />

      {nextCursor ? (
        <p className="text-xs text-muted-foreground">
          Showing newest {HISTORY_FETCH_LIMIT} operations. Narrow filters or refresh to inspect
          additional history.
        </p>
      ) : null}
    </div>
  );
}
