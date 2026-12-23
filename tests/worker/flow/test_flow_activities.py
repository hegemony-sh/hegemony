# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for flow activities module.

Tests cover:
- StepInput and StepOutput dataclasses
- ApprovalInput and ApprovalOutput dataclasses
- CreateStepRunInput and CreateStepRunOutput dataclasses
- Activity functions with mocked HTTP calls
"""

import contextlib
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from jinja2 import TemplateSyntaxError
from temporalio.exceptions import ApplicationError

from apps.worker.flow_activities import (
    ApprovalInput,
    ApprovalOutput,
    CreateStepRunInput,
    CreateStepRunOutput,
    StepInput,
    StepOutput,
    WindowWaitApiError,
    _save_artifact,
    build_approval_meta_json,
    create_approval_request,
    create_step_run,
    emit_run_event,
    emit_run_event_strict,
    execute_step,
    external_approval_setting,
    update_approval_status,
    update_run_status,
    update_step_status,
)

# ==============================================================================
# StepInput Tests
# ==============================================================================


class TestStepInput:
    """Tests for StepInput dataclass."""

    def test_minimal_creation(self):
        """Test creating StepInput with minimal required fields."""
        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="step-001",
            name="Test Step",
            tags={"phase": "PREPARE", "kind": "CHECK"},
            handler="probe.connectivity",
            config={},
            params={"port": 22},
            timeout_seconds=300,
            target_devices_by_role={},
        )

        assert step_input.run_id == "run-123"
        assert step_input.flow_id == "flow-123"
        assert step_input.step_run_id == "step-run-456"
        assert step_input.step_id == "step-001"
        assert step_input.name == "Test Step"
        assert step_input.tags == {"phase": "PREPARE", "kind": "CHECK"}
        assert step_input.handler == "probe.connectivity"
        assert step_input.timeout_seconds == 300
        assert step_input.target_roles == []  # Default via __post_init__
        assert step_input.target_selectors == []  # Default via __post_init__

    def test_with_target_devices(self):
        """Test StepInput with target devices by role."""
        devices = [
            {"id": "dev-1", "hostname": "router1", "ip_address": "10.0.0.1"},
            {"id": "dev-2", "hostname": "router2", "ip_address": "10.0.0.2"},
        ]
        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="step-001",
            name="Execute Step",
            tags={"phase": "IMPLEMENTATION", "kind": "ACTION"},
            handler="netcli.execute",
            config={},
            params={},
            timeout_seconds=3600,
            target_devices_by_role={"target": devices},
            target_roles=["target"],
        )

        assert step_input.flow_id == "flow-123"
        assert "target" in step_input.target_devices_by_role
        assert len(step_input.target_devices_by_role["target"]) == 2
        assert step_input.target_roles == ["target"]

    def test_with_flow_and_run_names(self):
        """Test StepInput with flow and run names for templating."""
        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="step-001",
            name="Test Step",
            tags={"phase": "PREPARE", "kind": "CHECK"},
            handler="probe.connectivity",
            config={},
            params={},
            timeout_seconds=300,
            target_devices_by_role={},
            flow_name="IOS-XE Upgrade",
            run_name="Production Run 001",
        )

        assert step_input.flow_id == "flow-123"
        assert step_input.flow_name == "IOS-XE Upgrade"
        assert step_input.run_name == "Production Run 001"

    def test_with_target_selectors(self):
        """Test StepInput with target selectors including IP targets."""
        selectors = [
            {"type": "role", "role": "upgraded_device"},
            {"type": "ip", "addresses": ["192.168.1.100"]},
        ]
        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="step-001",
            name="Check Step",
            tags={"phase": "VERIFY", "kind": "CHECK"},
            handler="probe.connectivity",
            config={},
            params={},
            timeout_seconds=60,
            target_devices_by_role={},
            target_selectors=selectors,
        )

        assert step_input.flow_id == "flow-123"
        assert step_input.target_selectors is not None
        assert len(step_input.target_selectors) == 2
        assert step_input.target_selectors[0]["type"] == "role"
        assert step_input.target_selectors[1]["type"] == "ip"


# ==============================================================================
# StepOutput Tests
# ==============================================================================


class TestStepOutput:
    """Tests for StepOutput dataclass."""

    def test_success_output(self):
        """Test successful step output."""
        output = StepOutput(
            success=True,
            summary="Step completed successfully",
            error=None,
            metrics={"duration_ms": 1500, "bytes_transferred": 1024},
            evidence_count=3,
        )

        assert output.success is True
        assert output.summary == "Step completed successfully"
        assert output.error is None
        assert output.metrics["duration_ms"] == 1500
        assert output.evidence_count == 3

    def test_failure_output(self):
        """Test failed step output."""
        output = StepOutput(
            success=False,
            summary="Connection timeout",
            error="Failed to connect to device within 30 seconds",
            metrics={"attempt_count": 3},
            evidence_count=0,
        )

        assert output.success is False
        assert output.summary == "Connection timeout"
        assert output.error == "Failed to connect to device within 30 seconds"
        assert output.evidence_count == 0

    def test_output_with_empty_metrics(self):
        """Test output with empty metrics dict."""
        output = StepOutput(
            success=True,
            summary="Simple check passed",
            error=None,
            metrics={},
            evidence_count=1,
        )

        assert output.metrics == {}


# ==============================================================================
# ApprovalInput Tests
# ==============================================================================


class TestApprovalInput:
    """Tests for ApprovalInput dataclass."""

    def test_minimal_creation(self):
        """Test creating ApprovalInput with minimal fields."""
        approval = ApprovalInput(
            run_id="run-123",
            step_run_id="step-run-456",
            step_id="approval-001",
            title="Approve Production Upgrade",
            message=None,
            timeout_seconds=None,
            meta_json={},
        )

        assert approval.run_id == "run-123"
        assert approval.title == "Approve Production Upgrade"
        assert approval.message is None
        assert approval.timeout_seconds is None

    def test_with_all_fields(self):
        """Test ApprovalInput with all fields populated."""
        approval = ApprovalInput(
            run_id="run-123",
            step_run_id="step-run-456",
            step_id="approval-001",
            title="Approve Production Upgrade",
            message="Please review the pre-checks and approve if ready to proceed.",
            timeout_seconds=3600,
            meta_json={"pre_check_passed": True, "device_count": 5},
        )

        assert approval.message is not None
        assert approval.timeout_seconds == 3600
        assert approval.meta_json["pre_check_passed"] is True
        assert approval.meta_json["device_count"] == 5


class TestApprovalMetaJson:
    """Tests for approval request metadata construction."""

    def test_without_notification_templates(self):
        """Default approval metadata omits notification template overrides."""
        meta_json = build_approval_meta_json("Review Gate", "APPROVAL", {})

        assert meta_json == {"step_name": "Review Gate", "phase": "APPROVAL"}

    def test_with_notification_templates(self):
        """Custom notification templates are copied into approval metadata."""
        meta_json = build_approval_meta_json(
            "Review Gate",
            "APPROVAL",
            {
                "notification_title_template": "{{ approval.title }}",
                "notification_body_template": "{{ run.name }}",
            },
        )

        assert meta_json["notification_templates"] == {
            "title": "{{ approval.title }}",
            "body": "{{ run.name }}",
        }

    def test_blank_notification_templates_are_ignored(self):
        """Blank template params are not persisted into metadata."""
        meta_json = build_approval_meta_json(
            "Review Gate",
            "APPROVAL",
            {
                "notification_title_template": " ",
                "notification_body_template": "",
            },
        )

        assert "notification_templates" not in meta_json


class TestExternalApprovalSetting:
    """The worker reads ``external`` as the commit check does: ``params`` over ``config``."""

    JIRA = {"provider": "jira", "config": {"project": "OPS"}}
    OTHER = {"provider": "servicenow", "config": {}}

    @pytest.mark.parametrize(
        ("step", "expected"),
        [
            ({"params": {"external": JIRA}, "config": {"external": OTHER}}, JIRA),
            ({"params": {"external": OTHER}, "config": {"external": JIRA}}, OTHER),
            ({"config": {"external": JIRA}}, JIRA),
            ({"params": {"external": JIRA}}, JIRA),
            ({"params": {"title": "x"}}, None),
        ],
    )
    def test_params_external_wins_over_config_external(self, step, expected):
        assert external_approval_setting(step) == expected


# ==============================================================================
# ApprovalOutput Tests
# ==============================================================================


class TestApprovalOutput:
    """Tests for ApprovalOutput dataclass."""

    def test_creation(self):
        """Test creating ApprovalOutput."""
        output = ApprovalOutput(
            approval_id="approval-789",
            status="PENDING",
        )

        assert output.approval_id == "approval-789"
        assert output.status == "PENDING"

    def test_approved_status(self):
        """Test ApprovalOutput with approved status."""
        output = ApprovalOutput(
            approval_id="approval-789",
            status="APPROVED",
        )

        assert output.status == "APPROVED"


# ==============================================================================
# CreateStepRunInput Tests
# ==============================================================================


class TestCreateStepRunInput:
    """Tests for CreateStepRunInput dataclass."""

    def test_minimal_creation(self):
        """Test creating CreateStepRunInput with minimal fields."""
        input_data = CreateStepRunInput(
            run_id="run-123",
            step_id="step-001",
            name="Connectivity Check",
            tags={"phase": "PREPARE", "kind": "CHECK"},
            handler="probe.connectivity",
        )

        assert input_data.run_id == "run-123"
        assert input_data.step_id == "step-001"
        assert input_data.max_attempts == 1


# ==============================================================================
# CreateStepRunOutput Tests
# ==============================================================================


class TestCreateStepRunOutput:
    """Tests for CreateStepRunOutput dataclass."""

    def test_creation(self):
        """Test creating CreateStepRunOutput."""
        output = CreateStepRunOutput(
            step_run_id="step-run-789",
            sequence=5,
        )

        assert output.step_run_id == "step-run-789"
        assert output.sequence == 5


# ==============================================================================
# Activity Function Tests (with mocked HTTP)
# ==============================================================================


class TestUpdateStepStatus:
    """Tests for update_step_status activity."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Test successful status update."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        mock_client = AsyncMock()
        mock_client.patch.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await update_step_status("step-run-123", "SUCCESS")

        assert result is True
        mock_client.patch.assert_called_once()

    @pytest.mark.asyncio
    async def test_with_error(self):
        """Test status update with error message."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        mock_client = AsyncMock()
        mock_client.patch.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await update_step_status(
                    "step-run-123", "FAILED", error="Connection timeout"
                )

        assert result is True

    @pytest.mark.asyncio
    async def test_http_error(self):
        """Test handling of HTTP errors."""
        mock_client = AsyncMock()
        mock_client.patch.side_effect = Exception("Network error")
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await update_step_status("step-run-123", "SUCCESS")

        assert result is False

    @staticmethod
    async def _sent(status: str, result_json: dict | None) -> dict:
        """The body update_step_status sends for this status and result."""
        mock_client = AsyncMock()
        mock_client.patch.return_value = MagicMock(status_code=200)
        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                assert await update_step_status("step-run-123", status, None, result_json)
        return mock_client.patch.await_args.kwargs["json"]

    @pytest.mark.asyncio
    async def test_a_monitors_start_is_recorded_only_on_a_running_step(self):
        """A monitor that ended before its start is recorded keeps the end it recorded."""
        started = {"summary": "Monitor started", "metrics": {"background_monitor": True}}

        sent = await self._sent("SUCCESS", started)

        assert sent["if_status_in"] == ["PENDING", "RUNNING"]
        assert sent["result_json"] == started

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "result_json"),
        [
            ("SUCCESS", {"summary": "done", "metrics": {"rc": 0}}),
            ("SUCCESS", None),
            ("SUCCESS", {"stopped_by_join": "join-1"}),
            ("FAILED", {"summary": "Failed", "metrics": {"background_monitor": True}}),
            ("RUNNING", None),
        ],
    )
    async def test_other_updates_apply_whatever_the_steps_status(self, status, result_json):
        sent = await self._sent(status, result_json)

        assert "if_status_in" not in sent


class TestUpdateRunStatus:
    """Tests for update_run_status activity."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Test successful run status update."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        mock_client = AsyncMock()
        mock_client.patch.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await update_run_status("run-123", "RUNNING", is_initial_start=True)

        assert result.success is True

    @pytest.mark.asyncio
    async def test_failed_with_error(self):
        """Test updating run to failed status with error details."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        mock_client = AsyncMock()
        mock_client.patch.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await update_run_status(
                    "run-123",
                    "FAILED",
                    error_message="Handler exception",
                    failed_at_step_id="step-005",
                )

        assert result.success is True

    @pytest.mark.asyncio
    async def test_http_error(self):
        """Test handling of HTTP errors."""
        mock_client = AsyncMock()
        mock_client.patch.side_effect = Exception("Network error")
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await update_run_status("run-123", "RUNNING")

        assert result.success is False


class TestEmitRunEvent:
    """Tests for emit_run_event activity."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Test successful event emission."""
        mock_response = MagicMock()
        mock_response.status_code = 201

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await emit_run_event(
                    run_id="run-123",
                    step_run_id="step-run-456",
                    step_id="step-001",
                    phase="PREPARE",
                    kind="progress",
                    message="Connecting to device...",
                )

        assert result is True

    @pytest.mark.asyncio
    async def test_with_attrs_and_device(self):
        """Test event with attributes and device ID."""
        mock_response = MagicMock()
        mock_response.status_code = 201

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await emit_run_event(
                    run_id="run-123",
                    step_run_id=None,
                    step_id=None,
                    phase=None,
                    kind="info",
                    message="Workflow started",
                    attrs={"flow_version": 2},
                    device_id="dev-001",
                )

        assert result is True

    @pytest.mark.asyncio
    async def test_http_error(self):
        """Test handling of HTTP errors."""
        mock_client = AsyncMock()
        mock_client.post.side_effect = Exception("Network error")
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await emit_run_event(
                    run_id="run-123",
                    step_run_id=None,
                    step_id=None,
                    phase=None,
                    kind="error",
                    message="Test error",
                )

        assert result is False


class TestSaveArtifact:
    """Tests for _save_artifact helper function."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Test successful artifact save."""
        mock_response = MagicMock()
        mock_response.status_code = 201

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        artifact = {
            "kind": "cli_output",
            "name": "show version",
            "content_text": "Cisco IOS XE Software...",
        }

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            result = await _save_artifact(
                run_id="run-123",
                step_run_id="step-run-456",
                step_id="step-001",
                phase="VERIFY",
                artifact=artifact,
            )

        assert result is True


class TestExecuteStep:
    """Tests for execute_step activity."""

    @pytest.mark.asyncio
    async def test_template_syntax_error_returns_safe_message(self):
        """Template resolution failures should be reported as template errors,
        not as generic secret-resolution failures.
        """

        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="step-001",
            name="CLI config",
            tags={"phase": "IMPLEMENTATION", "kind": "ACTION"},
            handler="netcli.execute",
            config={"commands": ["{% if inputs.hostname %}"]},
            params={},
            timeout_seconds=300,
            target_devices_by_role={},
        )

        exc = TemplateSyntaxError("bad template", 1)
        setattr(exc, "template_path", "config.commands")  # noqa: B010
        setattr(exc, "template_preview", "{% if inputs.hostname %}")  # noqa: B010

        mock_handler = MagicMock()

        with (
            patch(
                "apps.worker.flow_activities._stamp_step_worker_id",
                new=AsyncMock(),
            ),
            patch(
                "apps.worker.flow_activities.step_handler_registry.build_handler",
                return_value=mock_handler,
            ),
            patch(
                "apps.worker.template_resolver.resolve_step_templates",
                new=AsyncMock(side_effect=exc),
            ),
            patch(
                "apps.worker.flow_activities.bind_log_context",
                return_value=contextlib.nullcontext(),
            ),
            patch(
                "apps.worker.flow_activities.tracer.start_as_current_span",
                return_value=contextlib.nullcontext(MagicMock()),
            ),
            patch("apps.worker.flow_activities.logger.exception") as mock_log_exception,
        ):
            result = await execute_step(step_input)

        assert result.success is False
        assert result.summary == "Template syntax error"
        assert (
            result.error
            == "Template syntax error in config.commands. Check worker logs for details."
        )
        assert result.evidence_count == 0
        assert mock_log_exception.called is True
        assert mock_log_exception.call_args.kwargs["extra"] == {"template_path": "config.commands"}

    @pytest.mark.asyncio
    async def test_the_literal_inputs_reach_template_rendering(self):
        """Rendering can only leave a webhook's values alone if it is told which."""
        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="step-001",
            name="Log",
            handler="core.log",
            config={"message": "{{ inputs.message }}"},
            params={"message": "{{ run_id }}"},
            timeout_seconds=300,
            target_devices_by_role={},
            resolved_inputs={"message": "{{ run_id }}"},
            literal_input_keys=["message"],
        )
        render = AsyncMock(side_effect=TemplateSyntaxError("stop here", 1))

        with (
            patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
            patch(
                "apps.worker.flow_activities.step_handler_registry.build_handler",
                return_value=MagicMock(),
            ),
            patch("apps.worker.template_resolver.resolve_step_templates", new=render),
            patch(
                "apps.worker.flow_activities.bind_log_context",
                return_value=contextlib.nullcontext(),
            ),
            patch(
                "apps.worker.flow_activities.tracer.start_as_current_span",
                return_value=contextlib.nullcontext(MagicMock()),
            ),
            patch("apps.worker.flow_activities.logger.exception"),
        ):
            await execute_step(step_input)

        assert render.call_args.kwargs["literal_input_keys"] == frozenset({"message"})

    @pytest.mark.asyncio
    async def test_secrets_resolved_after_capture_are_redacted(self):
        """The emit callback and artifact persistence hold the LIVE step-secret
        set: a credential registered mid-execution (device connect, template
        secret()) redacts from progress events and evidence even though the
        set was empty when the callback was built (regression: a falsy
        fallback detached the freshly bound empty set from the registry)."""
        from types import SimpleNamespace

        from apps.worker.secret_registry import REDACTED, register_step_secrets

        class _FakeHandler:
            raw_config_keys = frozenset()

            async def execute(self, ctx):
                # Simulates services.connect()/secret() resolving mid-step —
                # AFTER emit_progress_callback captured the registry.
                register_step_secrets("hunter2-mid-step")
                assert await ctx.emit_progress(
                    "device echoed hunter2-mid-step", None, {"detail": "hunter2-mid-step"}
                )
                return SimpleNamespace(
                    success=True,
                    summary="ok",
                    error=None,
                    metrics={},
                    evidence=[
                        {
                            "kind": "cli_output",
                            "name": "session",
                            "content_text": "password hunter2-mid-step",
                        }
                    ],
                    output=None,
                )

        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="step-001",
            name="Echoing step",
            tags={"phase": "IMPLEMENTATION", "kind": "ACTION"},
            handler="fake.echo",
            config={},
            params={},
            timeout_seconds=300,
            target_devices_by_role={},
        )

        saved_artifacts: list[dict] = []

        async def fake_save_artifact(*, artifact, **kwargs):
            saved_artifacts.append(artifact)
            return True

        mock_response = MagicMock(status_code=201)
        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response

        fake_activity = MagicMock()
        fake_activity.info.return_value = MagicMock(attempt=1)

        with (
            patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
            patch(
                "apps.worker.flow_activities.step_handler_registry.build_handler",
                return_value=_FakeHandler(),
            ),
            patch(
                "apps.worker.template_resolver.resolve_step_templates",
                new=AsyncMock(return_value=({}, {})),
            ),
            patch("apps.worker.flow_activities._save_artifact", new=fake_save_artifact),
            patch("apps.worker.flow_activities._get_http_client", return_value=mock_client),
            # return_value=None is the real answer for a step with no egress
            # policy, and the reports' return value is now what decides whether
            # an egress artifact is written at all.
            patch(
                "apps.worker.flow_activities._emit_step_egress_report",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "apps.worker.flow_activities._emit_worker_egress_report",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "apps.worker.flow_activities._read_step_egress_baseline",
                new=AsyncMock(return_value={}),
            ),
            patch("apps.worker.flow_activities.activity", fake_activity),
            patch(
                "apps.worker.flow_activities.bind_log_context",
                return_value=contextlib.nullcontext(),
            ),
            patch(
                "apps.worker.flow_activities.tracer.start_as_current_span",
                return_value=contextlib.nullcontext(MagicMock()),
            ),
        ):
            result = await execute_step(step_input)

        assert result.success is True
        # The progress POST left the worker redacted — message and attrs.
        body = mock_client.post.call_args.kwargs["json"]
        assert body["message"] == f"device echoed {REDACTED}"
        assert body["attrs"] == {"detail": REDACTED}
        # The persisted artifact was redacted too.
        assert saved_artifacts == [
            {
                "kind": "cli_output",
                "name": "session",
                "content_text": f"password {REDACTED}",
            }
        ]

    @pytest.mark.asyncio
    async def test_egress_attrs_reach_metrics_and_an_artifact(self):
        """The wiring the emit-helper unit tests cannot see: execute_step must
        fold non-None egress attrs into StepOutput.metrics["egress"] and
        persist the full detail as an egress_report artifact. Both report
        emitters returning attrs is the policied-step case; every other test
        here runs them as None."""
        from types import SimpleNamespace

        class _FakeHandler:
            raw_config_keys = frozenset()

            async def execute(self, ctx):
                return SimpleNamespace(
                    success=True,
                    summary="ok",
                    error=None,
                    metrics={"handler": "own"},
                    evidence=[],
                    output=None,
                )

        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="step-001",
            name="Policied step",
            tags={"phase": "IMPLEMENTATION", "kind": "ACTION"},
            handler="fake.echo",
            config={},
            params={},
            timeout_seconds=300,
            target_devices_by_role={},
        )

        step_attrs = {
            "milestone": "egress_report",
            "egress_scope": "step",
            "egress_packets_dropped": 7,
            "egress_packets_accepted": 12,
            "egress_rules": [{"packets": 7, "role": "default", "destination": "0.0.0.0/0"}],
        }
        worker_attrs = {
            "egress_scope": "worker",
            "egress_connections_refused": 2,
            "egress_connections_allowed": 5,
        }

        saved_artifacts: list[dict] = []

        async def fake_save_artifact(*, artifact, **kwargs):
            saved_artifacts.append(artifact)
            return True

        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(status_code=201)
        fake_activity = MagicMock()
        fake_activity.info.return_value = MagicMock(attempt=1)

        with (
            patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
            patch(
                "apps.worker.flow_activities.step_handler_registry.build_handler",
                return_value=_FakeHandler(),
            ),
            patch(
                "apps.worker.template_resolver.resolve_step_templates",
                new=AsyncMock(return_value=({}, {})),
            ),
            patch("apps.worker.flow_activities._save_artifact", new=fake_save_artifact),
            patch("apps.worker.flow_activities._get_http_client", return_value=mock_client),
            patch(
                "apps.worker.flow_activities._emit_step_egress_report",
                new=AsyncMock(return_value=step_attrs),
            ),
            patch(
                "apps.worker.flow_activities._emit_worker_egress_report",
                new=AsyncMock(return_value=worker_attrs),
            ),
            patch(
                "apps.worker.flow_activities._read_step_egress_baseline",
                new=AsyncMock(return_value=None),
            ),
            patch("apps.worker.flow_activities.activity", fake_activity),
            patch(
                "apps.worker.flow_activities.bind_log_context",
                return_value=contextlib.nullcontext(),
            ),
            patch(
                "apps.worker.flow_activities.tracer.start_as_current_span",
                return_value=contextlib.nullcontext(MagicMock()),
            ),
        ):
            result = await execute_step(step_input)

        assert result.success is True
        # Totals only in metrics — written twice per step by design.
        assert result.metrics == {
            "handler": "own",
            "egress": {"scope": "step", "dropped": 7, "accepted": 12, "refused": 2, "allowed": 5},
        }
        # Full per-rule detail once, in the artifacts.
        assert [a["name"] for a in saved_artifacts] == ["egress-report", "egress-report-worker"]
        assert all(a["kind"] == "egress_report" for a in saved_artifacts)
        assert saved_artifacts[0]["content_json"]["egress_rules"][0]["destination"] == "0.0.0.0/0"

    @pytest.mark.asyncio
    async def test_with_json_content(self):
        """Test saving artifact with JSON content."""
        mock_response = MagicMock()
        mock_response.status_code = 201

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        artifact = {
            "kind": "parsed_output",
            "name": "interface_status",
            "content_json": {"Gi0/0/1": "up", "Gi0/0/2": "down"},
            "device_id": "dev-001",
        }

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            result = await _save_artifact(
                run_id="run-123",
                step_run_id="step-run-456",
                step_id="step-001",
                phase="VERIFY",
                artifact=artifact,
            )

        assert result is True

    @pytest.mark.asyncio
    async def test_http_error(self):
        """Test handling of HTTP errors."""
        mock_client = AsyncMock()
        mock_client.post.side_effect = Exception("Network error")
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            result = await _save_artifact(
                run_id="run-123",
                step_run_id="step-run-456",
                step_id="step-001",
                phase="VERIFY",
                artifact={"kind": "test", "name": "test"},
            )

        assert result is False


class TestCreateApprovalRequest:
    """Tests for create_approval_request activity."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Test successful approval creation."""
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {
            "id": "approval-789",
            "status": "PENDING",
        }

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        approval_input = ApprovalInput(
            run_id="run-123",
            step_run_id="step-run-456",
            step_id="approval-001",
            title="Approve Upgrade",
            message="Please review and approve.",
            timeout_seconds=3600,
            meta_json={"device_count": 5},
        )

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await create_approval_request(approval_input)

        assert result.approval_id == "approval-789"
        assert result.status == "PENDING"

    @pytest.mark.asyncio
    async def test_existing_approval(self):
        """Test returning existing approval (idempotent)."""
        mock_response = MagicMock()
        mock_response.status_code = 200  # Existing approval
        mock_response.json.return_value = {
            "id": "approval-existing",
            "status": "PENDING",
        }

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        approval_input = ApprovalInput(
            run_id="run-123",
            step_run_id="step-run-456",
            step_id="approval-001",
            title="Approve Upgrade",
            message=None,
            timeout_seconds=None,
            meta_json={},
        )

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await create_approval_request(approval_input)

        assert result.approval_id == "approval-existing"

    @pytest.mark.asyncio
    async def test_api_error(self):
        """Test API error raises RuntimeError."""
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = "Internal Server Error"

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        approval_input = ApprovalInput(
            run_id="run-123",
            step_run_id="step-run-456",
            step_id="approval-001",
            title="Approve Upgrade",
            message=None,
            timeout_seconds=None,
            meta_json={},
        )

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                with pytest.raises(RuntimeError, match="Failed to create approval"):
                    await create_approval_request(approval_input)


class TestUpdateApprovalStatus:
    """Tests for update_approval_status activity."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Test successful approval status update."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        mock_client = AsyncMock()
        mock_client.patch.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await update_approval_status("approval-789", "EXPIRED")

        assert result is True

    @pytest.mark.asyncio
    async def test_with_decision_details(self):
        """Test approval status update with decision details."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        mock_client = AsyncMock()
        mock_client.patch.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await update_approval_status(
                    "approval-789",
                    "CANCELLED",
                    decided_by="admin@example.com",
                    comment="Run was cancelled by operator",
                )

        assert result is True

    @pytest.mark.asyncio
    async def test_http_error(self):
        """Test handling of HTTP errors."""
        mock_client = AsyncMock()
        mock_client.patch.side_effect = Exception("Network error")
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await update_approval_status("approval-789", "EXPIRED")

        assert result is False

    @staticmethod
    async def _update_answered_409(body):
        mock_response = MagicMock()
        mock_response.status_code = 409
        if isinstance(body, Exception):
            mock_response.json.side_effect = body
        else:
            mock_response.json.return_value = body
        mock_client = AsyncMock()
        mock_client.patch.return_value = mock_response
        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                return await update_approval_status("approval-789", "EXPIRED")

    @pytest.mark.asyncio
    async def test_an_approval_already_decided_returns_its_saved_decision(self):
        """The workflow timed out on a decision it never heard: it gets that decision."""
        decision = {"approval_id": "approval-789", "decision": "approve", "actor": "jira:alice"}

        result = await self._update_answered_409(
            {"detail": "Approval is already decided", "decision": decision}
        )

        assert result == decision

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            {"detail": "Approval is already decided"},
            {"detail": "x", "decision": None},
            {"detail": "x", "decision": {"approval_id": "another", "decision": "approve"}},
            ["not", "an", "object"],
            ValueError("not JSON"),
        ],
    )
    async def test_a_409_without_this_approvals_decision_is_a_failed_update(self, body):
        assert await self._update_answered_409(body) is False


class TestCreateStepRun:
    """Tests for create_step_run activity."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Test successful step run creation."""
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {
            "id": "step-run-new",
            "sequence": 10,
        }
        mock_response.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        input_data = CreateStepRunInput(
            run_id="run-123",
            step_id="step-001",
            name="Connectivity Check",
            tags={"phase": "PREPARE", "kind": "CHECK"},
            handler="probe.connectivity",
        )

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                result = await create_step_run(input_data)

        assert result.step_run_id == "step-run-new"
        assert result.sequence == 10

    @pytest.mark.asyncio
    async def test_api_error(self):
        """Test API error raises exception."""
        mock_client = AsyncMock()
        mock_client.post.side_effect = Exception("Network error")
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        input_data = CreateStepRunInput(
            run_id="run-123",
            step_id="step-001",
            name="Test Step",
            tags={"phase": "PREPARE", "kind": "CHECK"},
            handler="checks.test",
        )

        with patch("apps.worker.flow_activities._get_http_client", return_value=mock_client):
            with patch("apps.worker.flow_activities.activity"):
                with pytest.raises(Exception, match="Network error"):
                    await create_step_run(input_data)


class TestEmitRunEventStrict:
    """The strict event activity raises when the API did not store the event."""

    @staticmethod
    def _client(status_code: int) -> AsyncMock:
        response = MagicMock()
        response.status_code = status_code
        response.json.return_value = {}
        client = AsyncMock()
        client.request.return_value = response
        return client

    @pytest.mark.asyncio
    async def test_stored(self):
        client = self._client(201)
        with patch("apps.worker.flow_activities._get_http_client", return_value=client):
            with patch("apps.worker.flow_activities.activity"):
                assert await emit_run_event_strict("run-1", "a", None, "msg", {"k": 1}) is True
        method, endpoint = client.request.call_args.args
        assert (method, endpoint) == ("POST", "/internal/runs/run-1/events")
        assert client.request.call_args.kwargs["json"]["attrs"] == {"k": 1}

    @pytest.mark.asyncio
    async def test_unavailable_api_raises_for_a_retry(self):
        # emit_run_event returns False here, which no retry policy sees.
        client = self._client(503)
        with patch("apps.worker.flow_activities._get_http_client", return_value=client):
            with patch("apps.worker.flow_activities.activity"):
                with pytest.raises(WindowWaitApiError):
                    await emit_run_event_strict("run-1", "a", None, "msg", {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("retry_after", "delay"),
        [
            ("45", timedelta(seconds=45)),
            # More than a timedelta holds.
            ("9" * 15, timedelta(days=365)),
        ],
    )
    async def test_a_rate_limited_api_sets_the_retry_delay(self, retry_after, delay):
        client = self._client(429)
        client.request.return_value.headers = {"Retry-After": retry_after}
        with patch("apps.worker.flow_activities._get_http_client", return_value=client):
            with patch("apps.worker.flow_activities.activity"):
                with pytest.raises(ApplicationError) as exc:
                    await emit_run_event_strict("run-1", "a", None, "msg", {})
        assert exc.value.next_retry_delay == delay
        assert not exc.value.non_retryable
