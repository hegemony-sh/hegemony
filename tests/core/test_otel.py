# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for OpenTelemetry tracing utilities.

Tests cover:
- get_tracer function
- add_context_to_span function
"""

from unittest.mock import MagicMock

from packages.core.logging_ctx import bind_log_context
from packages.core.otel import add_context_to_span, get_tracer

# ==============================================================================
# get_tracer Tests
# ==============================================================================


class TestGetTracer:
    """Tests for get_tracer function."""

    def test_returns_tracer(self):
        """Test that get_tracer returns a tracer instance."""
        tracer = get_tracer("test-module")

        # Should return a Tracer (could be NoOpTracer if not configured)
        assert tracer is not None

    def test_different_names_return_tracers(self):
        """Test that different names return tracers."""
        tracer1 = get_tracer("module-a")
        tracer2 = get_tracer("module-b")

        # Both should be valid tracers
        assert tracer1 is not None
        assert tracer2 is not None


# ==============================================================================
# add_context_to_span Tests
# ==============================================================================


class TestAddContextToSpan:
    """Tests for add_context_to_span function."""

    def test_no_context_no_attributes(self):
        """Test that no attributes are set when context is empty."""
        mock_span = MagicMock()

        add_context_to_span(mock_span)

        # Should not have set any attributes
        mock_span.set_attribute.assert_not_called()

    def test_adds_run_id(self):
        """Test that run_id is added to span."""
        mock_span = MagicMock()

        with bind_log_context(run_id="run-123"):
            add_context_to_span(mock_span)

        mock_span.set_attribute.assert_any_call("hegemony.run_id", "run-123")

    def test_adds_step_id(self):
        """Test that step_id is added to span."""
        mock_span = MagicMock()

        with bind_log_context(step_id="step-456"):
            add_context_to_span(mock_span)

        mock_span.set_attribute.assert_any_call("hegemony.step_id", "step-456")

    def test_adds_step_run_id(self):
        """Test that step_run_id is added to span."""
        mock_span = MagicMock()

        with bind_log_context(step_run_id="sr-789"):
            add_context_to_span(mock_span)

        mock_span.set_attribute.assert_any_call("hegemony.step_run_id", "sr-789")

    def test_adds_device_id(self):
        """Test that device_id is added to span."""
        mock_span = MagicMock()

        with bind_log_context(device_id="device-abc"):
            add_context_to_span(mock_span)

        mock_span.set_attribute.assert_any_call("hegemony.device_id", "device-abc")

    def test_adds_all_context(self):
        """Test that all context values are added to span."""
        mock_span = MagicMock()

        with bind_log_context(
            run_id="run-1",
            step_id="step-2",
            step_run_id="sr-3",
            device_id="dev-4",
        ):
            add_context_to_span(mock_span)

        assert mock_span.set_attribute.call_count == 4
        mock_span.set_attribute.assert_any_call("hegemony.run_id", "run-1")
        mock_span.set_attribute.assert_any_call("hegemony.step_id", "step-2")
        mock_span.set_attribute.assert_any_call("hegemony.step_run_id", "sr-3")
        mock_span.set_attribute.assert_any_call("hegemony.device_id", "dev-4")

    def test_partial_context(self):
        """Test that only set values are added to span."""
        mock_span = MagicMock()

        with bind_log_context(run_id="run-only", device_id="dev-only"):
            add_context_to_span(mock_span)

        # Should only have 2 calls
        assert mock_span.set_attribute.call_count == 2
        mock_span.set_attribute.assert_any_call("hegemony.run_id", "run-only")
        mock_span.set_attribute.assert_any_call("hegemony.device_id", "dev-only")
