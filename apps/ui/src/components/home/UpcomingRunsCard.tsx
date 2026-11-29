// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * UpcomingRunsCard - schedules about to fire.
 *
 * Everything else on Home is history. For anyone operating a network, what
 * is about to happen in the next few hours matters more than what already
 * did, so this sits alongside the outcome figures rather than below them.
 */

import { Link } from 'react-router-dom';
import { CalendarClock } from 'lucide-react';

import type { DashboardUpcomingRun } from '@/api/contract';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { formatDateWithOffset, formatRelativeTime } from '@/lib/formatters';

export function UpcomingRunsCard({ upcoming }: { upcoming: DashboardUpcomingRun[] }) {
  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0">
        <CardTitle className="text-base">Coming Up</CardTitle>
        <Link
          to="/triggers/schedules"
          className="text-sm text-muted-foreground hover:text-foreground"
        >
          All schedules
        </Link>
      </CardHeader>
      <CardContent>
        {upcoming.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            No schedules are due in the next 24 hours.
          </p>
        ) : (
          <ul className="divide-y divide-border">
            {upcoming.map((entry) => (
              <li key={entry.id}>
                <Link
                  to={`/schedules/${entry.id}`}
                  className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md px-2 py-2 text-foreground hover:bg-accent/50 hover:text-foreground"
                >
                  <CalendarClock className="h-4 w-4 shrink-0 text-muted-foreground" />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm">{entry.name}</span>
                    <span className="block truncate text-xs text-muted-foreground">
                      {entry.flow_name}
                    </span>
                  </span>
                  <span
                    className="text-xs text-muted-foreground"
                    title={formatDateWithOffset(entry.next_run_at)}
                  >
                    {formatRelativeTime(entry.next_run_at)}
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
