// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * DurationChart - how long successful runs took, per UTC day.
 *
 * Deliberately a separate chart from ActivityChart rather than a second axis
 * on it. Counts and seconds share no scale, and overlaying them would mean a
 * dual-axis chart whose crossings imply relationships that are artefacts of
 * the two scalings.
 *
 * One measure, one hue: the shaded band spans the median to the 95th
 * percentile and the line marks the median, so the spread reads as "typical,
 * and the tail above it" rather than as two unrelated series. Days when
 * nothing succeeded have no duration and break the line rather than being
 * drawn as zero.
 *
 * Lazy-loaded alongside the activity chart (recharts is heavy), hence the
 * default export.
 */

import {
  Area,
  CartesianGrid,
  ComposedChart,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';

import type { DashboardRunDay } from '@/api/contract';
import { dayLabel } from '@/components/home/dayLabel';
import { formatDuration } from '@/lib/formatters';

export default function DurationChart({ data }: { data: DashboardRunDay[] }) {
  const chartData = data.map((bucket) => ({
    day: bucket.day,
    label: dayLabel(bucket.day),
    p50: bucket.duration_p50_seconds,
    p95: bucket.duration_p95_seconds,
    // recharts draws a range area from a [low, high] pair. Both ends must be
    // present or the band is meaningless, so a day with neither is a gap.
    spread:
      bucket.duration_p50_seconds != null && bucket.duration_p95_seconds != null
        ? ([bucket.duration_p50_seconds, bucket.duration_p95_seconds] as [number, number])
        : null,
  }));
  const measured = chartData.filter((bucket) => bucket.p50 != null);

  if (measured.length === 0) {
    return (
      <p className="py-6 text-center text-sm text-muted-foreground">
        No runs have succeeded in this window yet, so there is no duration to trend.
      </p>
    );
  }

  return (
    <>
      {/* Same contract as the activity chart: recharts emits bare SVG with no
          accessible values, so the numbers are published as a table instead. */}
      <table className="sr-only">
        <caption>Duration of successful runs per UTC day</caption>
        <thead>
          <tr>
            <th scope="col">Day (UTC)</th>
            <th scope="col">Median</th>
            <th scope="col">95th percentile</th>
          </tr>
        </thead>
        <tbody>
          {chartData.map((bucket) => (
            <tr key={bucket.day}>
              <th scope="row">{bucket.label}</th>
              <td>{bucket.p50 == null ? 'no successful runs' : formatDuration(bucket.p50)}</td>
              <td>{bucket.p95 == null ? 'no successful runs' : formatDuration(bucket.p95)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div aria-hidden="true">
        <ResponsiveContainer width="100%" height={140}>
          <ComposedChart data={chartData} margin={{ top: 5, right: 8, left: 0, bottom: 0 }}>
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
              width={48}
              tickFormatter={(value: number) => formatDuration(value)}
            />
            <Tooltip
              cursor={{
                stroke: 'var(--color-muted-foreground)',
                strokeWidth: 1,
              }}
              contentStyle={{
                backgroundColor: 'var(--color-popover)',
                border: '1px solid var(--color-border)',
                borderRadius: '6px',
                fontSize: '0.8rem',
                color: 'var(--color-popover-foreground)',
              }}
              labelStyle={{ color: 'var(--color-muted-foreground)' }}
              formatter={(value: number | number[] | string, name: string) => {
                if (name === 'spread') {
                  const [, high] = value as number[];
                  return [formatDuration(high), '95th percentile'];
                }
                return [formatDuration(value as number), 'Median'];
              }}
            />
            <Area
              dataKey="spread"
              stroke="none"
              fill="var(--color-info)"
              fillOpacity={0.18}
              connectNulls={false}
              isAnimationActive={false}
            />
            <Line
              dataKey="p50"
              stroke="var(--color-info)"
              strokeWidth={2}
              dot={false}
              connectNulls={false}
              isAnimationActive={false}
            />
          </ComposedChart>
        </ResponsiveContainer>
      </div>
    </>
  );
}
