# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Integration tests for webhook API endpoints.

Tests cover:
- List webhooks (GET /webhooks)
- Get webhook (GET /webhooks/{id})
- Create webhook (POST /webhooks)
- Update webhook (PATCH /webhooks/{id})
- Delete webhook (DELETE /webhooks/{id})
- Restore webhook (POST /webhooks/{id}/restore)
- Permanent delete (DELETE /webhooks/{id}/permanent)
- Test webhook (POST /webhooks/{id}/test)
- List deliveries (GET /webhooks/{id}/deliveries)
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import (
    FlowDefinition,
    FlowDefinitionVersion,
    Secret as SecretModel,
    WebhookEndpoint as WebhookEndpointModel,
)
from apps.api.routers.webhooks import (
    create_webhook,
    delete_webhook,
    get_webhook,
    list_deliveries,
    list_webhooks,
    permanent_delete_webhook,
    restore_webhook,
    update_webhook,
    validate_webhook,
)
from apps.api.schemas import WebhookEndpointCreate, WebhookEndpointUpdate
from packages.core.enums import (
    WebhookAuthMode,
)
from tests.tenancy_helpers import DEFAULT_ORG_CTX

# ==============================================================================
# Fixtures
# ==============================================================================


def _http_request(auth_method: str | None = "jwt"):
    """A bare request, as the route receives it after the RBAC middleware."""
    from starlette.requests import Request

    request = Request({"type": "http", "method": "PATCH", "path": "/webhooks/x", "headers": []})
    request.state.auth_method = auth_method
    return request


@pytest.fixture
def mock_principal():
    """Create a mock principal for testing."""
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["admin", "operator", "viewer"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest_asyncio.fixture
async def sample_flow(db_session: AsyncSession):
    """Create a sample flow for testing."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Test Flow",
        definition_json={
            "nodes": [],
            "edges": [],
            "target_roles": [],
            "inputs": {},
        },
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()
    await db_session.refresh(flow)
    return flow


@pytest_asyncio.fixture
async def sample_secret(db_session: AsyncSession):
    """Create a sample secret for HMAC signing."""
    secret = SecretModel(
        id=uuid4(),
        name="webhook-hmac-secret",
        folder="hegemony/webhooks/hmac-key",
    )
    db_session.add(secret)
    await db_session.commit()
    await db_session.refresh(secret)
    return secret


@pytest_asyncio.fixture
async def sample_webhook(
    db_session: AsyncSession,
    sample_flow: FlowDefinition,
    sample_secret: SecretModel,
):
    """Create a sample webhook endpoint."""
    endpoint = WebhookEndpointModel(
        id=uuid4(),
        name="Test Webhook",
        description="Test webhook for unit tests",
        enabled=True,
        path_token="test-token-abc123",
        secret_id=sample_secret.id,
        auth_mode=WebhookAuthMode.HMAC_SHA256,
        replay_window_seconds=300,
        rate_limit_per_minute=60,
        flow_id=sample_flow.id,
        created_at=datetime.now(UTC),
        created_by="fixture",
    )
    db_session.add(endpoint)
    await db_session.commit()
    await db_session.refresh(endpoint)
    return endpoint


# ==============================================================================
# List Webhooks
# ==============================================================================


class TestListWebhooks:
    """Tests for GET /webhooks."""

    @pytest.mark.asyncio
    async def test_list_empty(self, db_session: AsyncSession):
        result = await list_webhooks(org=DEFAULT_ORG_CTX, db=db_session)
        assert result == []

    @pytest.mark.asyncio
    async def test_list_with_webhooks(
        self, db_session: AsyncSession, sample_webhook: WebhookEndpointModel
    ):
        result = await list_webhooks(org=DEFAULT_ORG_CTX, db=db_session)
        assert len(result) == 1
        assert result[0].id == sample_webhook.id
        assert result[0].name == sample_webhook.name
        assert result[0].flow_id == sample_webhook.flow_id
        assert result[0].flow_name == "Test Flow"
        assert result[0].flow_version == sample_webhook.flow_version

    @pytest.mark.asyncio
    async def test_list_excludes_deleted(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
    ):
        sample_webhook.deleted_at = datetime.now(UTC)
        await db_session.commit()

        result = await list_webhooks(org=DEFAULT_ORG_CTX, db=db_session)
        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_list_include_deleted(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
    ):
        sample_webhook.deleted_at = datetime.now(UTC)
        await db_session.commit()

        result = await list_webhooks(org=DEFAULT_ORG_CTX, db=db_session, include_deleted=True)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_list_include_deleted_returns_active_and_deleted(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        sample_secret: SecretModel,
    ):
        active_endpoint = WebhookEndpointModel(
            id=uuid4(),
            name="Active Webhook",
            description="Active endpoint",
            enabled=True,
            path_token="active-token-abc123",
            secret_id=sample_secret.id,
            auth_mode=WebhookAuthMode.HMAC_SHA256,
            replay_window_seconds=300,
            rate_limit_per_minute=60,
            flow_id=sample_flow.id,
            created_at=datetime.now(UTC),
            created_by="fixture",
        )
        deleted_endpoint = WebhookEndpointModel(
            id=uuid4(),
            name="Deleted Webhook",
            description="Deleted endpoint",
            enabled=True,
            path_token="deleted-token-abc123",
            secret_id=sample_secret.id,
            auth_mode=WebhookAuthMode.HMAC_SHA256,
            replay_window_seconds=300,
            rate_limit_per_minute=60,
            flow_id=sample_flow.id,
            created_at=datetime.now(UTC),
            created_by="fixture",
            deleted_at=datetime.now(UTC),
        )
        db_session.add_all([active_endpoint, deleted_endpoint])
        await db_session.commit()

        result = await list_webhooks(org=DEFAULT_ORG_CTX, db=db_session, include_deleted=True)
        returned_ids = {item.id for item in result}
        assert active_endpoint.id in returned_ids
        assert deleted_endpoint.id in returned_ids


# ==============================================================================
# Get Webhook
# ==============================================================================


class TestGetWebhook:
    """Tests for GET /webhooks/{id}."""

    @pytest.mark.asyncio
    async def test_get_existing(
        self, db_session: AsyncSession, sample_webhook: WebhookEndpointModel
    ):
        result = await get_webhook(webhook_id=sample_webhook.id, org=DEFAULT_ORG_CTX, db=db_session)
        assert result.id == sample_webhook.id
        assert result.name == sample_webhook.name

    @pytest.mark.asyncio
    async def test_get_nonexistent(self, db_session: AsyncSession):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await get_webhook(webhook_id=uuid4(), org=DEFAULT_ORG_CTX, db=db_session)
        assert exc.value.status_code == 404


# ==============================================================================
# Create Webhook
# ==============================================================================


class TestCreateWebhook:
    """Tests for POST /webhooks."""

    @pytest.mark.asyncio
    async def test_create_webhook(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        sample_secret: SecretModel,
        mock_principal: Principal,
    ):
        request = WebhookEndpointCreate(
            name="New Webhook",
            flow_id=sample_flow.id,
            secret_id=sample_secret.id,
            auth_mode=WebhookAuthMode.HMAC_SHA256,
        )
        result = await create_webhook(
            request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.name == "New Webhook"
        assert result.path_token is not None
        assert len(result.path_token) > 20
        assert result.flow_id == sample_flow.id
        assert result.flow_name == sample_flow.name
        assert result.flow_version is None
        assert result.created_by == "test-user-123"

    @pytest.mark.asyncio
    async def test_create_webhook_with_pinned_flow_version(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        sample_secret: SecretModel,
        mock_principal: Principal,
    ):
        db_session.add(
            FlowDefinitionVersion(
                flow_id=sample_flow.id,
                version=2,
                definition_json={"graph": {"nodes": [], "edges": []}, "inputs": {}},
                created_by="tests",
            )
        )
        await db_session.commit()

        request = WebhookEndpointCreate(
            name="Pinned Version Webhook",
            flow_id=sample_flow.id,
            secret_id=sample_secret.id,
            auth_mode=WebhookAuthMode.HMAC_SHA256,
            flow_version=2,
        )
        result = await create_webhook(
            request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.flow_version == 2

    @pytest.mark.asyncio
    async def test_create_invalid_flow(
        self,
        db_session: AsyncSession,
        sample_secret: SecretModel,
        mock_principal: Principal,
    ):
        from fastapi import HTTPException

        request = WebhookEndpointCreate(
            name="Bad Webhook",
            flow_id=uuid4(),
            secret_id=sample_secret.id,
        )
        with pytest.raises(HTTPException) as exc:
            await create_webhook(
                request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_create_rejects_missing_pinned_flow_version(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        sample_secret: SecretModel,
        mock_principal: Principal,
    ):
        request = WebhookEndpointCreate(
            name="Bad Pinned Version Webhook",
            flow_id=sample_flow.id,
            secret_id=sample_secret.id,
            auth_mode=WebhookAuthMode.HMAC_SHA256,
            flow_version=99,
        )
        with pytest.raises(HTTPException) as exc:
            await create_webhook(
                request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_create_webhook_with_flow_target(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        sample_secret: SecretModel,
        mock_principal: Principal,
    ):
        request = WebhookEndpointCreate(
            name="Flow Target Webhook",
            flow_id=sample_flow.id,
            secret_id=sample_secret.id,
            auth_mode=WebhookAuthMode.HMAC_SHA256,
        )
        result = await create_webhook(
            request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.name == "Flow Target Webhook"
        assert result.flow_id == sample_flow.id
        assert result.flow_name == sample_flow.name

    def test_create_webhook_bearer_requires_secret(self):
        with pytest.raises(ValidationError):
            WebhookEndpointCreate(
                name="Bearer Missing Secret",
                flow_id=uuid4(),
                auth_mode=WebhookAuthMode.BEARER,
                secret_id=None,
            )

    def test_create_webhook_hmac_sha512_requires_secret(self):
        with pytest.raises(
            ValidationError, match="secret_id is required when auth_mode is hmac_sha512"
        ):
            WebhookEndpointCreate(
                name="NetBox Missing Secret",
                flow_id=uuid4(),
                auth_mode=WebhookAuthMode.HMAC_SHA512,
                secret_id=None,
            )

    @pytest.mark.asyncio
    async def test_create_webhook_allows_replay_window_zero(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        sample_secret: SecretModel,
        mock_principal: Principal,
    ):
        request = WebhookEndpointCreate(
            name="Replay Disabled Webhook",
            flow_id=sample_flow.id,
            secret_id=sample_secret.id,
            auth_mode=WebhookAuthMode.HMAC_SHA256,
            replay_window_seconds=0,
        )

        result = await create_webhook(
            request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.replay_window_seconds == 0


# ==============================================================================
# Update Webhook
# ==============================================================================


class TestUpdateWebhook:
    """Tests for PATCH /webhooks/{id}."""

    @pytest.mark.asyncio
    async def test_update_name(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        mock_principal: Principal,
    ):
        request = WebhookEndpointUpdate(name="Updated Name")
        result = await update_webhook(
            http_request=_http_request(),
            webhook_id=sample_webhook.id,
            request=request,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        assert result.name == "Updated Name"

    @pytest.mark.asyncio
    async def test_update_flow_version(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        sample_flow: FlowDefinition,
        mock_principal: Principal,
    ):
        db_session.add(
            FlowDefinitionVersion(
                flow_id=sample_flow.id,
                version=2,
                definition_json={"graph": {"nodes": [], "edges": []}, "inputs": {}},
                created_by="tests",
            )
        )
        await db_session.commit()

        request = WebhookEndpointUpdate(flow_version=2)
        result = await update_webhook(
            http_request=_http_request(),
            webhook_id=sample_webhook.id,
            request=request,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        assert result.flow_version == 2

    @pytest.mark.asyncio
    async def test_update_nonexistent(self, db_session: AsyncSession, mock_principal: Principal):
        from fastapi import HTTPException

        request = WebhookEndpointUpdate(name="X")
        with pytest.raises(HTTPException) as exc:
            await update_webhook(
                http_request=_http_request(),
                webhook_id=uuid4(),
                request=request,
                principal=mock_principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_update_secret_with_explicit_flow(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        sample_flow: FlowDefinition,
        sample_secret: SecretModel,
        mock_principal: Principal,
    ):
        """Regression: updating with flow_id should not trigger MissingGreenlet."""
        request = WebhookEndpointUpdate(
            secret_id=sample_secret.id,
            flow_id=sample_flow.id,
        )

        result = await update_webhook(
            http_request=_http_request(),
            webhook_id=sample_webhook.id,
            request=request,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

        assert result.id == sample_webhook.id
        assert result.secret_id == sample_secret.id
        assert result.flow_id == sample_flow.id

    @pytest.mark.asyncio
    async def test_update_flow_id_retargets_endpoint(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        mock_principal: Principal,
    ):
        replacement_flow = FlowDefinition(
            id=uuid4(),
            name="Retargeted Flow",
            definition_json={"nodes": [], "edges": [], "target_roles": [], "inputs": {}},
            committed_version=1,
        )
        db_session.add(replacement_flow)
        await db_session.commit()

        request = WebhookEndpointUpdate(flow_id=replacement_flow.id)
        result = await update_webhook(
            http_request=_http_request(),
            webhook_id=sample_webhook.id,
            request=request,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

        assert result.flow_id == replacement_flow.id
        assert result.flow_name == "Retargeted Flow"

        await db_session.refresh(sample_webhook)
        assert sample_webhook.flow_id == replacement_flow.id

    @pytest.mark.asyncio
    async def test_update_can_clear_nullable_fields(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        mock_principal: Principal,
    ):
        sample_webhook.description = "Will be cleared"
        sample_webhook.allowed_source_ips_json = ["10.0.0.0/8"]
        await db_session.commit()

        request = WebhookEndpointUpdate(
            description=None,
            allowed_source_ips=None,
        )

        result = await update_webhook(
            http_request=_http_request(),
            webhook_id=sample_webhook.id,
            request=request,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

        await db_session.refresh(sample_webhook)
        assert result.description is None
        assert result.allowed_source_ips_json is None
        assert sample_webhook.description is None
        assert sample_webhook.allowed_source_ips_json is None

    @pytest.mark.asyncio
    async def test_update_bearer_rejects_missing_secret(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        mock_principal: Principal,
    ):
        from fastapi import HTTPException

        sample_webhook.auth_mode = WebhookAuthMode.BEARER
        await db_session.commit()

        request = WebhookEndpointUpdate(secret_id=None)
        with pytest.raises(HTTPException) as exc:
            await update_webhook(
                http_request=_http_request(),
                webhook_id=sample_webhook.id,
                request=request,
                principal=mock_principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 422

    @pytest.mark.asyncio
    async def test_update_flow_id_revalidates_existing_pinned_version(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        sample_flow: FlowDefinition,
        mock_principal: Principal,
    ):
        replacement_flow = FlowDefinition(
            id=uuid4(),
            name="Replacement Flow",
            definition_json={"nodes": [], "edges": [], "target_roles": [], "inputs": {}},
            committed_version=1,
        )
        db_session.add(replacement_flow)
        db_session.add(
            FlowDefinitionVersion(
                flow_id=sample_flow.id,
                version=7,
                definition_json={"graph": {"nodes": [], "edges": []}, "inputs": {}},
                created_by="tests",
            )
        )
        sample_webhook.flow_version = 7
        await db_session.commit()

        request = WebhookEndpointUpdate(flow_id=replacement_flow.id)

        with pytest.raises(HTTPException) as exc:
            await update_webhook(
                http_request=_http_request(),
                webhook_id=sample_webhook.id,
                request=request,
                principal=mock_principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )

        assert exc.value.status_code == 404

        await db_session.refresh(sample_webhook)
        assert sample_webhook.flow_id == sample_flow.id


# ==============================================================================
# Delete / Restore / Permanent Delete
# ==============================================================================


class TestDeleteWebhook:
    """Tests for DELETE /webhooks/{id}."""

    @pytest.mark.asyncio
    async def test_soft_delete(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        mock_principal: Principal,
    ):
        await delete_webhook(
            webhook_id=sample_webhook.id,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        await db_session.refresh(sample_webhook)
        assert sample_webhook.deleted_at is not None

    @pytest.mark.asyncio
    async def test_soft_delete_nonexistent(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await delete_webhook(
                webhook_id=uuid4(), principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert exc.value.status_code == 404


class TestRestoreWebhook:
    """Tests for POST /webhooks/{id}/restore."""

    @pytest.mark.asyncio
    async def test_restore_deleted(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        mock_principal: Principal,
    ):
        sample_webhook.deleted_at = datetime.now(UTC)
        await db_session.commit()

        result = await restore_webhook(
            webhook_id=sample_webhook.id,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        assert result.deleted_at is None

    @pytest.mark.asyncio
    async def test_restore_not_deleted(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        mock_principal: Principal,
    ):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await restore_webhook(
                webhook_id=sample_webhook.id,
                principal=mock_principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 400


class TestPermanentDeleteWebhook:
    """Tests for DELETE /webhooks/{id}/permanent."""

    @pytest.mark.asyncio
    async def test_permanent_delete(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        mock_principal: Principal,
    ):
        sample_webhook.deleted_at = datetime.now(UTC)
        await db_session.commit()

        await permanent_delete_webhook(
            webhook_id=sample_webhook.id,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        result = await db_session.get(WebhookEndpointModel, sample_webhook.id)
        assert result is None

    @pytest.mark.asyncio
    async def test_permanent_delete_not_soft_deleted(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
        mock_principal: Principal,
    ):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await permanent_delete_webhook(
                webhook_id=sample_webhook.id,
                principal=mock_principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 400


# ==============================================================================
# Test Webhook (Dry-Run)
# ==============================================================================


class TestTestWebhook:
    """Tests for POST /webhooks/{id}/test."""

    @pytest.mark.asyncio
    async def test_valid_configuration(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
    ):
        result = await validate_webhook(
            webhook_id=sample_webhook.id, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.valid is True
        assert result.checks["flow_exists"] is True
        assert result.checks["secret_resolvable"] is True
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_nonexistent_webhook(self, db_session: AsyncSession):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await validate_webhook(webhook_id=uuid4(), org=DEFAULT_ORG_CTX, db=db_session)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_missing_linked_secret_marks_invalid(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
    ):
        # With FK enforcement, dangling secret_id is invalid.
        # Simulate missing secret by clearing the linked secret.
        sample_webhook.secret_id = None
        await db_session.commit()

        result = await validate_webhook(
            webhook_id=sample_webhook.id, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.valid is False
        assert result.checks["secret_resolvable"] is False
        assert any(
            "hmac secret" in message.lower() and "configured" in message.lower()
            for message in result.errors
        )

    @pytest.mark.asyncio
    async def test_no_flow_reports_single_no_flow_error(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
    ):
        sample_webhook.flow_id = None
        await db_session.commit()

        result = await validate_webhook(
            webhook_id=sample_webhook.id, org=DEFAULT_ORG_CTX, db=db_session
        )

        assert result.valid is False
        assert result.checks["flow_exists"] is False
        assert result.errors.count("No flow linked") == 1

    @pytest.mark.asyncio
    async def test_missing_flow_reports_single_missing_flow_error(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
    ):
        # With FK enforcement, dangling flow_id is invalid.
        # Simulate a missing/invalid link by soft-deleting the linked flow.
        flow = await db_session.get(FlowDefinition, sample_webhook.flow_id)
        assert flow is not None
        flow.deleted_at = datetime.now(UTC)
        await db_session.commit()

        result = await validate_webhook(
            webhook_id=sample_webhook.id, org=DEFAULT_ORG_CTX, db=db_session
        )

        assert result.valid is False
        assert result.checks["flow_exists"] is False
        assert result.errors.count("Linked flow was not found or deleted") == 1


# ==============================================================================
# List Deliveries
# ==============================================================================


class TestListDeliveries:
    """Tests for GET /webhooks/{id}/deliveries."""

    @pytest.mark.asyncio
    async def test_list_empty(
        self,
        db_session: AsyncSession,
        sample_webhook: WebhookEndpointModel,
    ):
        result = await list_deliveries(
            webhook_id=sample_webhook.id, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_list_nonexistent_webhook(self, db_session: AsyncSession):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await list_deliveries(webhook_id=uuid4(), org=DEFAULT_ORG_CTX, db=db_session)
        assert exc.value.status_code == 404


# ==============================================================================
# Changing an endpoint's secret through PATCH takes rotate-secret's authority
# ==============================================================================


def _editor_org_ctx():
    from dataclasses import replace

    return replace(DEFAULT_ORG_CTX, role="editor", is_platform_admin=False)


@pytest.fixture
def editor_principal() -> Principal:
    return Principal(
        sub="editor-1",
        username="editor",
        email=None,
        realm_roles=[],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest_asyncio.fixture
async def other_secret(db_session: AsyncSession):
    """A second secret, for re-pointing an endpoint away from ``sample_secret``."""
    secret = SecretModel(id=uuid4(), name="webhook-other-secret", folder="hegemony/webhooks/other")
    db_session.add(secret)
    await db_session.commit()
    await db_session.refresh(secret)
    return secret


class TestUpdateSecretAuthority:
    """``PATCH /webhooks/{id}`` is ``webhook:manage`` (editor). Changing ``secret_id`` must
    pass the endpoint's rotate-secret route as the middleware would: its policy (route and
    action overrides included) and its step-up, with refusals audited."""

    @pytest.fixture(autouse=True)
    def denials(self, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
        from apps.api.routers import webhooks

        recorded: list[dict] = []

        async def record(request, rule, **kwargs):
            recorded.append({"rule": rule, **kwargs})

        monkeypatch.setattr(webhooks, "record_access_denied", record)
        return recorded

    @staticmethod
    def _rule(monkeypatch: pytest.MonkeyPatch, **fields):
        """Make the rotate-secret route's effective rule this one (an override's result)."""
        from apps.api.auth.permissions import RoutePermission
        from apps.api.routers import webhooks

        rule = RoutePermission(
            path_pattern="/webhooks/{webhook_id}/rotate-secret",
            action="webhook:rotate_secret",
            **fields,
        )
        monkeypatch.setattr(webhooks, "lookup_permission", lambda method, path: rule)
        return rule

    @staticmethod
    async def _change(db_session, webhook, secret, principal, org, auth_method="jwt"):
        return await update_webhook(
            webhook_id=webhook.id,
            request=WebhookEndpointUpdate(secret_id=secret.id),
            principal=principal,
            org=org,
            http_request=_http_request(auth_method),
            db=db_session,
        )

    @pytest.mark.asyncio
    async def test_an_editor_cannot_point_the_endpoint_at_another_secret(
        self, db_session, sample_webhook, other_secret, editor_principal, denials
    ):
        before = sample_webhook.secret_id
        with pytest.raises(HTTPException) as exc:
            await self._change(
                db_session, sample_webhook, other_secret, editor_principal, _editor_org_ctx()
            )
        assert exc.value.status_code == 403
        assert "webhook:rotate_secret" in str(exc.value.detail)
        await db_session.refresh(sample_webhook)
        assert sample_webhook.secret_id == before
        # Audited like the middleware's refusals: authz.denied for the caller's org.
        assert [d["status_code"] for d in denials] == [403]
        assert denials[0]["reason"] == "webhook_secret_change"
        assert denials[0]["org_id"] == DEFAULT_ORG_CTX.org_id
        assert denials[0]["required_roles"] == frozenset({"admin"})

    @pytest.mark.asyncio
    async def test_an_editor_may_send_the_unchanged_secret_with_other_edits(
        self, db_session, sample_webhook, editor_principal, denials
    ):
        """An edit form sends the whole endpoint back; the same secret is no change."""
        result = await update_webhook(
            webhook_id=sample_webhook.id,
            request=WebhookEndpointUpdate(name="Renamed", secret_id=sample_webhook.secret_id),
            principal=editor_principal,
            org=_editor_org_ctx(),
            http_request=_http_request(),
            db=db_session,
        )
        assert result.name == "Renamed"
        assert result.secret_id == sample_webhook.secret_id
        assert denials == []

    @pytest.mark.asyncio
    async def test_an_org_admin_may_change_the_secret(
        self, db_session, sample_webhook, other_secret, editor_principal
    ):
        from dataclasses import replace

        org = replace(DEFAULT_ORG_CTX, role="admin", is_platform_admin=False)
        result = await self._change(db_session, sample_webhook, other_secret, editor_principal, org)
        assert result.secret_id == other_secret.id

    @pytest.mark.asyncio
    async def test_an_override_that_lets_editors_rotate_applies(
        self, db_session, sample_webhook, other_secret, editor_principal, monkeypatch
    ):
        """An admin who lets editors rotate secrets lets them do it through PATCH too."""
        from apps.api.auth.permissions import EDITOR_ROLES

        self._rule(monkeypatch, policy="roles", required_roles=EDITOR_ROLES)
        result = await self._change(
            db_session, sample_webhook, other_secret, editor_principal, _editor_org_ctx()
        )
        assert result.secret_id == other_secret.id

    @pytest.mark.asyncio
    async def test_a_disabled_rotate_route_refuses_even_an_admin(
        self, db_session, sample_webhook, other_secret, editor_principal, monkeypatch, denials
    ):
        """A restrictive route override wins over the action's policy, as in the middleware."""
        from dataclasses import replace

        self._rule(monkeypatch, policy="disabled")
        org = replace(DEFAULT_ORG_CTX, role="admin", is_platform_admin=False)
        with pytest.raises(HTTPException) as exc:
            await self._change(db_session, sample_webhook, other_secret, editor_principal, org)
        assert exc.value.status_code == 403
        assert len(denials) == 1

    @pytest.mark.asyncio
    async def test_the_route_lookup_uses_the_effective_rule(self, monkeypatch):
        """The real lookup folds route overrides in: the check asks for the rotate route."""
        from apps.api.routers import webhooks

        seen: list[tuple[str, str]] = []

        def lookup(method, path):
            seen.append((method, path))
            return None

        monkeypatch.setattr(webhooks, "lookup_permission", lookup)
        webhook_id = uuid4()
        with pytest.raises(HTTPException):
            await webhooks._require_secret_change_authority(  # noqa: SLF001
                _http_request(), Principal(sub="s", username="u"), DEFAULT_ORG_CTX, webhook_id
            )
        assert seen == [("POST", f"/webhooks/{webhook_id}/rotate-secret")]

    @pytest.mark.asyncio
    async def test_step_up_asks_a_stale_sign_in_to_sign_in_again(
        self, db_session, sample_webhook, other_secret, monkeypatch, denials
    ):
        from apps.api.auth.permissions import ADMIN_ROLES
        from packages.core import get_settings

        monkeypatch.setattr(get_settings(), "step_up_max_age_seconds", 300)
        self._rule(monkeypatch, policy="roles", required_roles=ADMIN_ROLES, step_up=True)
        stale_admin = Principal(sub="a", username="admin", realm_roles=["admin"], auth_time=1)
        with pytest.raises(HTTPException) as exc:
            await self._change(
                db_session, sample_webhook, other_secret, stale_admin, DEFAULT_ORG_CTX
            )
        assert exc.value.status_code == 401
        assert exc.value.headers is not None
        assert "insufficient_user_authentication" in exc.value.headers["WWW-Authenticate"]
        # The 401 is the first half of a step-up, not a refusal: nothing is audited.
        assert denials == []

    @pytest.mark.asyncio
    async def test_step_up_refuses_an_access_token(
        self, db_session, sample_webhook, other_secret, monkeypatch, denials
    ):
        from apps.api.auth.permissions import ADMIN_ROLES
        from packages.core import get_settings

        monkeypatch.setattr(get_settings(), "step_up_max_age_seconds", 300)
        monkeypatch.setattr(get_settings(), "step_up_allow_tokens", False)
        self._rule(monkeypatch, policy="roles", required_roles=ADMIN_ROLES, step_up=True)
        admin_pat = Principal(sub="pat:1", username="admin", realm_roles=["admin"])
        with pytest.raises(HTTPException) as exc:
            await self._change(
                db_session, sample_webhook, other_secret, admin_pat, DEFAULT_ORG_CTX, "pat"
            )
        assert exc.value.status_code == 403
        assert [d["reason"] for d in denials] == ["step_up_token"]

    @pytest.mark.asyncio
    async def test_a_fresh_sign_in_passes_step_up(
        self, db_session, sample_webhook, other_secret, monkeypatch
    ):
        import time

        from apps.api.auth.permissions import ADMIN_ROLES
        from packages.core import get_settings

        monkeypatch.setattr(get_settings(), "step_up_max_age_seconds", 300)
        self._rule(monkeypatch, policy="roles", required_roles=ADMIN_ROLES, step_up=True)
        fresh_admin = Principal(
            sub="a", username="admin", realm_roles=["admin"], auth_time=int(time.time())
        )
        result = await self._change(
            db_session, sample_webhook, other_secret, fresh_admin, DEFAULT_ORG_CTX
        )
        assert result.secret_id == other_secret.id
