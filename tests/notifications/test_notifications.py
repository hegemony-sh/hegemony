# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for Hegemony Notification System.

Tests cover:
- Email provider with mocked SMTP
- Shoutrrr provider with mocked subprocess
- Notification enums from core
- Notification formatting functions

Note: Dispatcher tests are skipped in CI without database configuration.
The providers can be tested in isolation by importing directly.
"""

import json
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from packages.core.enums import (
    NotificationDestinationType,
    NotificationEvent,
)

# =============================================================================
# Email Provider Tests
# =============================================================================


class TestNotificationDestinationApiValidation:
    """Tests for notification destination API config validation."""

    def test_validate_outgoing_webhook_accepts_whole_value_template_url(self):
        """Webhook URL may be provided as a whole-value template ref."""
        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "{{ vars.WEBHOOK_URL }}",
            "method": "POST",
        }

        _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

        assert config["url"] == "{{ vars.WEBHOOK_URL }}"

    def test_validate_outgoing_webhook_accepts_mixed_template_url(self):
        """Webhook URL may mix literal text with template expressions."""
        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://hooks.example.com/{{ vars.TENANT }}",
            "method": "POST",
        }

        _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

        assert config["url"] == "https://hooks.example.com/{{ vars.TENANT }}"

    def test_validate_outgoing_webhook_normalizes_literal_url_whitespace(self):
        """Webhook URL is trimmed at save time and validated later during delivery."""
        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "  https://example.com/webhook  ",
            "method": "POST",
        }

        _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

        assert config["url"] == "https://example.com/webhook"

    def test_validate_outgoing_webhook_rejects_literal_url_with_credentials(self):
        """Literal webhook URLs must not persist embedded credentials."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://user:pass@example.com/webhook",
            "method": "POST",
        }

        with pytest.raises(HTTPException, match="must not contain credentials"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_outgoing_webhook_rejects_literal_url_without_host(self):
        """Literal webhook URLs must include a host."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https:///missing-host",
            "method": "POST",
        }

        with pytest.raises(HTTPException, match=r"http\(s\) URL with a host"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_outgoing_webhook_rejects_non_http_literal_url(self):
        """Literal webhook URLs must use http or https."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "ftp://example.com/webhook",
            "method": "POST",
        }

        with pytest.raises(HTTPException, match=r"http\(s\) URL with a host"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_outgoing_webhook_rejects_invalid_header_name(self):
        """Custom headers must use RFC token-compatible header names."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "headers": {"Bad Header": "value"},
        }

        with pytest.raises(HTTPException, match="invalid header name"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_outgoing_webhook_rejects_invalid_custom_auth_header_name(self):
        """auth_header_name must use RFC token-compatible header names."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "auth_type": "custom_header",
            "auth_header_name": "Bad Header",
            "auth_header_value_ref": "{{ secret('vault://webhook/webhook_auth_value') }}",
        }

        with pytest.raises(HTTPException, match="auth_header_name"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_signing_policy_accepts_valid_config(self):
        """Valid signing policy should pass validation."""
        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "signing": {
                "algorithm": "hmac-sha256",
                "secret_ref": "{{ secret('vault://webhook/webhook_hmac_secret') }}",
                "signature_header": "X-Hegemony-Signature",
                "timestamp_header": "X-Hegemony-Timestamp",
                "signed_content": "timestamp_dot_body",
                "prefix": "",
            },
        }

        # Should not raise
        _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_signing_policy_rejects_bad_algorithm(self):
        """Unsupported algorithm should be rejected."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "signing": {
                "algorithm": "hmac-sha512",
                "secret_ref": "{{ secret('vault://webhook/webhook_hmac_secret') }}",
                "signature_header": "X-Webhook-Signature",
            },
        }

        with pytest.raises(HTTPException, match="signing.algorithm"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_signing_policy_rejects_missing_secret_ref(self):
        """Missing secret_ref in signing should be rejected."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "signing": {
                "algorithm": "hmac-sha256",
                "signature_header": "X-Webhook-Signature",
            },
        }

        with pytest.raises(HTTPException, match="signing.secret_ref"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_signing_policy_rejects_bad_signature_header(self):
        """Invalid signature_header token should be rejected."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "signing": {
                "algorithm": "hmac-sha256",
                "secret_ref": "{{ secret('vault://webhook/secret') }}",
                "signature_header": "Bad Header",
            },
        }

        with pytest.raises(HTTPException, match="signing.signature_header"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_outgoing_webhook_rejects_non_string_payload_template(self):
        """payload_template must be a string if present."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "payload_template": 42,
        }

        with pytest.raises(HTTPException, match="payload_template.*must be a string"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_outgoing_webhook_rejects_non_object_signing(self):
        """signing field must be a dict if present."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "signing": "not-an-object",
        }

        with pytest.raises(HTTPException, match="Invalid 'signing' field"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_signing_rejects_timestamp_dot_body_without_timestamp_header(self):
        """signed_content='timestamp_dot_body' requires timestamp_header."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "signing": {
                "algorithm": "hmac-sha256",
                "secret_ref": "{{ secret('vault://webhook/webhook_hmac_secret') }}",
                "signature_header": "X-Hegemony-Signature",
                "signed_content": "timestamp_dot_body",
            },
        }

        with pytest.raises(HTTPException, match="timestamp_header is required"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_signing_allows_body_without_timestamp_header(self):
        """signed_content='body' should not require timestamp_header."""
        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "signing": {
                "algorithm": "hmac-sha256",
                "secret_ref": "{{ secret('vault://webhook/webhook_hmac_secret') }}",
                "signature_header": "X-Hegemony-Signature",
                "signed_content": "body",
            },
        }

        # Should not raise
        _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_basic_auth_rejects_missing_username(self):
        """auth_type='basic' requires auth_username."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "auth_type": "basic",
            "auth_password_ref": "{{ secret('vault://webhook/webhook_password') }}",
        }

        with pytest.raises(HTTPException, match="auth_username"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_basic_auth_rejects_empty_username(self):
        """auth_type='basic' rejects empty or whitespace-only username."""
        from fastapi import HTTPException

        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "auth_type": "basic",
            "auth_username": "   ",
            "auth_password_ref": "{{ secret('vault://webhook/webhook_password') }}",
        }

        with pytest.raises(HTTPException, match="auth_username"):
            _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)

    def test_validate_basic_auth_accepts_valid_username(self):
        """auth_type='basic' with valid username and password ref should pass."""
        from apps.api.routers.notifications import _validate_destination_config

        config = {
            "url": "https://example.com/webhook",
            "method": "POST",
            "auth_type": "basic",
            "auth_username": "webhook-user",
            "auth_password_ref": "{{ secret('vault://webhook/webhook_password') }}",
        }

        # Should not raise
        _validate_destination_config(NotificationDestinationType.OUTGOING_WEBHOOK, config)


# =============================================================================
# Notification Enum Tests
# =============================================================================


class TestNotificationEnums:
    """Test notification-related enum values."""

    def test_notification_destination_type_values(self):
        """Verify NotificationDestinationType enum values."""
        assert NotificationDestinationType.EMAIL.value == "email"
        assert NotificationDestinationType.SHOUTRRR.value == "shoutrrr"
        assert NotificationDestinationType.OUTGOING_WEBHOOK.value == "outgoing_webhook"

    def test_notification_event_run_lifecycle(self):
        """Verify run lifecycle events."""
        assert NotificationEvent.RUN_STARTED.value == "run.started"
        assert NotificationEvent.RUN_PAUSED.value == "run.paused"
        assert NotificationEvent.RUN_RESUMED.value == "run.resumed"
        assert NotificationEvent.RUN_CANCELLED.value == "run.cancelled"
        assert NotificationEvent.RUN_FAILED.value == "run.failed"
        assert NotificationEvent.RUN_COMPLETED.value == "run.completed"

    def test_notification_event_approval(self):
        """Verify approval events."""
        assert NotificationEvent.APPROVAL_REQUESTED.value == "approval.requested"
        assert NotificationEvent.APPROVAL_APPROVED.value == "approval.approved"
        assert NotificationEvent.APPROVAL_REJECTED.value == "approval.rejected"
        assert NotificationEvent.APPROVAL_EXPIRED.value == "approval.expired"


# =============================================================================
# SendNotificationHandler Tests
# =============================================================================


@pytest.fixture
def bound_notify_step():
    """A step-run binding, as ``execute_step`` sets for every step.

    ``flow.notify`` reads its destination and records its event for the run of
    the bound step (``hegemony_step_sdk.run_access``).
    """
    from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run

    token = bind_step_run(
        StepRunBinding(
            run_id="3f6b2c1e-0000-4000-8000-0000000000aa",
            step_run_id="step-run-456",
            attempt=1,
            step_id="notify_step",
        )
    )
    yield
    reset_step_run(token)


@pytest.mark.usefixtures("bound_notify_step")
class TestSendNotificationHandler:
    """Tests for the on-demand notification handler."""

    @pytest.fixture
    def handler(self):
        """Create a SendNotificationHandler instance."""
        from hegemony_steps_flow import SendNotificationHandler

        return SendNotificationHandler()

    @pytest.fixture
    def mock_context(self):
        """Create a mock HandlerContext."""
        from apps.worker.step_handlers.services import WorkerHandlerServices
        from tests.conftest import make_handler_context

        return make_handler_context(
            run_id="test-run-123",
            flow_id="flow-123",
            step_run_id="step-run-456",
            step_id="notify_step",
            phase="PREPARE",
            kind="ACTION",
            config={},
            params={},
            services=WorkerHandlerServices(),
        )

    @pytest.mark.asyncio
    async def test_missing_destination_id(self, handler, mock_context):
        """Test handler fails when destination_id is missing."""
        mock_context.config = {}

        result = await handler.execute(mock_context)

        assert result.success is False
        assert "destination_id" in result.error.lower()

    @pytest.mark.asyncio
    async def test_successful_notification(self, handler, mock_context):
        """Test successful notification sending."""
        from unittest.mock import AsyncMock

        mock_context.config = {
            "destination_id": "3f6b2c1e-0000-4000-8000-0000000000d1",
            "title": "Test Title",
            "message": "Test message body",
        }

        # Mock the internal API GET that fetches destination info
        mock_get_response = MagicMock()
        mock_get_response.status_code = 200
        mock_get_response.json.return_value = {
            "id": "3f6b2c1e-0000-4000-8000-0000000000d1",
            "type": "email",
            "name": "Test Dest",
            "config_json": {"to": "test@example.com"},
        }
        mock_post_response = MagicMock()
        mock_post_response.status_code = 201

        with (
            patch("httpx.AsyncClient") as mock_client_class,
            patch(
                "apps.worker.notifications.dispatch_to_destination", new_callable=AsyncMock
            ) as mock_dispatch,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_get_response)
            mock_client.post = AsyncMock(return_value=mock_post_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client

            result = await handler.execute(mock_context)

        assert result.success is True
        assert "sent" in result.summary.lower()
        assert result.metrics.get("sent") == 1
        mock_dispatch.assert_called_once()
        mock_client.post.assert_called_once()

    @pytest.mark.asyncio
    async def test_notification_renders_override_with_notification_context_and_steps(self, handler):
        """title/message render via the notification context + preceding step outputs."""
        from unittest.mock import AsyncMock

        from apps.worker.step_handlers.services import WorkerHandlerServices
        from packages.core.templates.resolver import TemplateResolver
        from tests.conftest import make_handler_context

        ctx = make_handler_context(
            run_id="run-1",
            flow_id="flow-1",
            step_run_id="sr-1",
            step_id="notify",
            phase="PREPARE",
            kind="ACTION",
            flow_name="Upgrade Flow",
            run_name="Run 7",
            config={
                "destination_id": "3f6b2c1e-0000-4000-8000-0000000000d2",
                "title": "[{{ run.flow_name }}] {{ run.name }}",
                "message": "Prev step said: {{ steps['collect'].summary }}",
            },
            step_outputs={"collect": {"summary": "12 devices ok"}},
            services=WorkerHandlerServices(),
        )

        mock_get_response = MagicMock()
        mock_get_response.status_code = 200
        mock_get_response.json.return_value = {
            "id": "dest-1",
            "type": "email",
            "name": "D",
            "config_json": {},
        }
        mock_post_response = MagicMock()
        mock_post_response.status_code = 201

        with (
            patch("httpx.AsyncClient") as mock_client_class,
            patch(
                "apps.worker.notifications.dispatch_to_destination", new_callable=AsyncMock
            ) as mock_dispatch,
            patch(
                "apps.worker.template_resolver.get_template_resolver",
                new_callable=AsyncMock,
                return_value=TemplateResolver(variables={}),
            ),
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_get_response)
            mock_client.post = AsyncMock(return_value=mock_post_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client

            result = await handler.execute(ctx)

        assert result.success is True
        _, kwargs = mock_dispatch.call_args
        assert kwargs["title"] == "[Upgrade Flow] Run 7"
        assert kwargs["body"] == "Prev step said: 12 devices ok"

    @pytest.mark.asyncio
    async def test_a_custom_title_that_fails_to_render_is_reported_in_the_step_log(self, handler):
        """The default title replaces it; the custom message is kept; the step log says why."""
        from unittest.mock import AsyncMock

        from apps.worker.output_sink import reset_step_emit_progress, set_step_emit_progress
        from apps.worker.step_handlers.services import WorkerHandlerServices
        from packages.core.templates.resolver import TemplateResolver
        from tests.conftest import make_handler_context

        ctx = make_handler_context(
            run_id="run-1",
            flow_id="flow-1",
            step_run_id="sr-1",
            step_id="notify",
            phase="PREPARE",
            kind="ACTION",
            flow_name="Upgrade Flow",
            run_name="Run 7",
            config={
                "destination_id": "3f6b2c1e-0000-4000-8000-0000000000d2",
                "title": "[{{ run.flow_name ]",  # does not parse
                "message": "Done: {{ run.name }}",
            },
            services=WorkerHandlerServices(),
        )

        mock_get_response = MagicMock()
        mock_get_response.status_code = 200
        mock_get_response.json.return_value = {
            "id": "dest-1",
            "type": "email",
            "name": "D",
            "config_json": {},
        }
        mock_post_response = MagicMock()
        mock_post_response.status_code = 201
        emit = AsyncMock(return_value=True)
        emit_tokens = set_step_emit_progress(emit)

        try:
            with (
                patch("httpx.AsyncClient") as mock_client_class,
                patch(
                    "apps.worker.notifications.dispatch_to_destination", new_callable=AsyncMock
                ) as mock_dispatch,
                patch(
                    "apps.worker.template_resolver.get_template_resolver",
                    new_callable=AsyncMock,
                    return_value=TemplateResolver(variables={}),
                ),
            ):
                mock_client = AsyncMock()
                mock_client.get = AsyncMock(return_value=mock_get_response)
                mock_client.post = AsyncMock(return_value=mock_post_response)
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=None)
                mock_client_class.return_value = mock_client

                result = await handler.execute(ctx)
        finally:
            reset_step_emit_progress(emit_tokens)

        assert result.success is True
        _, kwargs = mock_dispatch.call_args
        assert kwargs["title"] == "Hegemony: Upgrade Flow / Run 7"
        assert kwargs["body"] == "Done: Run 7"
        [(message, device_id, attrs)] = [call.args for call in emit.await_args_list]
        assert message.startswith(
            "The notification title template failed to render, so the default title was "
            "used instead: "
        )
        assert device_id is None
        assert attrs == {"notification_template_error": "title"}

    @pytest.mark.asyncio
    async def test_notification_records_failure_event(self, handler, mock_context):
        """Test handler emits a failure event when dispatch fails."""
        from unittest.mock import AsyncMock

        mock_context.config = {
            "destination_id": "3f6b2c1e-0000-4000-8000-0000000000d1",
            "title": "Test Title",
            "message": "Test message body",
        }

        mock_get_response = MagicMock()
        mock_get_response.status_code = 200
        mock_get_response.json.return_value = {
            "id": "3f6b2c1e-0000-4000-8000-0000000000d1",
            "type": "email",
            "name": "Test Dest",
            "config_json": {"to": "test@example.com"},
        }
        mock_post_response = MagicMock()
        mock_post_response.status_code = 201

        with (
            patch("httpx.AsyncClient") as mock_client_class,
            patch(
                "apps.worker.notifications.dispatch_to_destination",
                new_callable=AsyncMock,
                side_effect=RuntimeError("SMTP connection failed"),
            ) as mock_dispatch,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_get_response)
            mock_client.post = AsyncMock(return_value=mock_post_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client

            result = await handler.execute(mock_context)

        assert result.success is False
        assert "failed" in result.summary.lower()
        mock_dispatch.assert_called_once()
        mock_client.post.assert_called_once()

    @pytest.mark.asyncio
    async def test_notification_destination_not_found(self, handler, mock_context):
        """Test handler fails when destination is not found."""
        mock_context.config = {
            "destination_id": "invalid-uuid",
            "message": "Test",
        }

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("httpx.AsyncClient") as mock_client_class:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client

            result = await handler.execute(mock_context)

        assert result.success is False
        assert "not found" in result.error.lower() or "invalid" in result.summary.lower()

    @pytest.mark.asyncio
    async def test_literal_title_message_render_unchanged(self, handler, mock_context):
        """Literal title/message (no template syntax) render to themselves."""
        mock_context.config = {
            "destination_id": "3f6b2c1e-0000-4000-8000-0000000000d1",
            "title": "Upgrade on router-A",
            "message": "Starting upgrade to version 17.9.4",
        }
        mock_context.params = {}

        mock_get_response = MagicMock()
        mock_get_response.status_code = 200
        mock_get_response.json.return_value = {
            "id": "3f6b2c1e-0000-4000-8000-0000000000d1",
            "type": "email",
            "name": "Test Dest",
            "config_json": {"to": "test@example.com"},
        }

        with (
            patch("httpx.AsyncClient") as mock_client_class,
            patch(
                "apps.worker.notifications.dispatch_to_destination", new_callable=AsyncMock
            ) as mock_dispatch,
        ):
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_get_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client

            result = await handler.execute(mock_context)

            # Verify dispatch was called with pre-resolved values
            call_args = mock_dispatch.call_args
            assert call_args.kwargs["title"] == "Upgrade on router-A"
            assert call_args.kwargs["body"] == "Starting upgrade to version 17.9.4"

        assert result.success is True

    @pytest.mark.asyncio
    async def test_api_failure_response(self, handler, mock_context):
        """Test handler handles API failure response."""
        mock_context.config = {
            "destination_id": "3f6b2c1e-0000-4000-8000-0000000000d1",
            "message": "Test",
        }

        mock_response = MagicMock()
        mock_response.status_code = 500

        with patch("httpx.AsyncClient") as mock_client_class:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client

            result = await handler.execute(mock_context)

        assert result.success is False
        assert "API error" in result.error or "fetch" in result.summary.lower()

    @pytest.mark.asyncio
    async def test_timeout_handling(self, handler, mock_context):
        """Test handler handles timeout gracefully."""
        import httpx

        mock_context.config = {
            "destination_id": "3f6b2c1e-0000-4000-8000-0000000000d1",
            "message": "Test",
        }

        with patch("httpx.AsyncClient") as mock_client_class:
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(side_effect=httpx.TimeoutException("timeout"))
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client_class.return_value = mock_client

            result = await handler.execute(mock_context)

        assert result.success is False
        assert "timeout" in result.error.lower()

    def test_handler_registration(self):
        """Test that SendNotificationHandler is properly registered."""
        from apps.worker.handler_registry import handler_registry

        handler = handler_registry.get_instance("flow.notify")
        assert handler is not None
        assert handler.handler_id == "flow.notify"

    def test_handler_supported_kinds(self):
        """Test handler supports ACTION kind."""
        from hegemony_steps_flow import SendNotificationHandler
        from packages.core.enums import StepKind

        handler = SendNotificationHandler()
        assert StepKind.ACTION in handler.supported_kinds


# ==============================================================================
# Tests for notifications/format.py
# ==============================================================================


class TestFormatNotificationMessage:
    """Tests for format_notification_message function."""

    @pytest.fixture
    def mock_run(self):
        """Create a mock run context dict for testing."""
        return {
            "id": "run-uuid-123",
            "name": "Test Run",
            "flow_name": "Upgrade Flow",
            "flow_version": 2,
            "status": "running",
            "started_at": datetime(2025, 1, 15, 10, 30, 0, tzinfo=UTC),
            "finished_at": None,
            "error_message": None,
            "failed_at_step_id": None,
            "display_targets_json": None,
        }

    @pytest.fixture
    def mock_approval(self):
        """Create a mock approval context dict for testing."""
        return {
            "title": "Approve deployment",
            "message": "Please approve this change",
            "status": "pending",
            "decided_by": None,
            "decision_comment": None,
        }

    def test_format_with_run_only(self, mock_run):
        """Test formatting notification with run context only."""
        from apps.worker.notifications.format import format_notification_message

        title, body = format_notification_message("run.started", run_context=mock_run)

        assert title == "Hegemony: Upgrade Flow / Test Run"
        assert "Event: Run Started" in body
        assert "Run ID: run-uuid-123" in body
        assert "Run Name: Test Run" in body
        assert "Flow: Upgrade Flow (v2)" in body
        assert "Status: running" in body
        assert "Started:" in body
        assert "/runs/run-uuid-123" in body

    def test_format_without_context(self):
        """Test formatting notification without run or approval."""
        from apps.worker.notifications.format import format_notification_message

        title, body = format_notification_message("system.alert")

        assert title == "Hegemony Notification"
        assert "Event: System Alert" in body

    def test_format_with_run_error(self, mock_run):
        """Test formatting notification with error info."""
        from apps.worker.notifications.format import format_notification_message

        mock_run["status"] = "failed"
        mock_run["error_message"] = "Connection timeout to device"
        mock_run["failed_at_step_id"] = "step-collect-evidence"

        title, body = format_notification_message("run.failed", run_context=mock_run)

        assert "Error: Connection timeout to device" in body
        assert "Failed at step: step-collect-evidence" in body

    def test_format_with_run_finished(self, mock_run):
        """Test formatting notification with finished timestamp."""
        from apps.worker.notifications.format import format_notification_message

        mock_run["status"] = "completed"
        mock_run["finished_at"] = datetime(2025, 1, 15, 11, 0, 0, tzinfo=UTC)

        title, body = format_notification_message("run.completed", run_context=mock_run)

        assert "Finished:" in body
        assert "2025-01-15" in body

    def test_format_with_display_targets(self, mock_run):
        """Test formatting notification with target info."""
        from apps.worker.notifications.format import format_notification_message

        mock_run["display_targets_json"] = {
            "primary": ["router-A", "router-B"],
            "backup": "router-C",
        }

        title, body = format_notification_message("run.started", run_context=mock_run)

        assert "Targets:" in body
        assert "primary: router-A, router-B" in body
        assert "backup: router-C" in body

    def test_format_with_approval_context(self, mock_run, mock_approval):
        """Test formatting approval notification context."""
        from apps.worker.notifications.format import format_notification_message

        title, body = format_notification_message(
            "approval.requested", run_context=mock_run, approval_context=mock_approval
        )

        assert title == "Hegemony: Upgrade Flow / Test Run"
        assert "=== Approval Request ===" in body
        assert "Title: Approve deployment" in body
        assert "Message: Please approve this change" in body
        assert "Status: pending" in body

    def test_format_with_approval_decided(self, mock_approval):
        """Test formatting notification with decided approval."""
        from apps.worker.notifications.format import format_notification_message

        mock_approval["status"] = "approved"
        mock_approval["decided_by"] = "admin@example.com"
        mock_approval["decision_comment"] = "Looks good to me"

        title, body = format_notification_message(
            "approval.approved", approval_context=mock_approval
        )

        assert "Status: approved" in body
        assert "Decided by: admin@example.com" in body
        assert "Comment: Looks good to me" in body

    def test_format_with_run_and_approval(self, mock_run, mock_approval):
        """Test formatting notification with both run and approval."""
        from apps.worker.notifications.format import format_notification_message

        title, body = format_notification_message(
            "approval.requested", run_context=mock_run, approval_context=mock_approval
        )

        assert "Hegemony: Upgrade Flow / Test Run" in title
        assert "=== Run Details ===" in body
        assert "=== Approval Request ===" in body

    def test_format_approval_with_custom_templates(self, mock_run, mock_approval, monkeypatch):
        """Test approval notifications render custom Jinja templates."""
        from apps.worker.notifications.format import format_notification_message
        from packages.core.settings import reset_settings

        monkeypatch.setenv("HEGEMONY_UI_BASE_URL", "http://localhost:5173")
        reset_settings()

        mock_approval["notification_templates"] = {
            "title": "{{ approval.title }} :: {{ event }}",
            "body": "{{ run.name }} -> {{ approval.status }} -> {{ ui_base_url }}",
        }

        try:
            title, body = format_notification_message(
                "approval.requested", run_context=mock_run, approval_context=mock_approval
            )
        finally:
            reset_settings()

        assert title == "Approve deployment :: approval.requested"
        assert body == "Test Run -> pending -> http://localhost:5173"

    def test_format_approval_invalid_custom_template_falls_back(
        self, mock_run, mock_approval, caplog
    ):
        """Invalid templates with no defaults fall back to the generic builder."""
        from apps.worker.notifications.format import format_notification_message

        mock_approval["notification_templates"] = {
            "title": "{{ approval.title",
            "body": "custom body",
        }

        title, body = format_notification_message(
            "approval.requested", run_context=mock_run, approval_context=mock_approval
        )

        assert title == "Hegemony: Upgrade Flow / Test Run"
        assert "=== Approval Request ===" in body
        assert "Title: Approve deployment" in body
        assert "Notification template render failed" in caplog.text

    def test_format_approval_uses_injected_default_templates(self, mock_run, mock_approval):
        """Approval notifications render the API-supplied default templates."""
        from apps.worker.notifications.format import format_notification_message

        mock_approval["default_notification_templates"] = {
            "title": "Default: {{ run.name }}",
            "body": "Approval {{ approval.title }} is {{ approval.status }}",
        }

        title, body = format_notification_message(
            "approval.requested", run_context=mock_run, approval_context=mock_approval
        )

        assert title == "Default: Test Run"
        assert body == "Approval Approve deployment is pending"

    def test_format_approval_override_beats_injected_default(self, mock_run, mock_approval):
        """Per-node overrides take precedence over the injected defaults."""
        from apps.worker.notifications.format import format_notification_message

        mock_approval["default_notification_templates"] = {
            "title": "Default title",
            "body": "Default body",
        }
        mock_approval["notification_templates"] = {
            "title": "Override {{ approval.title }}",
            "body": "Override body",
        }

        title, body = format_notification_message(
            "approval.requested", run_context=mock_run, approval_context=mock_approval
        )

        assert title == "Override Approve deployment"
        assert body == "Override body"

    def test_format_approval_invalid_override_falls_back_to_injected_default(
        self, mock_run, mock_approval, caplog
    ):
        """An invalid override part falls back to the injected default for that part only."""
        from apps.worker.notifications.format import format_notification_message

        mock_approval["default_notification_templates"] = {
            "title": "Default: {{ run.name }}",
            "body": "Default body",
        }
        mock_approval["notification_templates"] = {
            "title": "{{ approval.title",  # invalid Jinja
            "body": "Override body for {{ approval.title }}",
        }

        title, body = format_notification_message(
            "approval.requested", run_context=mock_run, approval_context=mock_approval
        )

        assert title == "Default: Test Run"
        assert body == "Override body for Approve deployment"
        assert "Notification template render failed" in caplog.text

    def test_format_approval_full_scope_resolves_vars_and_event(self, mock_run, mock_approval):
        """With a resolver, one render pass resolves vars and event fields."""
        from apps.worker.notifications.format import format_notification_message
        from packages.core.templates.resolver import TemplateResolver

        resolver = TemplateResolver(variables={"TEAM": "neteng", "CHANNEL": "ops-room"})

        mock_approval["notification_templates"] = {
            "title": "{{ approval.title }} for {{ vars.TEAM }}",
            "body": "channel={{ vars.CHANNEL }} run={{ run.name }}",
        }

        title, body = format_notification_message(
            "approval.requested",
            run_context=mock_run,
            approval_context=mock_approval,
            resolver=resolver,
        )

        assert title == "Approve deployment for neteng"
        assert body == "channel=ops-room run=Test Run"

    def test_format_approval_template_cannot_read_worker_env(
        self, mock_run, mock_approval, monkeypatch
    ):
        """An org's template using env() is refused and never leaks the worker's value."""
        from apps.worker.notifications.format import format_notification_message
        from packages.core.templates.resolver import TemplateResolver

        monkeypatch.setenv("HEGEMONY_TEST_CHANNEL", "ops-room")
        resolver = TemplateResolver(variables={"TEAM": "neteng"})

        mock_approval["notification_templates"] = {
            "title": "{{ approval.title }} for {{ vars.TEAM }}",
            "body": "channel={{ env('HEGEMONY_TEST_CHANNEL') }} run={{ run.name }}",
        }

        title, body = format_notification_message(
            "approval.requested",
            run_context=mock_run,
            approval_context=mock_approval,
            resolver=resolver,
        )

        assert "ops-room" not in title
        assert "ops-room" not in body

    def test_format_run_event_renders_supplied_default_template(self, mock_run):
        """Run events render the flow notification default templates (no approval)."""
        from apps.worker.notifications.format import format_notification_message

        title, body = format_notification_message(
            "run.completed",
            run_context=mock_run,
            default_notification_templates={
                "title": "{{ run.flow_name }} {{ event }}",
                "body": "{{ run.name }} is {{ run.status }}",
            },
        )

        assert title == "Upgrade Flow run.completed"
        assert body == "Test Run is running"

    def test_format_run_event_override_beats_default(self, mock_run):
        """A per-flow override takes precedence over the default template."""
        from apps.worker.notifications.format import format_notification_message

        title, body = format_notification_message(
            "run.completed",
            run_context=mock_run,
            notification_templates={"title": "OVR {{ run.name }}", "body": "ovr"},
            default_notification_templates={"title": "def", "body": "def"},
        )

        assert title == "OVR Test Run"
        assert body == "ovr"

    def test_format_run_event_override_failing_on_one_part_keeps_the_other(self, mock_run):
        """Only the part whose override failed falls back, and the failure is reported."""
        from apps.worker.notifications.format import format_notification_message

        template_errors: dict[str, str] = {}
        title, body = format_notification_message(
            "notification.sent",
            run_context=mock_run,
            notification_templates={"title": "{{ run.name", "body": "Custom {{ run.name }}"},
            default_notification_templates={"title": "Default {{ run.name }}", "body": "def"},
            template_errors=template_errors,
        )

        assert title == "Default Test Run"
        assert body == "Custom Test Run"
        assert list(template_errors) == ["title"]
        assert "end of print statement" in template_errors["title"]

    def test_format_run_event_reports_every_failed_override(self, mock_run):
        from apps.worker.notifications.format import format_notification_message

        template_errors: dict[str, str] = {}
        title, body = format_notification_message(
            "notification.sent",
            run_context=mock_run,
            notification_templates={"title": "{% if %}", "body": "{{ run.name | nofilter }}"},
            default_notification_templates={"title": "def title", "body": "def body"},
            template_errors=template_errors,
        )

        assert (title, body) == ("def title", "def body")
        assert set(template_errors) == {"title", "body"}

    def test_format_run_event_override_that_renders_reports_nothing(self, mock_run):
        from apps.worker.notifications.format import format_notification_message

        template_errors: dict[str, str] = {}
        format_notification_message(
            "notification.sent",
            run_context=mock_run,
            notification_templates={"title": "T {{ run.name }}"},
            default_notification_templates={"title": "def", "body": "def"},
            template_errors=template_errors,
        )

        assert template_errors == {}

    def test_format_with_extra_context(self, mock_run):
        """Test formatting notification with extra context dict."""
        from apps.worker.notifications.format import format_notification_message

        extra = {
            "device_count": 5,
            "estimated_duration": "15 minutes",
        }

        title, body = format_notification_message("run.started", run_context=mock_run, extra=extra)

        assert "=== Additional Info ===" in body
        assert "device_count: 5" in body
        assert "estimated_duration: 15 minutes" in body

    def test_format_with_status_no_value_attr(self, mock_run):
        """Test formatting when status is a plain string."""
        from apps.worker.notifications.format import format_notification_message

        # mock_run already has status as a plain string
        title, body = format_notification_message("run.started", run_context=mock_run)

        assert "Status: running" in body

    def test_event_display_formatting(self):
        """Test various event name formatting."""
        from apps.worker.notifications.format import format_notification_message

        # Test dot-separated event
        _, body = format_notification_message("run.step.completed")
        assert "Event: Run Step Completed" in body

        # Test underscore-separated event
        _, body = format_notification_message("run_started")
        assert "Event: Run Started" in body

        # Test mixed event
        _, body = format_notification_message("run.step_failed")
        assert "Event: Run Step Failed" in body

    def test_custom_ui_base_url(self, mock_run):
        """Test using custom UI base URL from environment."""
        from apps.worker.notifications.format import format_notification_message
        from packages.core.settings import reset_settings

        with patch.dict(os.environ, {"HEGEMONY_UI_BASE_URL": "https://hegemony.example.com"}):
            reset_settings()
            try:
                title, body = format_notification_message("run.started", run_context=mock_run)
            finally:
                reset_settings()

        assert "https://hegemony.example.com/runs/run-uuid-123" in body


def test_an_oversized_notification_override_falls_back_to_the_default():
    """An override that would build an oversized value renders the default instead."""
    import tracemalloc

    from apps.worker.notifications.format import format_notification_message
    from packages.core.templates import TemplateResolver

    errors: dict[str, str] = {}
    tracemalloc.start()
    title, _ = format_notification_message(
        "run.started",
        run_context={"id": "r1", "name": "Nightly", "flow_name": "Backup", "status": "running"},
        resolver=TemplateResolver(),
        notification_templates={"title": "{{ 'x' * 10**10 }}"},
        default_notification_templates={"title": "{{ run.name }} started", "body": "-"},
        template_errors=errors,
    )
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert title == "Nightly started"
    assert "template size limit" in errors["title"]
    assert peak < 64 * 1024 * 1024


class TestSpliceDestinationMessage:
    """A destination's ``{{ title }}`` / ``{{ body }}`` wrapping, spliced in one pass."""

    def test_placeholders_take_the_title_and_body(self):
        from apps.worker.notifications.format import splice_destination_message

        out = splice_destination_message(
            "[P] {{title}} | {{  body  }} | {{ title }}", title="Run ok", body="All done"
        )

        assert out == "[P] Run ok | All done | Run ok"

    def test_a_title_with_a_body_placeholder_stays_literal(self):
        from apps.worker.notifications.format import splice_destination_message

        out = splice_destination_message(
            "{{ title }}: {{ body }}", title="Use {{ body }} in a template", body="BODY"
        )

        assert out == "Use {{ body }} in a template: BODY"

    def test_a_body_with_a_title_placeholder_stays_literal(self):
        from apps.worker.notifications.format import splice_destination_message

        out = splice_destination_message(
            "{{ body }} / {{ title }}", title="TITLE", body="write {{ title }} here"
        )

        assert out == "write {{ title }} here / TITLE"

    def test_json_strings_are_escaped(self):
        from apps.worker.notifications.format import splice_destination_message

        out = splice_destination_message(
            '{"t": "{{ title }}", "b": "{{ body }}"}',
            title='say "{{ body }}"',
            body="line1\nline2",
            escape_json_strings=True,
        )

        assert json.loads(out) == {"t": 'say "{{ body }}"', "b": "line1\nline2"}


class TestFormatTestMessage:
    """Tests for format_test_message function."""

    def test_format_test_message_structure(self):
        """Test test message has correct structure."""
        from apps.worker.notifications.format import format_test_message

        title, body = format_test_message()

        assert title == "Hegemony: Test Notification"
        assert "This is a test notification from Hegemony" in body
        assert "notification destination is configured correctly" in body
        assert "Timestamp:" in body

    def test_format_test_message_has_timestamp(self):
        """Test test message includes current timestamp."""
        from apps.worker.notifications.format import format_test_message

        _, body = format_test_message()

        # Check timestamp format (ISO 8601 with Z suffix)
        import re

        timestamp_pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
        assert re.search(timestamp_pattern, body) is not None
        assert "Z" in body  # UTC marker


class TestGetUiBaseUrl:
    """Tests for _get_ui_base_url helper."""

    def test_default_url(self):
        """Test default UI base URL."""
        from apps.worker.notifications.format import _get_ui_base_url
        from packages.core.settings import reset_settings

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HEGEMONY_UI_BASE_URL", None)
            os.environ.pop("HEGEMONY_UI_PUBLIC_URL", None)
            reset_settings()
            try:
                url = _get_ui_base_url()
            finally:
                reset_settings()
            assert url == "http://localhost:5173"

    def test_custom_url(self):
        """Test custom UI base URL from environment."""
        from apps.worker.notifications.format import _get_ui_base_url
        from packages.core.settings import reset_settings

        with patch.dict(os.environ, {"HEGEMONY_UI_BASE_URL": "https://prod.example.com"}):
            reset_settings()
            try:
                url = _get_ui_base_url()
            finally:
                reset_settings()
            assert url == "https://prod.example.com"

    def test_falls_back_to_ui_public_url(self):
        """A deployment that sets only the UI's public address gets working links."""
        from apps.worker.notifications.format import _get_ui_base_url
        from packages.core.settings import reset_settings

        with patch.dict(os.environ, {"HEGEMONY_UI_PUBLIC_URL": "https://hegemony.example.com/"}):
            os.environ.pop("HEGEMONY_UI_BASE_URL", None)
            reset_settings()
            try:
                url = _get_ui_base_url()
            finally:
                reset_settings()
            assert url == "https://hegemony.example.com"

    def test_ui_base_url_wins_over_ui_public_url(self):
        """An explicit HEGEMONY_UI_BASE_URL is used even when the public URL is set."""
        from apps.worker.notifications.format import _get_ui_base_url
        from packages.core.settings import reset_settings

        with patch.dict(
            os.environ,
            {
                "HEGEMONY_UI_BASE_URL": "https://links.example.com",
                "HEGEMONY_UI_PUBLIC_URL": "https://hegemony.example.com",
            },
        ):
            reset_settings()
            try:
                url = _get_ui_base_url()
            finally:
                reset_settings()
            assert url == "https://links.example.com"
