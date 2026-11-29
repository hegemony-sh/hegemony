// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * TimeWindowInput - pick a maintenance window: a start, a length and a zone.
 *
 * The value is what a `core.time_window` form field takes:
 * `{ start, end, timezone }`. The person types wall-clock times in the chosen
 * zone; the component resolves them to instants and emits those (ISO 8601 in
 * UTC), so the server stores exactly the window shown here, also on the
 * nights the clocks change:
 *
 * - a time the clocks repeat (the night they go back) means the first of the
 *   two, as the server reads it;
 * - a time the clocks skip (the night they go forward) cannot be resolved: it
 *   stays as typed, the component says why, and the form does not submit;
 * - lengths count real hours between the two instants.
 *
 * A stored value (UTC, as a re-run copies it) is shown in the window's zone.
 * Picking a length ("2 h") is the quick path; "Custom" shows an end field.
 */
import { useId, useMemo, useRef, useState } from 'react';
import { Input } from '@/components/ui/input';
import { Button } from '@/components/ui/button';
import { SearchableSelect } from '@/components/ui/searchable-select';
import { serverNow } from '@/lib/serverClock';

export interface TimeWindowValue {
  start: string;
  end: string;
  timezone: string;
}

const LENGTH_HOURS = [1, 2, 4, 8] as const;
const DEFAULT_LENGTH_MINUTES = 120;

/** The browser's IANA zone, or UTC when it does not say. */
export function browserTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

function timeZoneOptions(current: string): string[] {
  let zones: string[] = [];
  try {
    const intl = Intl as unknown as { supportedValuesOf?: (key: string) => string[] };
    zones = intl.supportedValuesOf?.('timeZone') ?? [];
  } catch {
    zones = [];
  }
  const all = new Set(['UTC', ...zones]);
  if (current) all.add(current);
  return Array.from(all).sort((a, b) => (a === 'UTC' ? -1 : b === 'UTC' ? 1 : a.localeCompare(b)));
}

const WALL_CLOCK = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/;
const HAS_OFFSET = /[zZ]$|[+-]\d{2}:\d{2}$/;
const DAY_MS = 86_400_000;

/** A wall-clock `YYYY-MM-DDTHH:MM` read as if it were UTC, in ms (null when not one). */
function wallClockAsUtcMs(value: string): number | null {
  const m = WALL_CLOCK.exec(value);
  if (!m) return null;
  const date = new Date(0);
  // setUTCFullYear keeps years 0-99 as they are (Date.UTC maps them to 19xx).
  date.setUTCFullYear(+m[1], +m[2] - 1, +m[3]);
  date.setUTCHours(+m[4], +m[5], 0, 0);
  const ms = date.getTime();
  return Number.isNaN(ms) ? null : ms;
}

/** The wall clock `timezone` shows at the instant `ms`, as `YYYY-MM-DDTHH:MM`. */
function wallClockAt(ms: number, timezone: string): string {
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return '';
  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: timezone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
    }).formatToParts(date);
    const get = (type: string) => parts.find((p) => p.type === type)?.value ?? '00';
    return `${get('year').padStart(4, '0')}-${get('month')}-${get('day')}T${get('hour')}:${get('minute')}`;
  } catch {
    return date.toISOString().slice(0, 16);
  }
}

/** A wall-clock value from a stored one (an instant with an offset, or already wall-clock). */
export function toWallClock(value: string | undefined, timezone: string): string {
  if (!value) return '';
  if (!HAS_OFFSET.test(value)) return value.slice(0, 16);
  return wallClockAt(new Date(value).getTime(), timezone);
}

/**
 * Every instant at which `timezone` shows the wall clock `wall`, earliest first:
 * none for a time the clocks skip, two for a time they repeat, else one.
 */
export function wallToInstants(wall: string, timezone: string): number[] {
  const naive = wallClockAsUtcMs(wall);
  if (naive === null) return [];
  const target = wall.slice(0, 16);
  const found = new Set<number>();
  // The zone's offset on either side of any change near this time.
  for (const probe of [naive - DAY_MS, naive, naive + DAY_MS]) {
    const shown = wallClockAsUtcMs(wallClockAt(probe, timezone));
    if (shown === null) continue;
    const instant = naive - (shown - Math.floor(probe / 60_000) * 60_000);
    if (wallClockAt(instant, timezone) === target) found.add(instant);
  }
  return [...found].sort((x, y) => x - y);
}

/** The instant a value names (null when it is a wall clock that cannot be resolved). */
function instantOf(value: string | undefined, timezone: string, after?: number): number | null {
  if (!value) return null;
  if (HAS_OFFSET.test(value)) {
    const ms = new Date(value).getTime();
    return Number.isNaN(ms) ? null : ms;
  }
  // Seconds of a wall-clock time (a hand-written or copied value) count, as
  // on the server; every zone's offset is whole minutes.
  const seconds = /^.{16}:(\d{2}(?:\.\d+)?)/.exec(value);
  const extra = seconds ? Math.round(Number(seconds[1]) * 1000) : 0;
  const instants = wallToInstants(value, timezone).map((ms) => ms + extra);
  if (after !== undefined) return instants.find((ms) => ms > after) ?? instants[0] ?? null;
  return instants[0] ?? null;
}

/** An instant as the form submits it: ISO 8601 in UTC, to the minute. */
function isoInstant(ms: number): string {
  return new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z');
}

/** `start` plus real hours, as an instant ('' when the start cannot be resolved). */
export function addHours(start: string, hours: number, timezone = 'UTC'): string {
  const instant = instantOf(start, timezone);
  return instant === null ? '' : isoInstant(instant + hours * 3_600_000);
}

/** Real length of the window in minutes, or null when either end is unset or unresolvable. */
export function windowLengthMinutes(value: Partial<TimeWindowValue>): number | null {
  const timezone = value.timezone || 'UTC';
  const start = instantOf(value.start, timezone);
  if (start === null) return null;
  const end = instantOf(value.end, timezone, start);
  if (end === null) return null;
  return Math.round((end - start) / 60_000);
}

/**
 * What a form rule reads of a window: its two instants (ms), and its start
 * and end on the wall clock of its zone (`YYYY-MM-DDTHH:MM`). Null when either end is
 * unset or cannot be resolved.
 */
export function windowFacts(
  value: Partial<TimeWindowValue> | null | undefined,
): { start: number; end: number; localStart: string; localEnd: string } | null {
  if (!value) return null;
  const timezone = value.timezone || 'UTC';
  const start = instantOf(value.start, timezone);
  if (start === null) return null;
  const end = instantOf(value.end, timezone, start);
  if (end === null) return null;
  return {
    start,
    end,
    localStart: wallClockAt(start, timezone),
    localEnd: wallClockAt(end, timezone),
  };
}

/** True when no start is chosen: an optional window left empty is not sent. */
export function isTimeWindowEmpty(value: unknown): boolean {
  return value == null || typeof value !== 'object' || !(value as Partial<TimeWindowValue>).start;
}

/** "2 h", "1 h 30 min", "45 min". */
export function formatLength(minutes: number): string {
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  if (h && m) return `${h} h ${m} min`;
  if (h) return `${h} h`;
  return `${m} min`;
}

function unresolvedProblem(value: string, timezone: string, what: 'start' | 'end'): string {
  if (!WALL_CLOCK.test(value)) return 'Enter a valid date and time';
  return `This ${what} time does not exist in ${timezone}: the clocks change then. Choose another time`;
}

/**
 * Problem with the window, for the form to show, or null when it is fine.
 * `now` (ms) is the time a window must not have ended by; the server's clock
 * by default.
 */
export function timeWindowProblem(
  value: Partial<TimeWindowValue> | null | undefined,
  now: number = serverNow(),
): string | null {
  if (!value || !value.start) return 'Choose when the window starts';
  const timezone = value.timezone || 'UTC';
  const start = instantOf(value.start, timezone);
  if (start === null) return unresolvedProblem(value.start, timezone, 'start');
  if (!value.end) return 'Choose how long the window is';
  const end = instantOf(value.end, timezone, start);
  if (end === null) return unresolvedProblem(value.end, timezone, 'end');
  if (end <= start) return 'The window must end after it starts';
  if (end <= now) return 'The window has already ended';
  return null;
}

export interface TimeWindowInputProps {
  value: Partial<TimeWindowValue> | null | undefined;
  onChange: (value: TimeWindowValue) => void;
  disabled?: boolean;
  /** Prefix for element ids, so several inputs can share a page. */
  idPrefix?: string;
}

export function TimeWindowInput({ value, onChange, disabled, idPrefix }: TimeWindowInputProps) {
  const generatedId = useId();
  const prefix = idPrefix ?? `time-window-${generatedId}`;
  const timezone = value?.timezone || browserTimeZone();
  const rawStart = value?.start ?? '';
  const rawEnd = value?.end ?? '';
  // What the two date-time fields show: the wall clock in the window's zone.
  const start = toWallClock(rawStart, timezone);
  const end = toWallClock(rawEnd, timezone);
  const startMs = instantOf(rawStart, timezone);
  const length = windowLengthMinutes({ start: rawStart, end: rawEnd, timezone });
  // The length to keep when the start moves; survives a start that is
  // half-typed (a year being retyped digit by digit is not a date yet).
  const keptLength = useRef(DEFAULT_LENGTH_MINUTES);
  if (length !== null && length > 0) keptLength.current = length;
  const presetHours = LENGTH_HOURS.find((h) => length === h * 60) ?? null;
  // "Custom" stays chosen while its field is cleared or retyped; a window
  // that arrives with another length (a stored one) shows the field too.
  const [customChosen, setCustomChosen] = useState(false);
  const showCustomEnd = customChosen || (Boolean(rawEnd) && presetHours === null);
  const zones = useMemo(
    () => timeZoneOptions(timezone).map((zone) => ({ value: zone, label: zone })),
    [timezone],
  );

  const emit = (next: Partial<TimeWindowValue>) =>
    onChange({ start: rawStart, end: rawEnd, timezone, ...next });

  const handleStart = (wall: string) => {
    const instant = instantOf(wall, timezone);
    // Not a time (yet), or one the clocks skip: kept as typed, so the field
    // shows it and the form says what is wrong.
    if (instant === null) return emit({ start: wall });
    emit({ start: isoInstant(instant), end: isoInstant(instant + keptLength.current * 60_000) });
  };

  const handleEnd = (wall: string) => {
    const instant = instantOf(wall, timezone, startMs ?? undefined);
    emit({ end: instant === null ? wall : isoInstant(instant) });
  };

  const handleZone = (zone: string) => {
    // The times typed stay the times meant: 02:00 in Prague becomes 02:00 in
    // the new zone, with the same length.
    const instant = instantOf(start, zone);
    if (instant === null) return emit({ timezone: zone, start, end });
    emit({
      timezone: zone,
      start: start ? isoInstant(instant) : '',
      end: length !== null && length > 0 ? isoInstant(instant + length * 60_000) : end,
    });
  };

  const problem =
    rawStart || rawEnd ? timeWindowProblem({ start: rawStart, end: rawEnd, timezone }) : null;
  const noteId = `${prefix}-note`;

  return (
    <div className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1.5">
          <label htmlFor={`${prefix}-start`} className="text-xs font-medium text-muted-foreground">
            Starts
          </label>
          <Input
            id={`${prefix}-start`}
            type="datetime-local"
            value={start}
            disabled={disabled}
            aria-describedby={noteId}
            aria-invalid={problem ? true : undefined}
            onChange={(e) => handleStart(e.target.value)}
          />
        </div>
        <div className="space-y-1.5">
          <span className="text-xs font-medium text-muted-foreground">Time zone</span>
          <SearchableSelect
            options={zones}
            value={timezone}
            onChange={(zone) => handleZone(zone || 'UTC')}
            disabled={disabled}
            searchPlaceholder="Search time zones..."
            ariaLabel="Time zone"
          />
        </div>
      </div>

      <div className="space-y-1.5">
        <span className="text-xs font-medium text-muted-foreground">Length</span>
        <div className="flex flex-wrap gap-2" role="group" aria-label="Window length">
          {LENGTH_HOURS.map((hours) => (
            <Button
              key={hours}
              type="button"
              size="sm"
              variant={!showCustomEnd && presetHours === hours ? 'default' : 'outline'}
              disabled={disabled || startMs === null}
              aria-pressed={!showCustomEnd && presetHours === hours}
              onClick={() => {
                if (startMs === null) return;
                setCustomChosen(false);
                emit({ end: isoInstant(startMs + hours * 3_600_000) });
              }}
            >
              {hours} h
            </Button>
          ))}
          <Button
            type="button"
            size="sm"
            variant={showCustomEnd ? 'default' : 'outline'}
            disabled={disabled || startMs === null}
            aria-pressed={showCustomEnd}
            onClick={() => {
              if (showCustomEnd || startMs === null) return;
              setCustomChosen(true);
              // Keeps the window as it is; only a window with no end gets one.
              if (!rawEnd) emit({ end: isoInstant(startMs + 3 * 3_600_000) });
            }}
          >
            Custom
          </Button>
        </div>
      </div>

      {showCustomEnd && (
        <div className="space-y-1.5">
          <label htmlFor={`${prefix}-end`} className="text-xs font-medium text-muted-foreground">
            Ends
          </label>
          <Input
            id={`${prefix}-end`}
            type="datetime-local"
            value={end}
            min={start || undefined}
            disabled={disabled}
            aria-describedby={noteId}
            aria-invalid={problem ? true : undefined}
            onChange={(e) => handleEnd(e.target.value)}
          />
        </div>
      )}

      <p
        id={noteId}
        aria-live="polite"
        className={`text-xs ${problem ? 'text-destructive' : 'text-muted-foreground'}`}
      >
        {problem
          ? problem
          : start && end && length !== null
            ? `${start.replace('T', ' ')} to ${end.replace('T', ' ')} (${formatLength(length)}), ${timezone}`
            : ''}
      </p>
    </div>
  );
}
