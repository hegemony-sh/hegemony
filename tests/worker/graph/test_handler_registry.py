# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for handler_registry module.

Tests cover:
- HandlerResult dataclass
- HandlerContext and its methods
- HandlerRegistry registration and lookup
- Handler validation
"""

from typing import Any

import pytest

from apps.worker.handler_registry import (
    BaseHandler,
    HandlerContext,
    HandlerRegistry,
    HandlerResult,
    handler_registry,
    register_handler,
)
from packages.core.enums import StepKind
from tests.conftest import make_handler_context


class TestHandlerResult:
    """Tests for HandlerResult dataclass."""

    def test_default_values(self) -> None:
        """Verify default values are set correctly."""
        result = HandlerResult(success=True)
        assert result.success is True
        assert result.summary == ""
        assert result.metrics == {}
        assert result.evidence == []
        assert result.error is None

    def test_with_all_fields(self) -> None:
        """Verify all fields can be set."""
        result = HandlerResult(
            success=False,
            summary="Test failed",
            metrics={"duration_ms": 100},
            evidence=[{"type": "log", "data": "error details"}],
            error="Connection timeout",
        )
        assert result.success is False
        assert result.summary == "Test failed"
        assert result.metrics == {"duration_ms": 100}
        assert result.evidence == [{"type": "log", "data": "error details"}]
        assert result.error == "Connection timeout"


class TestHandlerContext:
    """Tests for HandlerContext."""

    def test_default_values(self) -> None:
        """Verify default values are set correctly."""
        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
        )
        assert ctx.run_id == "run-123"
        assert ctx.step_run_id == "sr-456"
        assert ctx.step_id == "step-789"
        # Both are ordinary keys of this map, which holds exactly them. That
        # HandlerContext declares no phase or kind field of its own is asserted
        # in tests/worker/test_handler_context_tags.py.
        assert ctx.tags == {"phase": "PREPARE", "kind": "CHECK"}
        assert ctx.flow_name == ""
        assert ctx.run_name == ""
        assert ctx.target_devices_by_role == {}
        assert ctx.target_roles == []
        assert ctx.target_selectors == []
        assert ctx.config == {}
        assert ctx.params == {}
        assert ctx.timeout_seconds == 300

    def test_get_target_devices_empty_roles(self) -> None:
        """Verify get_target_devices returns empty list when no roles."""
        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
            target_roles=[],
            target_devices_by_role={"primary": [{"id": "dev1"}]},
        )
        devices = ctx.get_target_devices()
        assert devices == []

    def test_get_target_devices_single_role(self) -> None:
        """Verify get_target_devices returns devices for specified role."""
        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
            target_roles=["primary"],
            target_devices_by_role={
                "primary": [{"id": "dev1", "hostname": "router1"}],
                "secondary": [{"id": "dev2", "hostname": "router2"}],
            },
        )
        devices = ctx.get_target_devices()
        assert len(devices) == 1
        assert devices[0]["id"] == "dev1"

    def test_get_target_devices_multiple_roles(self) -> None:
        """Verify get_target_devices returns devices from multiple roles."""
        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
            target_roles=["primary", "secondary"],
            target_devices_by_role={
                "primary": [{"id": "dev1"}],
                "secondary": [{"id": "dev2"}, {"id": "dev3"}],
            },
        )
        devices = ctx.get_target_devices()
        assert len(devices) == 3
        device_ids = [d["id"] for d in devices]
        assert "dev1" in device_ids
        assert "dev2" in device_ids
        assert "dev3" in device_ids

    def test_get_target_devices_deduplicates_across_roles(self) -> None:
        """Verify devices present in multiple roles are returned once."""
        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
            target_roles=["primary", "secondary"],
            target_devices_by_role={
                "primary": [{"id": "dev1", "hostname": "router1"}],
                "secondary": [
                    {"id": "dev1", "hostname": "router1"},
                    {"id": "dev2", "hostname": "router2"},
                ],
            },
        )

        assert [device["id"] for device in ctx.get_target_devices()] == ["dev1", "dev2"]

    def test_get_target_devices_missing_role(self) -> None:
        """Verify get_target_devices handles missing roles gracefully."""
        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
            target_roles=["nonexistent"],
            target_devices_by_role={"primary": [{"id": "dev1"}]},
        )
        devices = ctx.get_target_devices()
        assert devices == []

    def test_get_target_ips_returns_step_scoped_ips(self) -> None:
        """Verify get_target_ips uses API-resolved step_target_ips."""
        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
            step_target_ips=["192.0.2.10", "2001:db8::1"],
        )

        assert ctx.get_target_ips() == ["192.0.2.10", "2001:db8::1"]

    def test_get_target_ips_no_selector_fallback(self) -> None:
        """Verify target_selectors are ignored when step_target_ips is empty."""
        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
            target_selectors=[{"type": "ip", "addresses": ["192.0.2.10"]}],
            step_target_ips=[],
        )

        assert ctx.get_target_ips() == []

    async def test_emit_progress_without_callback(self) -> None:
        """Verify emit_progress returns False when no callback set."""
        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
        )
        result = await ctx.emit_progress("Test message")
        assert result is False

    async def test_emit_progress_with_callback(self) -> None:
        """Verify emit_progress calls callback and returns result."""
        captured_calls: list[tuple[str, str | None, dict[str, Any] | None]] = []

        async def mock_emit(
            message: str, device_id: str | None, attrs: dict[str, Any] | None
        ) -> bool:
            captured_calls.append((message, device_id, attrs))
            return True

        ctx = make_handler_context(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="sr-456",
            step_id="step-789",
            phase="PREPARE",
            kind="CHECK",
            _emit_progress=mock_emit,
        )

        result = await ctx.emit_progress("Installing...", "dev1", {"progress_pct": 50})

        assert result is True
        assert len(captured_calls) == 1
        assert captured_calls[0] == ("Installing...", "dev1", {"progress_pct": 50})


class TestBaseHandler:
    """Tests for BaseHandler abstract class."""

    def test_validate_config_default(self) -> None:
        """Verify default validate_config returns empty list."""

        class TestHandler(BaseHandler):
            handler_id = "test.handler"
            supported_kinds = [StepKind.CHECK]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        handler = TestHandler()
        errors = handler.validate_config({"some": "config"})
        assert errors == []


class TestHandlerRegistry:
    """Tests for HandlerRegistry."""

    def test_register_and_get(self) -> None:
        """Verify handler can be registered and retrieved."""
        registry = HandlerRegistry()

        class TestHandler(BaseHandler):
            handler_id = "test.register"
            supported_kinds = [StepKind.CHECK]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        registry.register(TestHandler)

        handler_class = registry.get("test.register")
        assert handler_class is TestHandler

    def test_get_nonexistent(self) -> None:
        """Verify get returns None for unknown handler."""
        registry = HandlerRegistry()
        handler = registry.get("nonexistent.handler")
        assert handler is None

    def test_get_instance(self) -> None:
        """Verify get_instance returns handler instance."""
        registry = HandlerRegistry()

        class TestHandler(BaseHandler):
            handler_id = "test.instance"
            supported_kinds = [StepKind.CHECK]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        registry.register(TestHandler)

        instance = registry.get_instance("test.instance")
        assert instance is not None
        assert isinstance(instance, TestHandler)

    def test_get_instance_nonexistent(self) -> None:
        """Verify get_instance returns None for unknown handler."""
        registry = HandlerRegistry()
        instance = registry.get_instance("nonexistent.handler")
        assert instance is None

    def test_register_without_id_raises(self) -> None:
        """Verify registration fails without handler_id."""
        registry = HandlerRegistry()

        class NoIdHandler(BaseHandler):
            handler_id = ""
            supported_kinds = [StepKind.CHECK]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        with pytest.raises(ValueError, match="has no handler_id"):
            registry.register(NoIdHandler)

    def test_register_duplicate_raises(self) -> None:
        """Verify registration fails for duplicate handler_id."""
        registry = HandlerRegistry()

        class Handler1(BaseHandler):
            handler_id = "test.duplicate"
            supported_kinds = [StepKind.CHECK]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        class Handler2(BaseHandler):
            handler_id = "test.duplicate"
            supported_kinds = [StepKind.ACTION]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        registry.register(Handler1)

        with pytest.raises(ValueError, match="already registered"):
            registry.register(Handler2)

    def test_list_handlers(self) -> None:
        """Verify list_handlers returns all registered IDs."""
        registry = HandlerRegistry()

        class Handler1(BaseHandler):
            handler_id = "test.list1"
            supported_kinds = [StepKind.CHECK]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        class Handler2(BaseHandler):
            handler_id = "test.list2"
            supported_kinds = [StepKind.ACTION]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        registry.register(Handler1)
        registry.register(Handler2)

        handlers = registry.list_handlers()
        assert "test.list1" in handlers
        assert "test.list2" in handlers
        assert len(handlers) == 2

    def test_list_handlers_by_kind(self) -> None:
        """Verify list_handlers_by_kind filters by step kind."""
        registry = HandlerRegistry()

        class CheckHandler(BaseHandler):
            handler_id = "test.check"
            supported_kinds = [StepKind.CHECK]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        class ActionHandler(BaseHandler):
            handler_id = "test.action"
            supported_kinds = [StepKind.ACTION]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        class MultiHandler(BaseHandler):
            handler_id = "test.multi"
            supported_kinds = [StepKind.CHECK, StepKind.ACTION]

            async def execute(self, ctx: HandlerContext) -> HandlerResult:
                return HandlerResult(success=True)

        registry.register(CheckHandler)
        registry.register(ActionHandler)
        registry.register(MultiHandler)

        check_handlers = registry.list_handlers_by_kind(StepKind.CHECK)
        assert "test.check" in check_handlers
        assert "test.multi" in check_handlers
        assert "test.action" not in check_handlers
        assert len(check_handlers) == 2

        action_handlers = registry.list_handlers_by_kind(StepKind.ACTION)
        assert "test.action" in action_handlers
        assert "test.multi" in action_handlers
        assert "test.check" not in action_handlers
        assert len(action_handlers) == 2

    def test_plugin_wheel_handlers_register_on_lookup(self) -> None:
        """Plugin-wheel handlers should be present in the shared registry."""
        registered = handler_registry.list_handlers()

        assert "netcli.collect_evidence" in registered
        assert "probe.wait_reachable" in registered
        assert "netcli.execute" in registered


class TestRegisterHandlerDecorator:
    """Tests for register_handler decorator."""

    def test_decorator_registers_handler(self) -> None:
        """Verify decorator registers handler and returns class."""
        try:

            @register_handler
            class DecoratorHandler(BaseHandler):
                handler_id = "test.decorator"
                supported_kinds = [StepKind.CHECK]

                async def execute(self, ctx: HandlerContext) -> HandlerResult:
                    return HandlerResult(success=True)

            # Verify handler is registered
            assert handler_registry.get("test.decorator") is DecoratorHandler

            # Verify decorator returns the class unchanged
            assert DecoratorHandler.handler_id == "test.decorator"

        finally:
            # handler_registry is a view over the canonical core registry, so
            # removing the entry there is the whole cleanup.
            from packages.core.step_handlers import registry as step_handler_registry

            step_handler_registry._HANDLER_TYPES.pop("test.decorator", None)
