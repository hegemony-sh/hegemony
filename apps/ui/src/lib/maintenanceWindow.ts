// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * How a maintenance window reads on screen: its times in a zone, and how long
 * until it opens. Shared by the run page's banner and the Runs list, so both
 * say the same thing about the same window.
 */
import { formatFileRef, isFileRef } from '@/lib/fileRefs';
import { serverNow } from '@/lib/serverClock';

/** "15 Nov 2026, 02:00" in `timeZone` (the viewer's when omitted); '-' when unset. */
export function formatWindowTime(iso: string | null | undefined, timeZone?: string): string {
  if (!iso) return '-';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat(undefined, {
      dateStyle: 'medium',
      timeStyle: 'short',
      timeZone,
    }).format(date);
  } catch {
    return date.toISOString();
  }
}

/** "Opens in 1 d 2 h", "Opens in 5 min", "Opening now"; null when the start is unknown. */
export function windowCountdown(startIso: string | null | undefined): string | null {
  if (!startIso) return null;
  const seconds = Math.floor((new Date(startIso).getTime() - serverNow()) / 1000);
  if (Number.isNaN(seconds)) return null;
  if (seconds <= 0) return 'Opening now';
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (days > 0) return `Opens in ${days} d ${hours} h`;
  if (hours > 0) return `Opens in ${hours} h ${minutes} min`;
  if (minutes > 0) return `Opens in ${minutes} min`;
  return `Opens in ${seconds} s`;
}

/** True for a value shaped like a maintenance window (`{ start, end, ... }`). */
export function isWindowValue(
  value: unknown,
): value is { start: string; end: string; timezone?: string } {
  return (
    typeof value === 'object' &&
    value !== null &&
    typeof (value as { start?: unknown }).start === 'string' &&
    typeof (value as { end?: unknown }).end === 'string'
  );
}

/**
 * A run input or schedule parameter as one line of text. A maintenance window
 * reads as its times in its own zone, a repository file as `repository: path`;
 * any other object as JSON (never "[object Object]").
 */
export function formatInputValue(value: unknown): string {
  if (value === null || value === undefined) return '\u2014';
  if (isWindowValue(value)) {
    const zone = value.timezone || 'UTC';
    // A wall-clock string (no offset) is shown as typed.
    const show = (text: string) =>
      /[zZ]$|[+-]\d{2}:\d{2}$/.test(text)
        ? formatWindowTime(text, zone)
        : text.slice(0, 16).replace('T', ' ');
    return `${show(value.start)} to ${show(value.end)} (${zone})`;
  }
  // A repository file field's value: one ref, or a list of them.
  if (isFileRef(value)) return formatFileRef(value);
  if (Array.isArray(value) && value.length > 0 && value.every(isFileRef)) {
    return value.map(formatFileRef).join(', ');
  }
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

/** The viewer's IANA time zone. */
export function viewerTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}
