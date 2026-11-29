// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Short weekday + day-of-month label for a chart's X axis (e.g. "Mon 24").
 *
 * Shared by the two Home charts, which sit side by side over the same
 * `DashboardRunDay[]`: a second copy would let them label the same day
 * differently the first time this format changes.
 *
 * Pinned to UTC because the buckets are UTC calendar days. Formatting them in
 * the reader's zone would slide every label by a day for anyone far enough
 * east or west.
 */
export function dayLabel(isoDay: string): string {
  const parsed = new Date(`${isoDay}T00:00:00Z`);
  if (Number.isNaN(parsed.getTime())) return isoDay;
  return parsed.toLocaleDateString(undefined, {
    weekday: 'short',
    day: 'numeric',
    timeZone: 'UTC',
  });
}
