# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for maintenance windows (packages.core.time_window)."""

from datetime import UTC, datetime

import pytest

from packages.core.time_window import (
    TimeWindow,
    TimeWindowError,
    normalize_time_window,
    parse_time_window,
)


def test_normalize_reads_wall_clock_in_its_zone_and_stores_utc():
    # Prague is UTC+1 in November (no daylight saving).
    window = normalize_time_window(
        {"start": "2026-11-15T02:00", "end": "2026-11-15T04:00", "timezone": "Europe/Prague"}
    )

    assert window.start == datetime(2026, 11, 15, 1, 0, tzinfo=UTC)
    assert window.end == datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
    assert window.as_value() == {
        "start": "2026-11-15T01:00:00Z",
        "end": "2026-11-15T03:00:00Z",
        "timezone": "Europe/Prague",
    }


def test_normalize_applies_daylight_saving_of_the_zone():
    # Prague is UTC+2 in July.
    window = normalize_time_window(
        {"start": "2026-07-15T02:00", "end": "2026-07-15T03:00", "timezone": "Europe/Prague"}
    )

    assert window.start == datetime(2026, 7, 15, 0, 0, tzinfo=UTC)


def test_normalize_keeps_explicit_offsets():
    window = normalize_time_window(
        {"start": "2026-11-15T02:00:00+05:00", "end": "2026-11-15T03:00:00Z"}
    )

    assert window.start == datetime(2026, 11, 14, 21, 0, tzinfo=UTC)
    assert window.timezone == "UTC"


def test_parse_reads_the_normalized_form_round_trip():
    value = normalize_time_window(
        {"start": "2026-11-15T02:00", "end": "2026-11-15T04:00", "timezone": "Europe/Prague"}
    ).as_value()

    assert parse_time_window(value) == TimeWindow(
        start=datetime(2026, 11, 15, 1, 0, tzinfo=UTC),
        end=datetime(2026, 11, 15, 3, 0, tzinfo=UTC),
        timezone="Europe/Prague",
    )


def test_parse_refuses_a_time_without_offset():
    # The worker never has a time-zone database to read wall-clock times with.
    with pytest.raises(TimeWindowError, match="no UTC offset"):
        parse_time_window({"start": "2026-11-15T02:00", "end": "2026-11-15T04:00Z"})


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (None, "needs a start and an end"),
        ("2026-11-15T02:00", "needs a start and an end"),
        ({"end": "2026-11-15T04:00Z"}, "start time is missing"),
        ({"start": "soon", "end": "2026-11-15T04:00Z"}, "not an ISO 8601"),
        ({"start": "2026-11-15T04:00Z", "end": "2026-11-15T04:00Z"}, "end after it starts"),
        ({"start": "2026-11-15T05:00Z", "end": "2026-11-15T04:00Z"}, "end after it starts"),
        (
            {"start": "2026-11-15T02:00", "end": "2026-11-15T04:00", "timezone": "Mars/Base"},
            "Unknown time zone",
        ),
    ],
)
def test_normalize_refuses_invalid_windows(value, message):
    with pytest.raises(TimeWindowError, match=message):
        normalize_time_window(value)


def test_window_open_and_ended_bounds():
    window = TimeWindow(
        start=datetime(2026, 11, 15, 1, 0, tzinfo=UTC),
        end=datetime(2026, 11, 15, 3, 0, tzinfo=UTC),
    )

    assert not window.has_started(datetime(2026, 11, 15, 0, 59, tzinfo=UTC))
    assert window.has_started(datetime(2026, 11, 15, 1, 0, tzinfo=UTC))
    assert not window.has_ended(datetime(2026, 11, 15, 2, 59, tzinfo=UTC))
    # The end itself is outside the window.
    assert window.has_ended(datetime(2026, 11, 15, 3, 0, tzinfo=UTC))


def test_normalize_refuses_a_time_the_clocks_skip():
    # Prague moves from 02:00 to 03:00 on 28 March 2027: 02:30 never happens.
    with pytest.raises(TimeWindowError, match="does not exist"):
        normalize_time_window(
            {"start": "2027-03-28T02:30", "end": "2027-03-28T04:00", "timezone": "Europe/Prague"}
        )


def test_normalize_reads_a_repeated_time_as_the_first_one():
    # Prague goes back from 03:00 to 02:00 on 31 October 2027: 02:30 happens twice.
    window = normalize_time_window(
        {"start": "2027-10-31T02:30", "end": "2027-10-31T04:00", "timezone": "Europe/Prague"}
    )

    assert window.start == datetime(2027, 10, 31, 0, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    "value",
    [
        {"start": "0001-01-01T00:00+05:00", "end": "2030-01-01T00:00Z"},
        {"start": "2030-01-01T00:00", "end": "9999-12-31T23:59", "timezone": "America/New_York"},
    ],
)
def test_normalize_refuses_dates_that_fall_off_the_calendar(value):
    with pytest.raises(TimeWindowError, match="out of range"):
        normalize_time_window(value)


def test_normalize_refuses_the_servers_local_zone():
    with pytest.raises(TimeWindowError, match="Unknown time zone"):
        normalize_time_window(
            {"start": "2030-01-01T00:00", "end": "2030-01-01T02:00", "timezone": "localtime"}
        )
