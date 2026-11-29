# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for schedule helpers."""

from datetime import UTC, datetime, timedelta

import pytest

from apps.api.services.schedules import compute_next_run_at, validate_cron
from packages.core import ScheduleType


def test_compute_next_run_one_time_future():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    run_at = now + timedelta(hours=2)
    next_run = compute_next_run_at(
        ScheduleType.ONE_TIME,
        run_at=run_at,
        cron_expression=None,
        interval_seconds=None,
        base_time=now,
    )
    assert next_run == run_at


def test_compute_next_run_interval():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    next_run = compute_next_run_at(
        ScheduleType.RECURRING,
        run_at=None,
        cron_expression=None,
        interval_seconds=300,
        base_time=now,
    )
    assert next_run == now + timedelta(seconds=300)


def test_compute_next_run_interval_anchored():
    """Interval schedules anchor to last_run_at to prevent drift."""
    now = datetime(2026, 1, 1, 0, 4, 0, tzinfo=UTC)
    last_run = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    next_run = compute_next_run_at(
        ScheduleType.RECURRING,
        run_at=None,
        cron_expression=None,
        interval_seconds=300,
        base_time=now,
        last_run_at=last_run,
    )
    # Should be anchored to last_run + interval (00:05:00), not now + interval
    assert next_run == last_run + timedelta(seconds=300)


# ==============================================================================
# validate_cron tests
# ==============================================================================


class TestValidateCron:
    """Tests for cron expression validation."""

    def test_valid_5_field_expression(self):
        """Standard 5-field cron expressions are valid."""
        result = validate_cron("0 9 * * 1-5")
        assert result.is_valid is True
        assert result.normalized_expression == "0 9 * * 1-5"
        assert result.explain == "At 09:00 on Monday through Friday"
        assert result.error is None
        assert len(result.next_occurrences_utc) == 5

    def test_valid_every_hour(self):
        """Every hour expression is valid."""
        result = validate_cron("0 * * * *")
        assert result.is_valid is True
        assert result.explain is not None
        assert "every hour" in result.explain.lower()

    @pytest.mark.parametrize(
        "shortcut,expected_normalized",
        [
            ("@yearly", "0 0 1 1 *"),
            ("@annually", "0 0 1 1 *"),
            ("@monthly", "0 0 1 * *"),
            ("@weekly", "0 0 * * 0"),
            ("@daily", "0 0 * * *"),
            ("@midnight", "0 0 * * *"),
            ("@hourly", "0 * * * *"),
        ],
    )
    def test_valid_shortcuts(self, shortcut: str, expected_normalized: str):
        """Extended notation shortcuts are expanded and valid."""
        result = validate_cron(shortcut)
        assert result.is_valid is True
        assert result.normalized_expression == expected_normalized
        assert result.error is None

    def test_reboot_rejected(self):
        """@reboot shortcut is not supported for scheduled jobs."""
        result = validate_cron("@reboot")
        assert result.is_valid is False
        assert result.error == "'@reboot' is not supported for scheduled jobs"
        assert result.normalized_expression is None

    def test_reboot_case_insensitive(self):
        """@reboot rejection is case-insensitive."""
        result = validate_cron("@REBOOT")
        assert result.is_valid is False
        assert result.error is not None
        assert "@reboot" in result.error

    def test_reboot_mixed_case(self):
        """@Reboot mixed case is also rejected (n5)."""
        result = validate_cron("@Reboot")
        assert result.is_valid is False
        assert result.error is not None
        assert "@reboot" in result.error

    def test_6_field_rejected(self):
        """6-field cron expressions (with seconds) are not supported."""
        result = validate_cron("*/10 * * * * *")
        assert result.is_valid is False
        assert result.error is not None
        assert "Second-level precision not supported" in result.error

    def test_6_field_with_seconds_rejected(self):
        """Another 6-field expression with seconds is rejected."""
        result = validate_cron("30 0 9 * * 1-5")
        assert result.is_valid is False
        assert result.error is not None
        assert "5 fields" in result.error

    def test_invalid_expression(self):
        """Invalid cron expression returns error."""
        result = validate_cron("not a cron")
        assert result.is_valid is False
        assert result.error is not None

    def test_too_few_fields(self):
        """Too few fields are rejected."""
        result = validate_cron("* * *")
        assert result.is_valid is False

    def test_whitespace_handling(self):
        """Leading/trailing whitespace is handled."""
        result = validate_cron("  0 * * * *  ")
        assert result.is_valid is True
        assert result.normalized_expression == "0 * * * *"

    def test_custom_count(self):
        """Custom occurrence count is respected."""
        result = validate_cron("0 * * * *", count=3)
        assert result.is_valid is True
        assert len(result.next_occurrences_utc) == 3

    def test_question_mark_rejected(self):
        """? character is not supported (cronstrue accepts but cronsim does not)."""
        result = validate_cron("0 0 1 * ?")
        assert result.is_valid is False
        assert result.error is not None
        assert "'?' is not supported" in result.error

    def test_question_mark_in_day_rejected(self):
        """? in day-of-month field is rejected."""
        result = validate_cron("0 0 ? * 1")
        assert result.is_valid is False
        assert result.error is not None
        assert "'?' is not supported" in result.error
