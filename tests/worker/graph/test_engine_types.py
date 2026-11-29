# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for graph engine type definitions.

Tests cover:
- EngineContext dataclass
"""

import pytest

from apps.worker.flow_graph_runtime import DEFAULT_MAX_PARALLELISM
from apps.worker.graph_engine.types import EngineContext

# ==============================================================================
# EngineContext Tests
# ==============================================================================


class TestEngineContext:
    """Tests for EngineContext dataclass."""

    def test_minimal_context(self):
        """Test minimal context with required fields only."""
        ctx = EngineContext(
            run_id="run-123",
            flow_name="upgrade-flow",
        )

        assert ctx.run_id == "run-123"
        assert ctx.flow_name == "upgrade-flow"
        assert ctx.run_name == ""
        assert ctx.target_devices_by_role == {}
        assert ctx.params == {}

    def test_full_context(self):
        """Test context with all fields."""
        ctx = EngineContext(
            run_id="run-456",
            flow_name="backup-flow",
            run_name="Backup Run #1",
            target_devices_by_role={
                "primary": [{"id": "device-1", "name": "router-1"}],
                "secondary": [{"id": "device-2", "name": "router-2"}],
            },
            params={"timeout": 300, "retry": True},
            resolved_inputs={"version": "17.12.02"},
            step_targets_resolved={"step-1": {"ips": ["10.0.0.1"]}},
            max_total_node_executions=500,
            # Deliberately not the default (20), so the assertion below proves
            # the kwarg is honoured rather than matching the default by luck.
            max_parallelism=7,
        )

        assert ctx.run_name == "Backup Run #1"
        assert len(ctx.target_devices_by_role) == 2
        assert ctx.params["timeout"] == 300
        assert ctx.max_parallelism == 7

    def test_context_is_frozen(self):
        """Test that context is immutable (frozen)."""
        ctx = EngineContext(run_id="run-123", flow_name="test-flow")

        with pytest.raises(AttributeError):  # dataclass frozen=True raises AttributeError
            ctx.run_id = "new-id"  # type: ignore

    def test_default_limits(self):
        """Test default execution limits."""
        ctx = EngineContext(run_id="run-123", flow_name="test-flow")

        assert ctx.max_total_node_executions == 200
        assert ctx.max_parallelism == DEFAULT_MAX_PARALLELISM

    def test_context_with_empty_roles(self):
        """Test context with empty roles dict."""
        ctx = EngineContext(
            run_id="run-123",
            flow_name="test-flow",
            target_devices_by_role={},
        )

        assert ctx.target_devices_by_role == {}

    def test_context_with_multiple_devices_per_role(self):
        """Test context with multiple devices per role."""
        ctx = EngineContext(
            run_id="run-123",
            flow_name="test-flow",
            target_devices_by_role={
                "access_switches": [
                    {"id": "sw-1", "name": "access-sw-1"},
                    {"id": "sw-2", "name": "access-sw-2"},
                    {"id": "sw-3", "name": "access-sw-3"},
                ],
            },
        )

        assert len(ctx.target_devices_by_role["access_switches"]) == 3

    def test_context_with_complex_params(self):
        """Test context with complex nested params."""
        ctx = EngineContext(
            run_id="run-123",
            flow_name="test-flow",
            params={
                "upgrade": {
                    "target_version": "17.12.02",
                    "image_file_id": "file-uuid",
                },
                "options": ["force", "no-backup"],
            },
        )

        assert ctx.params["upgrade"]["target_version"] == "17.12.02"
        assert len(ctx.params["options"]) == 2

    def test_context_resolved_inputs(self):
        """Test context with resolved inputs for templating."""
        ctx = EngineContext(
            run_id="run-123",
            flow_name="test-flow",
            resolved_inputs={
                "target_version": "17.12.02",
                "force_upgrade": True,
                "max_concurrent": 5,
            },
        )

        assert ctx.resolved_inputs["target_version"] == "17.12.02"
        assert ctx.resolved_inputs["force_upgrade"] is True
