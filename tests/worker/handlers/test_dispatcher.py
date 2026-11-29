# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for notification dispatcher dataclasses.

Tests cover:
- DispatchResult dataclass
- DispatchFailure dataclass
"""

from apps.worker.notifications.dispatcher import DispatchFailure, DispatchResult

# ==============================================================================
# DispatchFailure Tests
# ==============================================================================


class TestDispatchFailure:
    """Tests for DispatchFailure dataclass."""

    def test_create_failure(self):
        """Test creating a dispatch failure."""
        failure = DispatchFailure(
            destination_id="dest-123",
            destination_name="Slack Alert",
            error="Connection refused",
        )

        assert failure.destination_id == "dest-123"
        assert failure.destination_name == "Slack Alert"
        assert failure.error == "Connection refused"

    def test_failure_with_long_error(self):
        """Test failure with long error message."""
        error_msg = "Error: " + "x" * 1000
        failure = DispatchFailure(
            destination_id="dest-456",
            destination_name="Email",
            error=error_msg,
        )

        assert len(failure.error) == 1007  # "Error: " + 1000 x's


# ==============================================================================
# DispatchResult Tests
# ==============================================================================


class TestDispatchResult:
    """Tests for DispatchResult dataclass."""

    def test_default_result(self):
        """Test default dispatch result."""
        result = DispatchResult()

        assert result.sent == 0
        assert result.failed == 0
        assert result.failures == []

    def test_successful_dispatch(self):
        """Test successful dispatch result."""
        result = DispatchResult(sent=5, failed=0)

        assert result.sent == 5
        assert result.failed == 0

    def test_partial_failure(self):
        """Test partial failure result."""
        failures = [
            DispatchFailure(
                destination_id="dest-1",
                destination_name="Slack",
                error="Timeout",
            ),
            DispatchFailure(
                destination_id="dest-2",
                destination_name="Email",
                error="SMTP error",
            ),
        ]

        result = DispatchResult(sent=3, failed=2, failures=failures)

        assert result.sent == 3
        assert result.failed == 2
        assert len(result.failures) == 2
        assert result.failures[0].destination_name == "Slack"

    def test_all_failed(self):
        """Test all-failed result."""
        failures = [
            DispatchFailure(
                destination_id="dest-1",
                destination_name="Webhook",
                error="Service unavailable",
            ),
        ]

        result = DispatchResult(sent=0, failed=1, failures=failures)

        assert result.sent == 0
        assert result.failed == 1

    def test_result_totals(self):
        """Test result totals calculation."""
        result = DispatchResult(sent=10, failed=2)

        total = result.sent + result.failed
        assert total == 12
