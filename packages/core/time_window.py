# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance windows: the value a ``core.time_window`` form field holds.

One reader for the three places a window is read: the form field that checks
it when a run is created, the API that moves a waiting run's window, and the
``wait_window`` node in the worker that holds the run until the window opens.

A window is a mapping::

    {"start": "2026-11-15T01:00:00Z", "end": "2026-11-15T03:00:00Z",
     "timezone": "Europe/Prague"}

``start`` and ``end`` are ISO 8601 date-times. :func:`normalize_time_window`
accepts them with an offset, or without one when ``timezone`` names the zone
they are in (what a ``datetime-local`` input gives), and returns them in UTC
with an offset. :func:`parse_time_window` reads only that normalized form, so
it needs no time-zone database: the worker calls it inside the Temporal
workflow sandbox. ``timezone`` is kept for display; it never changes the
instants.

This module MUST NOT import FastAPI, Temporal, SQLAlchemy, or any framework.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

#: Form field type id of a maintenance window.
TIME_WINDOW_FIELD_TYPE = "core.time_window"

#: Handler id of a wait-for-window node (the engine runs it itself).
WAIT_WINDOW_HANDLER = "control.wait_window"

#: Node param naming the run input that holds a wait-for-window node's window.
WINDOW_INPUT_PARAM = "window_input"


class TimeWindowError(ValueError):
    """A value that is not a valid maintenance window; the message says why."""


@dataclass(frozen=True)
class TimeWindow:
    """A maintenance window: two instants in UTC and the zone it was set in."""

    start: datetime
    end: datetime
    timezone: str = "UTC"

    def as_value(self) -> dict[str, str]:
        """The window as a run input stores it (UTC instants, ISO 8601)."""
        return {
            "start": _iso_utc(self.start),
            "end": _iso_utc(self.end),
            "timezone": self.timezone,
        }

    def has_ended(self, now: datetime) -> bool:
        """Whether the window is over at ``now`` (its end is not included)."""
        return now >= self.end

    def has_started(self, now: datetime) -> bool:
        """Whether the window is open, or over, at ``now``."""
        return now >= self.start


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TimeWindowError("A maintenance window needs a start and an end")
    return value


def _timezone_name(value: Mapping[str, Any]) -> str:
    timezone = value.get("timezone")
    if timezone is None or timezone == "":
        return "UTC"
    if not isinstance(timezone, str):
        raise TimeWindowError("The window's time zone must be a name such as Europe/Prague")
    return timezone


def _read_moment(raw: Any, label: str, zone: Any | None) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise TimeWindowError(f"The window's {label} time is missing")
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise TimeWindowError(
            f"The window's {label} time {raw!r} is not an ISO 8601 date and time"
        ) from exc
    try:
        if moment.tzinfo is None:
            if zone is None:
                raise TimeWindowError(f"The window's {label} time {raw!r} has no UTC offset")
            local = moment.replace(tzinfo=zone)
            # A wall-clock time skipped by a daylight-saving change (02:30 on
            # the night the clocks go forward) does not exist: converting it
            # would silently move the window by the size of the change.
            if local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != moment:
                raise TimeWindowError(
                    f"The window's {label} time {raw!r} does not exist in {zone}: the clocks "
                    "change then (daylight saving). Choose another time"
                )
            moment = local
        return moment.astimezone(UTC)
    except OverflowError as exc:
        # Year 1 or 9999 with an offset falls off the calendar in UTC.
        raise TimeWindowError(f"The window's {label} time {raw!r} is out of range") from exc


def _checked(start: datetime, end: datetime, timezone: str) -> TimeWindow:
    if end <= start:
        raise TimeWindowError("The window must end after it starts")
    return TimeWindow(start=start, end=end, timezone=timezone)


def parse_time_window(value: Any) -> TimeWindow:
    """Read a normalized window (start and end carry a UTC offset).

    No time-zone database is used, so this is safe in the workflow sandbox.

    Raises:
        TimeWindowError: When the value is not a mapping with a start before
            its end, each an ISO 8601 date-time with an offset.
    """
    mapping = _as_mapping(value)
    timezone = _timezone_name(mapping)
    start = _read_moment(mapping.get("start"), "start", None)
    end = _read_moment(mapping.get("end"), "end", None)
    return _checked(start, end, timezone)


def normalize_time_window(value: Any) -> TimeWindow:
    """Read a window as a person or a client submits it.

    A start or end without an offset is a wall-clock time in the window's
    ``timezone`` (UTC when none is given); daylight-saving rules of that zone
    apply. A time the clocks skip is refused; a time they repeat (the night
    they go back) is read as the first of the two. The zone has to be one the
    time-zone database knows.

    Raises:
        TimeWindowError: When the zone is unknown, a wall-clock time does not
            exist in it, or the value is not a window (see
            :func:`parse_time_window`).
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    mapping = _as_mapping(value)
    timezone = _timezone_name(mapping)
    # "localtime" is a file of the time-zone database, not a zone: it would
    # read the window in whatever zone the server happens to run in.
    if timezone.lower() == "localtime":
        raise TimeWindowError(f"Unknown time zone {timezone!r}")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise TimeWindowError(f"Unknown time zone {timezone!r}") from exc
    start = _read_moment(mapping.get("start"), "start", zone)
    end = _read_moment(mapping.get("end"), "end", zone)
    return _checked(start, end, timezone)
