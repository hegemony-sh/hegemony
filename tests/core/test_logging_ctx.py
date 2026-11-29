# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for logging context utilities.

Tests cover:
- LogContext dataclass
- bind_log_context sync and async context managers
- current_log_context function
- Context variable isolation
"""

import asyncio

import pytest

from packages.core.logging_ctx import (
    LogContext,
    bind_log_context,
    current_log_context,
    device_id_var,
    run_id_var,
    step_id_var,
    step_run_id_var,
)

# ==============================================================================
# LogContext Tests
# ==============================================================================


class TestLogContext:
    """Tests for LogContext dataclass."""

    def test_default_values(self):
        """Test LogContext has None defaults."""
        ctx = LogContext()

        assert ctx.run_id is None
        assert ctx.step_id is None
        assert ctx.step_run_id is None
        assert ctx.device_id is None

    def test_with_all_values(self):
        """Test LogContext with all values set."""
        ctx = LogContext(
            run_id="run-123",
            step_id="step-456",
            step_run_id="sr-789",
            device_id="device-abc",
        )

        assert ctx.run_id == "run-123"
        assert ctx.step_id == "step-456"
        assert ctx.step_run_id == "sr-789"
        assert ctx.device_id == "device-abc"

    def test_immutable(self):
        """Test LogContext is frozen (immutable)."""
        ctx = LogContext(run_id="test")

        with pytest.raises(AttributeError):
            ctx.run_id = "modified"  # type: ignore


# ==============================================================================
# bind_log_context Sync Tests
# ==============================================================================


class TestBindLogContextSync:
    """Tests for bind_log_context as sync context manager."""

    @pytest.fixture(autouse=True)
    def reset_context_vars(self):
        """Reset context variables before each test."""
        # Save current tokens
        tokens = []
        for var in [run_id_var, step_id_var, step_run_id_var, device_id_var]:
            tokens.append((var, var.set(None)))

        yield

        # Reset after test
        for var, token in tokens:
            var.reset(token)

    def test_bind_single_variable(self):
        """Test binding a single context variable."""
        assert current_log_context().run_id is None

        with bind_log_context(run_id="test-run"):
            ctx = current_log_context()
            assert ctx.run_id == "test-run"
            assert ctx.step_id is None

        # After exit, should be reset
        assert current_log_context().run_id is None

    def test_bind_multiple_variables(self):
        """Test binding multiple context variables."""
        with bind_log_context(
            run_id="run-1",
            step_id="step-2",
            step_run_id="sr-3",
            device_id="dev-4",
        ):
            ctx = current_log_context()
            assert ctx.run_id == "run-1"
            assert ctx.step_id == "step-2"
            assert ctx.step_run_id == "sr-3"
            assert ctx.device_id == "dev-4"

        ctx = current_log_context()
        assert ctx.run_id is None
        assert ctx.step_id is None

    def test_nested_binding(self):
        """Test nested context bindings."""
        with bind_log_context(run_id="outer-run"):
            assert current_log_context().run_id == "outer-run"

            with bind_log_context(run_id="inner-run", step_id="inner-step"):
                ctx = current_log_context()
                assert ctx.run_id == "inner-run"
                assert ctx.step_id == "inner-step"

            # Back to outer context
            ctx = current_log_context()
            assert ctx.run_id == "outer-run"
            assert ctx.step_id is None

        assert current_log_context().run_id is None

    def test_partial_binding_preserves_others(self):
        """Test that partial binding doesn't affect unset variables."""
        with bind_log_context(run_id="run-1"), bind_log_context(step_id="step-2"):
            ctx = current_log_context()
            # run_id should still be from outer context
            assert ctx.run_id == "run-1"
            assert ctx.step_id == "step-2"

    def test_context_restored_on_exception(self):
        """Test context is restored even if exception occurs."""
        try:
            with bind_log_context(run_id="test-run"):
                assert current_log_context().run_id == "test-run"
                raise ValueError("test error")
        except ValueError:
            pass

        assert current_log_context().run_id is None

    def test_returns_self(self):
        """Test context manager returns itself."""
        cm = bind_log_context(run_id="test")
        with cm as result:
            assert result is cm


# ==============================================================================
# bind_log_context Async Tests
# ==============================================================================


class TestBindLogContextAsync:
    """Tests for bind_log_context as async context manager."""

    @pytest.fixture(autouse=True)
    def reset_context_vars(self):
        """Reset context variables before each test."""
        tokens = []
        for var in [run_id_var, step_id_var, step_run_id_var, device_id_var]:
            tokens.append((var, var.set(None)))
        yield
        for var, token in tokens:
            var.reset(token)

    @pytest.mark.asyncio
    async def test_async_bind_single_variable(self):
        """Test async binding of a single context variable."""
        assert current_log_context().run_id is None

        async with bind_log_context(run_id="async-run"):
            ctx = current_log_context()
            assert ctx.run_id == "async-run"

        assert current_log_context().run_id is None

    @pytest.mark.asyncio
    async def test_async_bind_multiple_variables(self):
        """Test async binding of multiple context variables."""
        async with bind_log_context(
            run_id="run-async",
            step_id="step-async",
            device_id="dev-async",
        ):
            ctx = current_log_context()
            assert ctx.run_id == "run-async"
            assert ctx.step_id == "step-async"
            assert ctx.device_id == "dev-async"

    @pytest.mark.asyncio
    async def test_async_nested_binding(self):
        """Test nested async context bindings."""
        async with bind_log_context(run_id="outer"):
            assert current_log_context().run_id == "outer"

            async with bind_log_context(run_id="inner"):
                assert current_log_context().run_id == "inner"

            assert current_log_context().run_id == "outer"

    @pytest.mark.asyncio
    async def test_async_context_restored_on_exception(self):
        """Test context is restored on async exception."""
        try:
            async with bind_log_context(run_id="async-test"):
                assert current_log_context().run_id == "async-test"
                raise ValueError("async error")
        except ValueError:
            pass

        assert current_log_context().run_id is None

    @pytest.mark.asyncio
    async def test_context_isolation_between_tasks(self):
        """Test that context is isolated between concurrent tasks."""
        results = []

        async def task_with_context(run_id: str, delay: float):
            async with bind_log_context(run_id=run_id):
                await asyncio.sleep(delay)
                results.append(current_log_context().run_id)
                await asyncio.sleep(delay)
                results.append(current_log_context().run_id)

        # Run two tasks concurrently with overlapping execution
        await asyncio.gather(
            task_with_context("task-1", 0.01),
            task_with_context("task-2", 0.01),
        )

        # Each task should maintain its own context
        assert results.count("task-1") == 2
        assert results.count("task-2") == 2


# ==============================================================================
# current_log_context Tests
# ==============================================================================


class TestCurrentLogContext:
    """Tests for current_log_context function."""

    @pytest.fixture(autouse=True)
    def reset_context_vars(self):
        """Reset context variables before each test."""
        tokens = []
        for var in [run_id_var, step_id_var, step_run_id_var, device_id_var]:
            tokens.append((var, var.set(None)))
        yield
        for var, token in tokens:
            var.reset(token)

    def test_returns_empty_context_by_default(self):
        """Test that current_log_context returns empty context by default."""
        ctx = current_log_context()

        assert isinstance(ctx, LogContext)
        assert ctx.run_id is None
        assert ctx.step_id is None
        assert ctx.step_run_id is None
        assert ctx.device_id is None

    def test_returns_snapshot(self):
        """Test that current_log_context returns a snapshot."""
        with bind_log_context(run_id="snapshot-test"):
            ctx1 = current_log_context()

        ctx2 = current_log_context()

        # ctx1 should have captured the value at time of call
        assert ctx1.run_id == "snapshot-test"
        # ctx2 should reflect current (reset) state
        assert ctx2.run_id is None

    def test_reads_all_context_vars(self):
        """Test that current_log_context reads all context variables."""
        run_id_var.set("run-val")
        step_id_var.set("step-val")
        step_run_id_var.set("sr-val")
        device_id_var.set("dev-val")

        ctx = current_log_context()

        assert ctx.run_id == "run-val"
        assert ctx.step_id == "step-val"
        assert ctx.step_run_id == "sr-val"
        assert ctx.device_id == "dev-val"
