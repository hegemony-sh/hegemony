// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ActivityChart - stacked daily run outcomes for the Home page.
 *
 * Lazy-loaded (recharts is heavy) via React.lazy in pages/Home.tsx, hence the
 * default export. Colors come from the theme tokens so the chart follows the
 * light/dark preference.
 */

import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';

import type { DashboardRunDay } from '@/api/contract';
import { dayLabel } from '@/components/home/dayLabel';

const SERIES = [
  { key: 'succeeded', label: 'Succeeded', color: 'var(--color-success)' },
  { key: 'failed', label: 'Failed', color: 'var(--color-destructive)' },
  { key: 'cancelled', label: 'Cancelled', color: 'var(--color-warning)' },
] as const;

export default function ActivityChart({ data }: { data: DashboardRunDay[] }) {
  const chartData = data.map((bucket) => ({ ...bucket, label: dayLabel(bucket.day) }));
  const totals = data.reduce(
    (acc, bucket) => ({
      succeeded: acc.succeeded + bucket.succeeded,
      failed: acc.failed + bucket.failed,
      cancelled: acc.cancelled + bucket.cancelled,
    }),
    { succeeded: 0, failed: 0, cancelled: 0 },
  );

  return (
    <>
      {/* The chart itself is decorative to a screen reader: recharts renders
          bare SVG rects with no accessible values, so the same numbers are
          published as a table that only assistive tech reaches. */}
      <table className="sr-only">
        <caption>Run outcomes per UTC day</caption>
        <thead>
          <tr>
            <th scope="col">Day (UTC)</th>
            {SERIES.map((series) => (
              <th key={series.key} scope="col">
                {series.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {chartData.map((bucket) => (
            <tr key={bucket.day}>
              <th scope="row">{bucket.label}</th>
              {SERIES.map((series) => (
                <td key={series.key}>{bucket[series.key]}</td>
              ))}
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr>
            <th scope="row">Total</th>
            {SERIES.map((series) => (
              <td key={series.key}>{totals[series.key]}</td>
            ))}
          </tr>
        </tfoot>
      </table>
      <div aria-hidden="true">
        <ResponsiveContainer width="100%" height={180}>
          <BarChart data={chartData} margin={{ top: 5, right: 8, left: 0, bottom: 0 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="var(--color-border)" vertical={false} />
            <XAxis
              dataKey="label"
              stroke="var(--color-muted-foreground)"
              fontSize={11}
              tickLine={false}
              axisLine={false}
            />
            <YAxis
              stroke="var(--color-muted-foreground)"
              fontSize={11}
              tickLine={false}
              axisLine={false}
              width={32}
              allowDecimals={false}
            />
            <Tooltip
              cursor={{ fill: 'var(--color-muted)', opacity: 0.4 }}
              contentStyle={{
                backgroundColor: 'var(--color-popover)',
                border: '1px solid var(--color-border)',
                borderRadius: '6px',
                fontSize: '0.8rem',
                color: 'var(--color-popover-foreground)',
              }}
              labelStyle={{ color: 'var(--color-muted-foreground)' }}
              formatter={(value: number | string, name: string) => [
                value,
                SERIES.find((series) => series.key === name)?.label ?? name,
              ]}
            />
            {SERIES.map((series) => (
              <Bar
                key={series.key}
                dataKey={series.key}
                stackId="outcomes"
                fill={series.color}
                maxBarSize={36}
                isAnimationActive={false}
              />
            ))}
          </BarChart>
        </ResponsiveContainer>
      </div>
    </>
  );
}
