// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The health of a secret backend or file repository, from its last connection
 * test: the list column, the summary above the list and the detail page's facts.
 */

import type { Column } from '@/components/DataTable';
import { StatusBadge } from '@/components/StatusBadge';
import { Card, CardContent } from '@/components/ui/card';
import { describeConnectionHealth, type ConnectionTest } from '@/lib/connectionHealth';
import { formatDateWithOffset, formatTimeAgo } from '@/lib/formatters';
import { isConnectionTestStale } from '@/lib/inventorySync';

function ConnectionHealthBadge({ test }: { test: ConnectionTest }) {
  const health = describeConnectionHealth(test);
  return (
    <StatusBadge status={health.badge} showDot>
      {health.label}
    </StatusBadge>
  );
}

/** The Health column both lists show. */
export function connectionHealthColumn<T extends ConnectionTest>(): Column<T> {
  return {
    id: 'health',
    header: 'Health',
    accessor: (row) => (
      <div className="max-w-xs space-y-1">
        <ConnectionHealthBadge test={row} />
        {row.enabled === false ? null : row.last_test_error ? (
          <div className="truncate text-xs text-destructive" title={row.last_test_error}>
            {row.last_test_error}
          </div>
        ) : row.last_tested_at ? (
          <div
            className={
              isConnectionTestStale(row.last_tested_at)
                ? 'text-xs text-warning'
                : 'text-xs text-muted-foreground'
            }
            title={formatDateWithOffset(row.last_tested_at)}
          >
            Tested {formatTimeAgo(row.last_tested_at)}
          </div>
        ) : null}
      </div>
    ),
    sortValue: (row) => describeConnectionHealth(row).label,
    filterValue: (row) => describeConnectionHealth(row).label,
    filterType: 'select',
  };
}

/** How many connections there are, how many work and how many need someone. */
export function ConnectionHealthSummary({
  label,
  tests,
}: {
  label: string;
  tests: ConnectionTest[];
}) {
  const count = (wanted: string) =>
    tests.filter((test) => describeConnectionHealth(test).label === wanted).length;
  const failing = count('Failing');
  const rest = [
    [count('Not checked'), 'not checked'],
    [count('Disabled'), 'disabled'],
  ]
    .filter(([amount]) => amount !== 0)
    .map(([amount, name]) => `${amount} ${name}`)
    .join(' · ');

  return (
    <div className="mb-6 grid gap-4 sm:grid-cols-3">
      <Card>
        <CardContent className="space-y-1 pt-6">
          <p className="text-xs text-muted-foreground">{label}</p>
          <p className="text-2xl font-semibold">
            {tests.length} <span className="text-sm font-normal text-muted-foreground">{rest}</span>
          </p>
        </CardContent>
      </Card>
      <Card>
        <CardContent className="space-y-1 pt-6">
          <p className="text-xs text-muted-foreground">Healthy</p>
          <p className="text-2xl font-semibold text-success">{count('Healthy')}</p>
        </CardContent>
      </Card>
      <Card className={failing > 0 ? 'border-destructive/50' : ''}>
        <CardContent className="space-y-1 pt-6">
          <p className="text-xs text-muted-foreground">Need attention</p>
          <p className={`text-2xl font-semibold ${failing > 0 ? 'text-destructive' : ''}`}>
            {failing} <span className="text-sm font-normal text-muted-foreground">failing</span>
          </p>
        </CardContent>
      </Card>
    </div>
  );
}

/** Health and the last test, as facts in a detail page's card. */
export function ConnectionHealthFacts({ test }: { test: ConnectionTest }) {
  return (
    <>
      <div>
        <p className="mb-1 text-xs text-muted-foreground">Health</p>
        <ConnectionHealthBadge test={test} />
        {test.enabled !== false && test.last_test_error && (
          <p className="mt-1 break-words text-xs text-destructive">{test.last_test_error}</p>
        )}
      </div>
      <div>
        <p className="text-xs text-muted-foreground">Last connection test</p>
        <p className={isConnectionTestStale(test.last_tested_at) ? 'text-warning' : 'font-medium'}>
          {test.last_tested_at ? formatDateWithOffset(test.last_tested_at) : 'Not tested yet'}
        </p>
      </div>
    </>
  );
}
