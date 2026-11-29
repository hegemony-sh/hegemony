# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Additional API coverage tests.

This file adds tests to boost overall coverage for:
- API utils (worker-to-API communication)
- Main app endpoints (health, readiness)
- Execute step activity
- Monitor activities
- Target resolver async functions
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if TYPE_CHECKING:
    pass

# ==============================================================================
# API Utils Tests
# ==============================================================================


class TestGetInternalHeaders:
    """Tests for get_internal_headers function."""

    def test_returns_empty_when_auth_is_off(self, monkeypatch):
        """No token (authentication off): no header."""
        from apps.worker import api_utils

        monkeypatch.setattr(api_utils, "service_token", lambda: None)

        assert api_utils.get_internal_headers() == {}

    def test_returns_bearer_header_with_the_service_token(self, monkeypatch):
        """The service's Keycloak token goes in Authorization: Bearer."""
        from apps.worker import api_utils

        monkeypatch.setattr(api_utils, "service_token", lambda: "service-token-123")

        assert api_utils.get_internal_headers() == {"Authorization": "Bearer service-token-123"}


# ==============================================================================
# Execute Step Tests
# ==============================================================================


class TestExecuteStepActivity:
    """Tests for execute_step activity function."""

    @pytest.mark.asyncio
    async def test_unknown_handler_returns_failure(self):
        """Test that unknown handler returns failure output."""
        from apps.worker.flow_activities import StepInput, execute_step

        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="step-001",
            name="Test Step",
            tags={"phase": "PREPARE", "kind": "CHECK"},
            handler="nonexistent.handler.that.does.not.exist",
            config={},
            params={},
            timeout_seconds=60,
            target_devices_by_role={},
        )

        # Execute without mocking - handler won't be found
        with patch("apps.worker.flow_activities.activity"):
            result = await execute_step(step_input)

        assert result.success is False
        assert "Unknown handler" in result.summary
        assert result.error is not None
        assert "not found in registry" in result.error

    @pytest.mark.asyncio
    async def test_handler_execution_with_mock_handler(self):
        """Test step execution with a mocked handler."""
        from apps.worker.flow_activities import StepInput, execute_step
        from apps.worker.handler_registry import HandlerResult

        # Create a mock handler
        mock_handler = MagicMock()
        mock_handler.execute = AsyncMock(
            return_value=HandlerResult(
                success=True,
                summary="Test completed successfully",
                metrics={"duration": 1.5},
                evidence=[],
            )
        )

        with patch("apps.worker.flow_activities.activity"):
            with patch(
                "apps.worker.flow_activities.step_handler_registry.build_handler",
                return_value=mock_handler,
            ):
                step_input = StepInput(
                    run_id="run-123",
                    flow_id="flow-123",
                    step_run_id="step-run-456",
                    step_id="step-001",
                    name="Test Step",
                    tags={"phase": "PREPARE", "kind": "CHECK"},
                    handler="test.mock.handler",
                    config={},
                    params={"test_param": "value"},
                    timeout_seconds=60,
                    target_devices_by_role={"primary": [{"id": "dev-1", "hostname": "router1"}]},
                    target_roles=["primary"],
                )

                result = await execute_step(step_input)

        assert result.success is True
        assert result.summary == "Test completed successfully"
        assert result.evidence_count == 0
        assert result.metrics == {"duration": 1.5}

    @pytest.mark.asyncio
    async def test_handler_execution_with_evidence(self):
        """Test step execution with evidence artifacts."""
        from apps.worker.flow_activities import StepInput, execute_step
        from apps.worker.handler_registry import HandlerResult

        # Create a mock handler that returns evidence
        mock_handler = MagicMock()
        mock_handler.execute = AsyncMock(
            return_value=HandlerResult(
                success=True,
                summary="Check completed with evidence",
                metrics={},
                evidence=[
                    {"kind": "cli_output", "name": "show_version", "content_text": "IOS-XE 17.6.1"},
                    {"kind": "cli_output", "name": "show_inventory", "content_text": "PID: C9300"},
                ],
            )
        )

        # Mock HTTP client for _save_artifact
        mock_response = MagicMock()
        mock_response.status_code = 201

        mock_http_client = AsyncMock()
        mock_http_client.post.return_value = mock_response
        mock_http_client.__aenter__.return_value = mock_http_client
        mock_http_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities.activity"):
            with patch(
                "apps.worker.flow_activities.step_handler_registry.build_handler",
                return_value=mock_handler,
            ):
                with patch(
                    "apps.worker.flow_activities.httpx.AsyncClient",
                    return_value=mock_http_client,
                ):
                    step_input = StepInput(
                        run_id="run-123",
                        flow_id="flow-123",
                        step_run_id="step-run-456",
                        step_id="step-001",
                        name="Check Step",
                        tags={"phase": "VERIFY", "kind": "CHECK"},
                        handler="checks.version",
                        config={},
                        params={},
                        timeout_seconds=60,
                        target_devices_by_role={},
                    )

                    result = await execute_step(step_input)

        assert result.success is True
        assert result.evidence_count == 2

    @pytest.mark.asyncio
    async def test_handler_exception_returns_failure(self):
        """Test that handler exceptions are caught and returned as failures."""
        from apps.worker.flow_activities import StepInput, execute_step

        # Create a mock handler that raises an exception
        mock_handler = MagicMock()
        mock_handler.execute = AsyncMock(side_effect=RuntimeError("Handler crashed!"))

        with patch("apps.worker.flow_activities.activity"):
            with patch(
                "apps.worker.flow_activities.step_handler_registry.build_handler",
                return_value=mock_handler,
            ):
                step_input = StepInput(
                    run_id="run-123",
                    flow_id="flow-123",
                    step_run_id="step-run-456",
                    step_id="step-001",
                    name="Test Step",
                    tags={"phase": "PREPARE", "kind": "CHECK"},
                    handler="test.failing.handler",
                    config={},
                    params={},
                    timeout_seconds=60,
                    target_devices_by_role={},
                )

                result = await execute_step(step_input)

        assert result.success is False
        assert "Handler exception" in result.summary
        assert result.error is not None
        assert "Handler crashed!" in result.error


# ==============================================================================
# Monitor Activity Tests
# ==============================================================================


#: When Temporal scheduled a mocked pause/resume activity.
_SCHEDULED_AT = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)


class TestMonitorActivities:
    """Tests for monitor-related activity functions."""

    @pytest.mark.asyncio
    async def test_stop_run_monitors(self):
        """Test stop_run_monitors activity."""
        from apps.worker.flow_activities import stop_run_monitors

        # Mock the monitor manager
        mock_manager = MagicMock()
        mock_manager.stop_all_for_run = AsyncMock(return_value=3)

        with patch("apps.worker.flow_activities.activity"):
            with patch(
                "apps.worker.monitor_handlers.get_monitor_manager",
                return_value=mock_manager,
            ):
                result = await stop_run_monitors("run-123")

        assert result == 3
        mock_manager.stop_all_for_run.assert_called_once_with("run-123")

    @pytest.mark.asyncio
    async def test_stop_monitor_by_id_found(self):
        """A history scheduled without a step run stops the node's monitors."""
        from apps.worker.flow_activities import stop_monitor_by_id

        mock_manager = MagicMock()
        mock_manager.stop_everywhere = AsyncMock(return_value=True)

        with patch("apps.worker.flow_activities.activity"):
            with patch(
                "apps.worker.monitor_handlers.get_monitor_manager",
                return_value=mock_manager,
            ):
                result = await stop_monitor_by_id("run-123", "monitor-456", "join_fired")

        assert result is True
        mock_manager.stop_everywhere.assert_called_once_with(
            "run-123", reason="join_fired", monitor_id="monitor-456"
        )

    @pytest.mark.asyncio
    async def test_stop_monitor_by_id_stops_only_the_step_runs_monitor(self):
        """The join names the execution, so another pass of the node keeps running."""
        from apps.worker.flow_activities import stop_monitor_by_id

        mock_manager = MagicMock()
        mock_manager.stop_everywhere = AsyncMock(return_value=True)

        with patch("apps.worker.flow_activities.activity"):
            with patch(
                "apps.worker.monitor_handlers.get_monitor_manager",
                return_value=mock_manager,
            ):
                result = await stop_monitor_by_id("run-123", "mon", "join_fired:j1", "sr-9")

        assert result is True
        mock_manager.stop_everywhere.assert_called_once_with(
            "run-123", reason="join_fired:j1", step_run_id="sr-9"
        )

    @pytest.mark.asyncio
    async def test_stop_monitor_by_id_not_found(self):
        """Test stop_monitor_by_id when monitor is not found."""
        from apps.worker.flow_activities import stop_monitor_by_id

        mock_manager = MagicMock()
        mock_manager.stop_everywhere = AsyncMock(return_value=False)

        with patch("apps.worker.flow_activities.activity"):
            with patch(
                "apps.worker.monitor_handlers.get_monitor_manager",
                return_value=mock_manager,
            ):
                result = await stop_monitor_by_id("run-123", "nonexistent-monitor")

        assert result is False

    @pytest.mark.asyncio
    async def test_pause_run_monitors(self):
        """Rows are marked first (other workers follow them), then local monitors pause."""
        from apps.worker.flow_activities import pause_run_monitors
        from packages.core.enums import MonitorStatus

        mock_manager = MagicMock()
        mock_manager.set_run_records_status = AsyncMock(return_value=3)
        mock_manager.pause_all_for_run = AsyncMock(return_value=2)

        with patch("apps.worker.flow_activities.activity") as activity_mock:
            activity_mock.info.return_value.scheduled_time = _SCHEDULED_AT
            with patch(
                "apps.worker.monitor_handlers.get_monitor_manager",
                return_value=mock_manager,
            ):
                result = await pause_run_monitors("run-123")

        assert result == 3
        # Both carry when the workflow asked for the pause, which orders it
        # against every other pause and resume of the run.
        mock_manager.set_run_records_status.assert_called_once_with(
            "run-123", MonitorStatus.PAUSED, requested_at=_SCHEDULED_AT
        )
        mock_manager.pause_all_for_run.assert_called_once_with(
            "run-123", record_written=True, requested_at=_SCHEDULED_AT
        )

    @pytest.mark.asyncio
    async def test_pause_run_monitors_retries_while_the_api_fails(self):
        """A non-final attempt fails, so Temporal writes the rows again."""
        import httpx

        from apps.worker.flow_activities import pause_run_monitors

        mock_manager = MagicMock()
        mock_manager.set_run_records_status = AsyncMock(side_effect=httpx.ConnectError("down"))
        mock_manager.pause_all_for_run = AsyncMock(return_value=2)

        with patch("apps.worker.flow_activities.activity") as activity_mock:
            activity_mock.info.return_value.attempt = 1
            with patch(
                "apps.worker.monitor_handlers.get_monitor_manager",
                return_value=mock_manager,
            ):
                with pytest.raises(httpx.ConnectError):
                    await pause_run_monitors("run-123")

        mock_manager.pause_all_for_run.assert_not_called()

    @pytest.mark.asyncio
    async def test_pause_run_monitors_still_pauses_locally_on_the_last_attempt(self):
        """Pausing must not fail the run while the API is briefly away."""
        import httpx

        from apps.worker.flow_activities import MONITOR_PAUSE_MAX_ATTEMPTS, pause_run_monitors

        mock_manager = MagicMock()
        mock_manager.set_run_records_status = AsyncMock(side_effect=httpx.ConnectError("down"))
        mock_manager.pause_all_for_run = AsyncMock(return_value=2)

        with patch("apps.worker.flow_activities.activity") as activity_mock:
            activity_mock.info.return_value.attempt = MONITOR_PAUSE_MAX_ATTEMPTS
            activity_mock.info.return_value.scheduled_time = _SCHEDULED_AT
            with patch(
                "apps.worker.monitor_handlers.get_monitor_manager",
                return_value=mock_manager,
            ):
                result = await pause_run_monitors("run-123")

        assert result == 2
        # The rows were not written: this worker's monitors write their own.
        mock_manager.pause_all_for_run.assert_called_once_with(
            "run-123", record_written=False, requested_at=_SCHEDULED_AT
        )

    @pytest.mark.asyncio
    async def test_pause_run_monitors_pauses_locally_when_the_login_fails(self):
        """A failed service login on the last attempt is a failed write, not a failed run.

        Also for a refused credential, which no retry fixes: the run must
        still pause its monitors on this worker.
        """
        from apps.worker.flow_activities import MONITOR_PAUSE_MAX_ATTEMPTS, pause_run_monitors
        from packages.core.service_auth import ServiceLoginError

        mock_manager = MagicMock()
        mock_manager.set_run_records_status = AsyncMock(
            side_effect=ServiceLoginError("refused", transient=False)
        )
        mock_manager.pause_all_for_run = AsyncMock(return_value=2)

        with patch("apps.worker.flow_activities.activity") as activity_mock:
            activity_mock.info.return_value.attempt = MONITOR_PAUSE_MAX_ATTEMPTS
            activity_mock.info.return_value.scheduled_time = _SCHEDULED_AT
            with patch(
                "apps.worker.monitor_handlers.get_monitor_manager",
                return_value=mock_manager,
            ):
                result = await pause_run_monitors("run-123")

        assert result == 2
        mock_manager.pause_all_for_run.assert_called_once_with(
            "run-123", record_written=False, requested_at=_SCHEDULED_AT
        )

    @pytest.mark.asyncio
    async def test_resume_run_monitors(self):
        """Test resume_run_monitors activity."""
        from apps.worker.flow_activities import resume_run_monitors
        from packages.core.enums import MonitorStatus

        mock_manager = MagicMock()
        mock_manager.set_run_records_status = AsyncMock(return_value=0)
        mock_manager.resume_all_for_run = AsyncMock(return_value=2)

        with patch("apps.worker.flow_activities.activity") as activity_mock:
            activity_mock.info.return_value.scheduled_time = _SCHEDULED_AT
            with patch(
                "apps.worker.monitor_handlers.get_monitor_manager",
                return_value=mock_manager,
            ):
                result = await resume_run_monitors("run-123")

        assert result == 2
        mock_manager.set_run_records_status.assert_called_once_with(
            "run-123", MonitorStatus.RUNNING, requested_at=_SCHEDULED_AT
        )
        mock_manager.resume_all_for_run.assert_called_once_with(
            "run-123", record_written=True, requested_at=_SCHEDULED_AT
        )


# ==============================================================================
# Target Resolver Unit Tests
# ==============================================================================


class TestResolveTargetsEmptySelectors:
    """Tests for resolve_targets with empty selectors."""

    @pytest.mark.asyncio
    async def test_empty_selectors_returns_empty_list(self):
        """Empty selectors return an empty payload."""
        from apps.api.target_resolver import resolve_targets

        result = await resolve_targets([])

        assert result == {"ips": []}


# ==============================================================================
# Main App Health Endpoint Tests
# ==============================================================================


class TestHealthEndpoint:
    """Tests for health check endpoint."""

    @pytest.mark.asyncio
    async def test_health_returns_healthy(self):
        """Test health endpoint returns healthy status."""
        from apps.api.main import health_check

        result = await health_check()

        assert result["status"] == "healthy"
        assert "timestamp" in result


class TestReadinessEndpoint:
    """Tests for readiness check endpoint."""

    @pytest.mark.asyncio
    async def test_readiness_all_healthy(self):
        """Test readiness returns 200 when all services healthy."""
        from fastapi import Request

        from apps.api.main import readiness_check

        # Mock the database session
        mock_session = AsyncMock()
        mock_session.execute = AsyncMock()
        mock_session_context = AsyncMock()
        mock_session_context.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_context.__aexit__ = AsyncMock(return_value=None)

        # Mock the request with temporal client
        mock_temporal_client = MagicMock()
        mock_temporal_client.service_client.check_health = AsyncMock()

        mock_request = MagicMock(spec=Request)
        mock_request.app.state.temporal_client = mock_temporal_client

        with patch(
            "apps.api.main.async_session_factory",
            return_value=mock_session_context,
        ):
            response = await readiness_check(mock_request)

        assert response.status_code == 200
        # Parse the response body
        import json

        body = json.loads(response.body)
        assert body["status"] == "ready"
        # Public route: no per-subsystem detail for anonymous callers.
        assert set(body) == {"status", "timestamp"}

    @pytest.mark.asyncio
    async def test_readiness_database_unhealthy(self):
        """Test readiness returns 503 when database is unhealthy."""
        from fastapi import Request

        from apps.api.main import readiness_check

        # Mock the database session to raise an exception
        mock_session_context = AsyncMock()
        mock_session_context.__aenter__ = AsyncMock(
            side_effect=Exception("Database connection failed")
        )
        mock_session_context.__aexit__ = AsyncMock(return_value=None)

        # Mock the request with temporal client
        mock_temporal_client = MagicMock()
        mock_temporal_client.service_client.check_health = AsyncMock()

        mock_request = MagicMock(spec=Request)
        mock_request.app.state.temporal_client = mock_temporal_client

        with patch(
            "apps.api.main.async_session_factory",
            return_value=mock_session_context,
        ):
            response = await readiness_check(mock_request)

        assert response.status_code == 503
        import json

        body = json.loads(response.body)
        assert body["status"] == "not_ready"
        assert set(body) == {"status", "timestamp"}

    @pytest.mark.asyncio
    async def test_readiness_temporal_not_initialized(self):
        """Test readiness returns 503 when temporal client not initialized and reconnect fails."""
        from fastapi import Request

        from apps.api.main import readiness_check

        # Mock healthy database
        mock_session = AsyncMock()
        mock_session.execute = AsyncMock()
        mock_session_context = AsyncMock()
        mock_session_context.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_context.__aexit__ = AsyncMock(return_value=None)

        # Mock the request without temporal client
        mock_request = MagicMock(spec=Request)
        mock_request.app.state.temporal_client = None

        with (
            patch(
                "apps.api.main.async_session_factory",
                return_value=mock_session_context,
            ),
            patch(
                "apps.api.main.get_temporal_client",
                side_effect=Exception("Connection refused"),
            ),
        ):
            response = await readiness_check(mock_request)

        assert response.status_code == 503
        import json

        body = json.loads(response.body)
        assert body["status"] == "not_ready"
        assert set(body) == {"status", "timestamp"}

    @pytest.mark.asyncio
    async def test_readiness_temporal_unhealthy(self):
        """Test readiness returns 503 when temporal health check fails."""
        from fastapi import Request

        from apps.api.main import readiness_check

        # Mock healthy database
        mock_session = AsyncMock()
        mock_session.execute = AsyncMock()
        mock_session_context = AsyncMock()
        mock_session_context.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_context.__aexit__ = AsyncMock(return_value=None)

        # Mock temporal client that fails health check
        mock_temporal_client = MagicMock()
        mock_temporal_client.service_client.check_health = AsyncMock(
            side_effect=Exception("Temporal unreachable")
        )

        mock_request = MagicMock(spec=Request)
        mock_request.app.state.temporal_client = mock_temporal_client

        with patch(
            "apps.api.main.async_session_factory",
            return_value=mock_session_context,
        ):
            response = await readiness_check(mock_request)

        assert response.status_code == 503
        import json

        body = json.loads(response.body)
        assert body["status"] == "not_ready"
        assert set(body) == {"status", "timestamp"}
        assert "Temporal unreachable" not in response.body.decode()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("hung", ["database", "reconnect", "health_check"])
    async def test_readiness_a_hung_dependency_is_not_ready_within_the_deadline(
        self, monkeypatch, hung
    ):
        """A dependency that never answers must not hold the anonymous request open."""
        import asyncio
        import json

        from fastapi import Request

        from apps.api import main as api_main

        async def _hang(*_args, **_kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(api_main, "READY_PROBE_TIMEOUT_SECONDS", 0.05)

        mock_session = AsyncMock()
        mock_session.execute = AsyncMock(side_effect=_hang if hung == "database" else None)
        mock_session_context = AsyncMock()
        mock_session_context.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_context.__aexit__ = AsyncMock(return_value=None)

        mock_temporal_client = MagicMock()
        mock_temporal_client.service_client.check_health = AsyncMock(
            side_effect=_hang if hung == "health_check" else None
        )
        mock_request = MagicMock(spec=Request)
        mock_request.app.state.temporal_client = (
            None if hung == "reconnect" else mock_temporal_client
        )

        with (
            patch.object(api_main, "async_session_factory", return_value=mock_session_context),
            patch.object(api_main, "get_temporal_client", side_effect=_hang),
        ):
            response = await asyncio.wait_for(api_main.readiness_check(mock_request), 2)

        assert response.status_code == 503
        assert json.loads(response.body)["status"] == "not_ready"


# ==============================================================================
# Startup Provisioning Tests
# ==============================================================================


class TestStartupProvisioning:
    """Tests for optional startup provisioning helpers."""

    @pytest.mark.asyncio
    async def test_optional_startup_provisioner_runs_enabled_provisioner(self):
        """Enabled provisioning should open a DB session and await the provisioner."""
        from apps.api import main as api_main

        mock_session = AsyncMock()
        mock_session_context = AsyncMock()
        mock_session_context.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_context.__aexit__ = AsyncMock(return_value=None)
        provisioner = AsyncMock()

        with patch.object(api_main, "async_session_factory", return_value=mock_session_context):
            await api_main._run_optional_startup_provisioner(
                enabled=True,
                disabled_message="disabled",
                success_message="succeeded",
                failure_message="failed",
                provisioner=provisioner,
            )

        mock_session_context.__aenter__.assert_awaited_once()
        provisioner.assert_awaited_once_with(mock_session)

    @pytest.mark.asyncio
    async def test_optional_startup_provisioner_raises_on_failure(self):
        """Enabled provisioning failures should be logged and re-raised."""
        from apps.api import main as api_main

        mock_session = AsyncMock()
        mock_session_context = AsyncMock()
        mock_session_context.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_context.__aexit__ = AsyncMock(return_value=None)
        provisioner = AsyncMock(side_effect=RuntimeError("boom"))

        with (
            patch.object(api_main, "async_session_factory", return_value=mock_session_context),
            patch.object(api_main.logger, "exception") as mock_exception,
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await api_main._run_optional_startup_provisioner(
                    enabled=True,
                    disabled_message="disabled",
                    success_message="succeeded",
                    failure_message="provisioning failed; aborting startup",
                    provisioner=provisioner,
                )

        mock_session_context.__aenter__.assert_awaited_once()
        provisioner.assert_awaited_once_with(mock_session)
        mock_exception.assert_called_once_with("provisioning failed; aborting startup")

    @pytest.mark.asyncio
    async def test_optional_startup_provisioner_skips_when_disabled(self):
        """Disabled provisioning should skip DB session creation and provisioner execution."""
        from apps.api import main as api_main

        mock_session_context = AsyncMock()
        provisioner = AsyncMock()

        with patch.object(api_main, "async_session_factory", return_value=mock_session_context):
            await api_main._run_optional_startup_provisioner(
                enabled=False,
                disabled_message="disabled",
                success_message="succeeded",
                failure_message="failed",
                provisioner=provisioner,
            )

        mock_session_context.__aenter__.assert_not_awaited()
        provisioner.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_inventory_sync_startup_recovery_runs_enabled_recovery(self):
        """Startup recovery should open a DB session and await sync reconciliation."""
        from apps.api import main as api_main

        mock_session = AsyncMock()
        mock_session_context = AsyncMock()
        mock_session_context.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_context.__aexit__ = AsyncMock(return_value=None)
        recovery = AsyncMock()

        with (
            patch.object(api_main, "async_session_factory", return_value=mock_session_context),
            patch.object(api_main, "release_expired_sync_claims", recovery),
        ):
            await api_main._recover_interrupted_inventory_syncs_on_startup()

        mock_session_context.__aenter__.assert_awaited_once()
        # Startup is the one place that also releases claims with no lease: they
        # predate the lease column and no process can hold them across a restart.
        recovery.assert_awaited_once_with(mock_session, include_unleased=True)

    @pytest.mark.asyncio
    async def test_inventory_sync_startup_recovery_raises_on_failure(self):
        """Startup recovery failures should be logged and re-raised."""
        from apps.api import main as api_main

        mock_session = AsyncMock()
        mock_session_context = AsyncMock()
        mock_session_context.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_context.__aexit__ = AsyncMock(return_value=None)
        recovery = AsyncMock(side_effect=RuntimeError("boom"))

        with (
            patch.object(api_main, "async_session_factory", return_value=mock_session_context),
            patch.object(api_main, "release_expired_sync_claims", recovery),
            patch.object(api_main.logger, "exception") as mock_exception,
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await api_main._recover_interrupted_inventory_syncs_on_startup()

        mock_session_context.__aenter__.assert_awaited_once()
        recovery.assert_awaited_once_with(mock_session, include_unleased=True)
        mock_exception.assert_called_once_with(
            "Inventory provider sync recovery failed; aborting startup"
        )


# ==============================================================================
# Auth Router Additional Tests
# ==============================================================================


class TestAuthRouterGetMe:
    """Tests for /auth/me endpoint."""

    @staticmethod
    def _make_request():
        """Bare request carrying no middleware-resolved org context."""
        from fastapi import Request

        return Request({"type": "http", "method": "GET", "path": "/auth/me", "headers": []})

    @pytest.mark.asyncio
    async def test_get_current_user_returns_principal_info(self, db_session):
        """Test that /auth/me returns complete principal info."""
        from apps.api.auth.principal import Principal
        from apps.api.routers.auth import get_current_user

        principal = Principal(
            sub="user-123",
            username="testuser",
            email="test@example.com",
            realm_roles=["admin", "operator"],
            client_roles=["api-access"],
            groups=["/admins", "/developers"],
            is_service_account=False,
            service_account_client_id=None,
        )

        result = await get_current_user(self._make_request(), principal, db_session)

        assert result["sub"] == "user-123"
        assert result["username"] == "testuser"
        assert result["email"] == "test@example.com"
        assert result["realm_roles"] == ["admin", "operator"]
        assert result["client_roles"] == ["api-access"]
        assert result["groups"] == ["/admins", "/developers"]
        assert "admin" in result["all_roles"]
        assert result["is_service_account"] is False
        assert result["service_account_client_id"] is None
        # Multi-tenancy fields are always present. This principal is a platform
        # admin (realm role "admin"), so it sees every active org — here just
        # the seeded default org — with role null (not an explicit member), and
        # /auth/me resolves a usable active org for the switcher.
        assert result["is_platform_admin"] is True
        assert {o["slug"] for o in result["orgs"]} == {"default"}
        assert result["orgs"][0]["role"] is None
        assert result["active_org"]["slug"] == "default"
        assert "admin" in result["effective_roles"]

    @pytest.mark.asyncio
    async def test_get_current_user_service_account(self, db_session):
        """Test that /auth/me works for service accounts."""
        from apps.api.auth.principal import Principal
        from apps.api.routers.auth import get_current_user

        principal = Principal(
            sub="service-account-worker",
            username="service-account-worker",
            email=None,
            realm_roles=["internal_worker"],
            client_roles=[],
            groups=[],
            is_service_account=True,
            service_account_client_id="worker-client",
        )

        result = await get_current_user(self._make_request(), principal, db_session)

        assert result["is_service_account"] is True
        assert result["service_account_client_id"] == "worker-client"
        assert result["email"] is None
        assert result["is_platform_admin"] is False


class TestAuthRouterGetOidcConfig:
    """Tests for /auth/config endpoint."""

    @pytest.mark.asyncio
    async def test_get_oidc_config_with_auth_enabled(self):
        """Test OIDC config when auth is enabled."""
        from apps.api.routers import auth as auth_router

        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        mock_settings.keycloak_issuer = "http://keycloak:8081/realms/test"
        mock_settings.keycloak_public_issuer = "http://localhost:8081/realms/test"
        mock_settings.keycloak_ui_client_id = "hegemony-ui"
        mock_settings.keycloak_audience = "hegemony-api"

        with patch.object(auth_router, "get_settings", return_value=mock_settings):
            result = await auth_router.get_oidc_config()

        assert result["auth_enabled"] is True
        assert result["issuer"] == "http://localhost:8081/realms/test"  # Uses public issuer
        assert result["client_id"] == "hegemony-ui"
        assert result["audience"] == "hegemony-api"

    @pytest.mark.asyncio
    async def test_get_oidc_config_with_auth_disabled(self):
        """Test OIDC config when auth is disabled."""
        from apps.api.routers import auth as auth_router

        mock_settings = MagicMock()
        mock_settings.auth_disabled = True
        mock_settings.keycloak_issuer = ""
        mock_settings.keycloak_public_issuer = ""
        mock_settings.keycloak_ui_client_id = "hegemony-ui"
        mock_settings.keycloak_audience = "hegemony-api"

        with patch.object(auth_router, "get_settings", return_value=mock_settings):
            result = await auth_router.get_oidc_config()

        assert result["auth_enabled"] is False

    @pytest.mark.asyncio
    async def test_get_oidc_config_fallback_to_internal_issuer(self):
        """Test OIDC config falls back to internal issuer when no public issuer."""
        from apps.api.routers import auth as auth_router

        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        mock_settings.keycloak_issuer = "http://keycloak:8081/realms/test"
        mock_settings.keycloak_public_issuer = ""  # No public issuer
        mock_settings.keycloak_ui_client_id = "hegemony-ui"
        mock_settings.keycloak_audience = "hegemony-api"

        with patch.object(auth_router, "get_settings", return_value=mock_settings):
            result = await auth_router.get_oidc_config()

        assert result["auth_enabled"] is True
        assert result["issuer"] == "http://keycloak:8081/realms/test"  # Falls back to internal
