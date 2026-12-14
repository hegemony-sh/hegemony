// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared formatting utilities for dates, times, and durations
 */

import { serverNow } from './serverClock';

/**
 * Format a date string to time with milliseconds (HH:MM:SS.mmm)
 */
export function formatTime(dateStr: string): string {
  const date = new Date(dateStr);
  const time = date.toLocaleTimeString('en-US', { hour12: false });
  const ms = date.getMilliseconds().toString().padStart(3, '0');
  return `${time}.${ms}`;
}

/**
 * A short local date for tables, e.g. "14 Dec 2026"; the time goes in a tooltip.
 */
export function formatShortDate(dateStr: string): string {
  return new Date(dateStr).toLocaleDateString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  });
}

/**
 * Format a date string to full locale datetime
 */
export function formatDateTime(dateStr: string): string {
  return new Date(dateStr).toLocaleString();
}

/**
 * Format a byte count to a human-readable size (e.g., "1.5 MB", "512 B").
 */
export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || isNaN(bytes)) return '—';
  if (bytes < 1024) return `${bytes} B`;
  const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
  let value = bytes / 1024;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  return `${value.toFixed(value >= 10 || Number.isInteger(value) ? 0 : 1)} ${units[unitIndex]}`;
}

/**
 * Format seconds to human-readable duration (e.g., "1m 30s" or "45.2s")
 */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || isNaN(seconds)) return '-';
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const minutes = Math.floor(seconds / 60);
  const secs = (seconds % 60).toFixed(0);
  return `${minutes}m ${secs}s`;
}

/**
 * Parse a timestamp string as UTC.
 * Handles timestamps with or without timezone info (Z suffix or +00:00).
 */
function parseAsUTC(timestamp: string): number {
  // If timestamp already has timezone info, parse directly
  if (timestamp.endsWith('Z') || /[+-]\d{2}:\d{2}$/.test(timestamp)) {
    return new Date(timestamp).getTime();
  }
  // Otherwise, append Z to treat as UTC
  return new Date(timestamp + 'Z').getTime();
}

/**
 * Calculate duration between two timestamps
 * @param startAt - Start timestamp (ISO string, treated as UTC)
 * @param endAt - End timestamp (ISO string, treated as UTC) or null for "now"
 *
 * For a still-running item (endAt null) the end is the *server's* current
 * time (skew-corrected via {@link serverNow}), not the raw browser clock, so
 * a drifting local clock does not inflate the live elapsed. A finished item is
 * already the difference of two server timestamps.
 */
export function calculateDuration(startAt: string | null, endAt: string | null): string {
  if (!startAt) return '-';
  const start = parseAsUTC(startAt);
  const end = endAt ? parseAsUTC(endAt) : serverNow();
  const seconds = (end - start) / 1000;
  // A still-running item cannot have run for a negative time: serverNow() is
  // an estimate, and for something started moments ago a residual skew of a
  // few hundred ms would otherwise render as "-0.4s". A finished item is the
  // difference of two server timestamps and is left alone — a negative there
  // is real data worth seeing.
  return formatDuration(endAt ? seconds : Math.max(0, seconds));
}

/**
 * Get the timezone offset for a specific date as a string (e.g., "+1", "-5", "+5:30").
 * Using the date parameter ensures correct offset for DST transitions.
 */
function getLocalOffset(date: Date): string {
  const offsetMinutes = date.getTimezoneOffset();
  const hours = Math.floor(Math.abs(offsetMinutes) / 60);
  const minutes = Math.abs(offsetMinutes) % 60;
  const sign = offsetMinutes <= 0 ? '+' : '-';
  if (minutes === 0) {
    return `${sign}${hours}`;
  }
  return `${sign}${hours}:${minutes.toString().padStart(2, '0')}`;
}

/**
 * Format a UTC datetime string showing both UTC time and local time equivalent.
 * Returns: "Feb 4, 2026, 09:00 UTC (10:00 local)" or "-" for null/undefined
 */
export function formatDateWithOffset(
  isoString: string | null | undefined,
  options: { seconds?: boolean } = {},
): string {
  if (!isoString) return '-';

  const date = new Date(isoString);
  const seconds = options.seconds ? { second: '2-digit' as const } : {};

  // Format as UTC
  const utcFormatted = date.toLocaleString('en-US', {
    timeZone: 'UTC',
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    ...seconds,
    hour12: false,
  });

  // Format local time (just HH:MM, or HH:MM:SS when seconds are asked for)
  const localTime = date.toLocaleTimeString('en-US', {
    hour: '2-digit',
    minute: '2-digit',
    ...seconds,
    hour12: false,
  });

  const offset = getLocalOffset(date);

  return `${utcFormatted} UTC (${localTime} UTC${offset})`;
}

/**
 * Get a relative time string for future dates (e.g., "in 2 hours", "in 3 days")
 */
export function formatRelativeTime(isoString: string | null | undefined): string {
  if (!isoString) return '-';

  const date = new Date(isoString);
  // Server-stamped schedule times compare against the server's "now".
  const now = serverNow();
  const diffMs = date.getTime() - now;

  if (diffMs < 0) return 'past';

  const diffMinutes = Math.floor(diffMs / 60000);
  const diffHours = Math.floor(diffMs / 3600000);
  const diffDays = Math.floor(diffMs / 86400000);

  if (diffMinutes < 1) return 'in < 1 min';
  if (diffMinutes < 60) return `in ${diffMinutes} min`;
  if (diffHours < 24) return `in ${diffHours}h`;
  return `in ${diffDays}d`;
}

/**
 * How long ago a past timestamp was, against the server clock
 * (e.g. "just now", "5 min ago", "3h ago", "2d ago"); "-" for null.
 */
export function formatTimeAgo(isoString: string | null | undefined): string {
  if (!isoString) return '-';
  const date = new Date(isoString);
  const diffMs = serverNow() - date.getTime();
  if (diffMs < 0) return 'just now';
  const diffMinutes = Math.floor(diffMs / 60000);
  const diffHours = Math.floor(diffMs / 3600000);
  const diffDays = Math.floor(diffMs / 86400000);
  if (diffMinutes < 1) return 'just now';
  if (diffMinutes < 60) return `${diffMinutes} min ago`;
  if (diffHours < 24) return `${diffHours}h ago`;
  return `${diffDays}d ago`;
}
