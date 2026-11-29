# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for webhook service layer (HMAC, replay, rate limit, IP check)."""

import hashlib
import hmac
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.audit_coverage import get_route_policy
from apps.api.models import (
    AuditLog,
    Device,
    FlowDefinition,
    FlowDefinitionVersion,
    Organization,
    WebhookDelivery as WebhookDeliveryModel,
    WebhookEndpoint as WebhookEndpointModel,
)
from apps.api.schemas import RunCreate
from apps.api.services.webhooks import (
    _buckets,
    _ingress_buckets,
    _RateLimitBucket,
    check_idempotency,
    check_ingress_limit,
    check_rate_limit,
    check_replay_window,
    check_source_ip,
    create_delivery,
    process_webhook_trigger,
    verify_body_signature_sha512,
    verify_webhook_signature,
)
from packages.core.enums import WebhookAuthMode


@pytest.fixture(autouse=True)
def clear_rate_limit_buckets():
    _buckets.clear()
    _ingress_buckets.clear()
    yield
    _buckets.clear()
    _ingress_buckets.clear()


@pytest_asyncio.fixture
async def sample_flow(db_session: AsyncSession):
    flow = FlowDefinition(
        id=uuid4(),
        name="Webhook Service Flow",
        definition_json={"nodes": [], "edges": [], "target_roles": [], "inputs": {}},
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()
    await db_session.refresh(flow)
    return flow


@pytest_asyncio.fixture
async def sample_endpoint_hmac(db_session: AsyncSession, sample_flow: FlowDefinition):
    endpoint = WebhookEndpointModel(
        id=uuid4(),
        name="HMAC endpoint",
        enabled=True,
        path_token="token-hmac",
        auth_mode=WebhookAuthMode.HMAC_SHA256,
        replay_window_seconds=300,
        rate_limit_per_minute=60,
        flow_id=sample_flow.id,
        created_at=datetime.now(UTC),
        created_by="tests",
    )
    db_session.add(endpoint)
    await db_session.commit()
    await db_session.refresh(endpoint)
    return endpoint


@pytest_asyncio.fixture
async def sample_endpoint_bearer(db_session: AsyncSession, sample_flow: FlowDefinition):
    endpoint = WebhookEndpointModel(
        id=uuid4(),
        name="Bearer endpoint",
        enabled=True,
        path_token="token-bearer",
        auth_mode=WebhookAuthMode.BEARER,
        replay_window_seconds=300,
        rate_limit_per_minute=60,
        flow_id=sample_flow.id,
        created_at=datetime.now(UTC),
        created_by="tests",
    )
    db_session.add(endpoint)
    await db_session.commit()
    await db_session.refresh(endpoint)
    return endpoint


@pytest_asyncio.fixture
async def sample_endpoint_sha512(db_session: AsyncSession, sample_flow: FlowDefinition):
    endpoint = WebhookEndpointModel(
        id=uuid4(),
        name="NetBox endpoint",
        enabled=True,
        path_token="token-sha512",
        auth_mode=WebhookAuthMode.HMAC_SHA512,
        replay_window_seconds=0,
        rate_limit_per_minute=60,
        flow_id=sample_flow.id,
        created_at=datetime.now(UTC),
        created_by="tests",
    )
    db_session.add(endpoint)
    await db_session.commit()
    await db_session.refresh(endpoint)
    return endpoint


def netbox_signature(body: bytes, secret: str) -> str:
    """X-Hook-Signature as NetBox computes it (extras.webhooks.generate_signature)."""
    return hmac.new(key=secret.encode("utf8"), msg=body, digestmod=hashlib.sha512).hexdigest()


@pytest_asyncio.fixture
async def sample_endpoint_flow(db_session: AsyncSession, sample_flow: FlowDefinition):
    endpoint = WebhookEndpointModel(
        id=uuid4(),
        name="Flow endpoint",
        enabled=True,
        path_token="token-flow",
        auth_mode=WebhookAuthMode.HMAC_SHA256,
        replay_window_seconds=300,
        rate_limit_per_minute=60,
        flow_id=sample_flow.id,
        created_at=datetime.now(UTC),
        created_by="tests",
    )
    db_session.add(endpoint)
    await db_session.commit()
    await db_session.refresh(endpoint)
    return endpoint


# ==============================================================================
# HMAC Signature Verification
# ==============================================================================


class TestVerifyWebhookSignature:
    """Tests for HMAC-SHA256 signature verification."""

    def test_valid_signature(self):
        secret = "my-secret-key"
        body = b'{"event":"deploy"}'
        timestamp = str(int(time.time()))
        message = f"{timestamp}.".encode() + body
        signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()

        assert verify_webhook_signature(body, timestamp, signature, secret) is True

    def test_invalid_signature(self):
        secret = "my-secret-key"
        body = b'{"event":"deploy"}'
        timestamp = str(int(time.time()))

        assert verify_webhook_signature(body, timestamp, "bad-signature", secret) is False

    def test_wrong_secret(self):
        secret = "my-secret-key"
        wrong_secret = "wrong-key"
        body = b'{"event":"deploy"}'
        timestamp = str(int(time.time()))
        message = f"{timestamp}.".encode() + body
        signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()

        assert verify_webhook_signature(body, timestamp, signature, wrong_secret) is False

    def test_tampered_body(self):
        secret = "my-secret-key"
        body = b'{"event":"deploy"}'
        timestamp = str(int(time.time()))
        message = f"{timestamp}.".encode() + body
        signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()

        tampered = b'{"event":"attack"}'
        assert verify_webhook_signature(tampered, timestamp, signature, secret) is False

    def test_empty_body(self):
        secret = "my-secret-key"
        body = b""
        timestamp = str(int(time.time()))
        message = f"{timestamp}.".encode() + body
        signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()

        assert verify_webhook_signature(body, timestamp, signature, secret) is True


# ==============================================================================
# Replay Window
# ==============================================================================


class TestCheckReplayWindow:
    """Tests for timestamp replay window validation."""

    def test_current_timestamp_accepted(self):
        ts = str(int(time.time()))
        assert check_replay_window(ts, 300) is True

    def test_old_timestamp_rejected(self):
        ts = str(int(time.time()) - 600)  # 10 minutes ago
        assert check_replay_window(ts, 300) is False

    def test_future_timestamp_within_window(self):
        ts = str(int(time.time()) + 60)
        assert check_replay_window(ts, 300) is True

    def test_far_future_timestamp_rejected(self):
        ts = str(int(time.time()) + 600)
        assert check_replay_window(ts, 300) is False

    def test_invalid_timestamp(self):
        assert check_replay_window("not-a-number", 300) is False

    def test_none_timestamp(self):
        assert check_replay_window(None, 300) is False  # type: ignore[arg-type]

    def test_replay_window_zero_disables_check(self):
        assert check_replay_window("not-a-number", 0) is True


# ==============================================================================
# Source IP Check
# ==============================================================================


class TestCheckSourceIP:
    """Tests for source IP allowlist validation."""

    def test_no_allowlist_always_passes(self):
        assert check_source_ip("10.0.0.1", None) is True
        assert check_source_ip("192.168.1.1", []) is True

    def test_exact_ip_match(self):
        assert check_source_ip("10.0.0.1", ["10.0.0.1/32"]) is True

    def test_cidr_match(self):
        assert check_source_ip("10.0.0.5", ["10.0.0.0/24"]) is True

    def test_cidr_no_match(self):
        assert check_source_ip("192.168.1.1", ["10.0.0.0/8"]) is False

    def test_multiple_ranges(self):
        allowlist = ["10.0.0.0/8", "172.16.0.0/12"]
        assert check_source_ip("10.1.2.3", allowlist) is True
        assert check_source_ip("172.20.0.1", allowlist) is True
        assert check_source_ip("192.168.1.1", allowlist) is False

    def test_ipv6(self):
        assert check_source_ip("::1", ["::1/128"]) is True
        assert check_source_ip("::1", ["10.0.0.0/8"]) is False

    def test_invalid_source_ip(self):
        assert check_source_ip("not-an-ip", ["10.0.0.0/8"]) is False


# ==============================================================================
# Rate Limiting
# ==============================================================================


class TestRateLimiting:
    """Tests for in-memory rate limiting."""

    def test_bucket_allows_within_limit(self):
        bucket = _RateLimitBucket(10)
        for _ in range(10):
            assert bucket.allow() is True

    def test_bucket_rejects_over_limit(self):
        bucket = _RateLimitBucket(5)
        for _ in range(5):
            bucket.allow()
        assert bucket.allow() is False

    def test_check_rate_limit_per_endpoint(self):
        eid = uuid4()
        # First call within limit
        assert check_rate_limit(eid, 60) is True

    def test_check_rate_limit_exhausted(self):
        eid = uuid4()
        for _ in range(60):
            assert check_rate_limit(eid, 60) is True
        assert check_rate_limit(eid, 60) is False

    def test_different_endpoints_independent(self):
        eid1 = uuid4()
        eid2 = uuid4()

        for _ in range(60):
            assert check_rate_limit(eid1, 60) is True
        assert check_rate_limit(eid1, 60) is False

        assert check_rate_limit(eid2, 60) is True

    def test_check_rate_limit_refills_over_time(self, monkeypatch: pytest.MonkeyPatch):
        now = [1_000.0]

        monkeypatch.setattr("apps.api.services.webhooks.time.monotonic", lambda: now[0])

        eid = uuid4()
        for _ in range(60):
            assert check_rate_limit(eid, 60) is True
        assert check_rate_limit(eid, 60) is False

        now[0] += 61.0
        assert check_rate_limit(eid, 60) is True

    def test_ingress_limit_does_not_spend_delivery_tokens(self):
        """The two budgets are independent registries.

        If they shared one, an accepted request would be charged twice and
        endpoints would start rejecting at half their configured rate.
        """
        eid = uuid4()

        for _ in range(60):
            assert check_ingress_limit(eid, 60) is True
        assert check_ingress_limit(eid, 60) is False

        # The delivery limiter is untouched by the ingress spend above.
        assert check_rate_limit(eid, 60) is True

    def test_ingress_limit_exhausts_and_refills(self, monkeypatch: pytest.MonkeyPatch):
        now = [1_000.0]
        monkeypatch.setattr("apps.api.services.webhooks.time.monotonic", lambda: now[0])

        eid = uuid4()
        for _ in range(60):
            assert check_ingress_limit(eid, 60) is True
        assert check_ingress_limit(eid, 60) is False

        now[0] += 61.0
        assert check_ingress_limit(eid, 60) is True

    def test_ingress_limit_independent_per_endpoint(self):
        eid1, eid2 = uuid4(), uuid4()

        for _ in range(10):
            assert check_ingress_limit(eid1, 10) is True
        assert check_ingress_limit(eid1, 10) is False

        assert check_ingress_limit(eid2, 10) is True


@pytest.mark.asyncio
async def test_check_idempotency_duplicate_returns_existing(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
):
    delivery, is_duplicate = await create_delivery(
        db_session,
        endpoint_id=sample_endpoint_hmac.id,
        idempotency_key="idem-1",
        signature_valid=True,
        source_ip="10.0.0.1",
        raw_body=b"{}",
        response_status=202,
    )
    assert is_duplicate is False

    existing = await check_idempotency(db_session, sample_endpoint_hmac.id, "idem-1")
    assert existing is not None
    assert existing.id == delivery.id


@pytest.mark.asyncio
async def test_check_idempotency_new_key_returns_none(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
):
    existing = await check_idempotency(db_session, sample_endpoint_hmac.id, "new-key")
    assert existing is None


@pytest.mark.asyncio
async def test_create_delivery_happy_path(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
):
    body = b'{"hello":"world"}'
    delivery, is_duplicate = await create_delivery(
        db_session,
        endpoint_id=sample_endpoint_hmac.id,
        idempotency_key="idem-create",
        signature_valid=True,
        source_ip="10.10.10.10",
        raw_body=body,
        response_status=202,
    )

    assert is_duplicate is False
    assert delivery.request_body_hash == hashlib.sha256(body).hexdigest()
    assert delivery.created_at is not None


@pytest.mark.asyncio
async def test_process_webhook_trigger_happy_hmac(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_create_run_from_request(*args, **kwargs):
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-123")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"event":"deploy"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-hmac-happy",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert status_code == 202
    assert response is not None
    assert len(response.triggered_runs) == 1
    assert delivery.run_ids == [str(response.triggered_runs[0].run_id)]
    assert delivery.response_status == 202


@pytest.mark.asyncio
async def test_process_webhook_trigger_happy_bearer(
    db_session: AsyncSession,
    sample_endpoint_bearer: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_create_run_from_request(*args, **kwargs):
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-bearer")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_bearer,
        raw_body=b"{}",
        timestamp=None,
        signature=None,
        auth_header="Bearer token-123",
        idempotency_key="idem-bearer-happy",
        source_ip="10.0.0.99",
        resolve_secret_value="token-123",
    )

    assert status_code == 202
    assert response is not None
    assert len(response.triggered_runs) == 1
    assert delivery.run_ids == [str(response.triggered_runs[0].run_id)]
    assert delivery.response_status == 202


@pytest.mark.asyncio
async def test_process_webhook_trigger_bearer_missing_auth_header(
    db_session: AsyncSession,
    sample_endpoint_bearer: WebhookEndpointModel,
):
    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_bearer,
        raw_body=b"{}",
        timestamp=None,
        signature=None,
        auth_header=None,
        idempotency_key="idem-bearer-missing-header",
        source_ip="10.0.0.99",
        resolve_secret_value="token-123",
    )

    assert response is None
    assert status_code == 401
    assert delivery.signature_valid is False
    assert delivery.response_status == 401


@pytest.mark.asyncio
async def test_process_webhook_trigger_bearer_invalid_header_format(
    db_session: AsyncSession,
    sample_endpoint_bearer: WebhookEndpointModel,
):
    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_bearer,
        raw_body=b"{}",
        timestamp=None,
        signature=None,
        auth_header="Basic token-123",
        idempotency_key="idem-bearer-bad-format",
        source_ip="10.0.0.99",
        resolve_secret_value="token-123",
    )

    assert response is None
    assert status_code == 401
    assert delivery.signature_valid is False
    assert delivery.response_status == 401


@pytest.mark.asyncio
async def test_process_webhook_trigger_bearer_token_mismatch(
    db_session: AsyncSession,
    sample_endpoint_bearer: WebhookEndpointModel,
):
    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_bearer,
        raw_body=b"{}",
        timestamp=None,
        signature=None,
        auth_header="Bearer wrong-token",
        idempotency_key="idem-bearer-mismatch",
        source_ip="10.0.0.99",
        resolve_secret_value="token-123",
    )

    assert response is None
    assert status_code == 401
    assert delivery.signature_valid is False
    assert delivery.response_status == 401


@pytest.mark.asyncio
async def test_process_webhook_trigger_hmac_blank_secret_rejected(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
):
    ts = str(int(time.time()))
    body = b'{"event":"deploy"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-hmac-blank-secret",
        source_ip="10.0.0.42",
        resolve_secret_value="   ",
    )

    assert response is None
    assert status_code == 401
    assert delivery.signature_valid is False
    assert delivery.error_detail == "Webhook secret not configured or not resolvable"


@pytest.mark.asyncio
async def test_process_webhook_trigger_bearer_empty_token_rejected(
    db_session: AsyncSession,
    sample_endpoint_bearer: WebhookEndpointModel,
):
    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_bearer,
        raw_body=b"{}",
        timestamp=None,
        signature=None,
        auth_header="Bearer    ",
        idempotency_key="idem-bearer-empty-token",
        source_ip="10.0.0.99",
        resolve_secret_value="token-123",
    )

    assert response is None
    assert status_code == 401
    assert delivery.signature_valid is False
    assert delivery.error_detail == "Webhook secret not configured or not resolvable"


@pytest.mark.asyncio
async def test_process_webhook_trigger_missing_flow_rejected(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
):
    # With FK enforcement enabled, simulate a missing flow by soft-deleting
    # the linked flow rather than assigning a dangling flow_id.
    flow = await db_session.get(FlowDefinition, sample_endpoint_hmac.flow_id)
    assert flow is not None
    flow.deleted_at = datetime.now(UTC)
    await db_session.commit()

    ts = str(int(time.time()))
    body = b'{"event":"deploy"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-missing-schedule",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert response is None
    assert status_code == 422
    assert delivery.error_detail is not None
    assert delivery.error_detail.startswith("Linked flow not found or deleted")


@pytest.mark.asyncio
async def test_process_webhook_trigger_duplicate_checked_before_rate_limit(
    db_session: AsyncSession,
    sample_endpoint_bearer: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    existing_delivery, is_duplicate = await create_delivery(
        db_session,
        endpoint_id=sample_endpoint_bearer.id,
        idempotency_key="idem-dup-priority",
        signature_valid=True,
        source_ip="10.0.0.99",
        raw_body=b"{}",
        response_status=202,
        run_ids=[str(uuid4())],
    )
    assert is_duplicate is False

    monkeypatch.setattr(
        "apps.api.services.webhooks.check_rate_limit", lambda *args, **kwargs: False
    )

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_bearer,
        raw_body=b"{}",
        timestamp=None,
        signature=None,
        auth_header="Bearer token-123",
        idempotency_key="idem-dup-priority",
        source_ip="10.0.0.99",
        resolve_secret_value="token-123",
    )

    assert response is None
    assert status_code == 409
    assert delivery.id == existing_delivery.id

    deliveries_result = await db_session.execute(
        select(WebhookDeliveryModel).where(
            WebhookDeliveryModel.webhook_endpoint_id == sample_endpoint_bearer.id,
            WebhookDeliveryModel.idempotency_key == "idem-dup-priority",
        )
    )
    assert len(deliveries_result.scalars().all()) == 1


@pytest.mark.asyncio
async def test_process_webhook_trigger_deleted_flow_prevents_run_creation(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    invalid_flow = FlowDefinition(
        id=uuid4(),
        name="Deleted webhook target flow",
        definition_json={"nodes": [], "edges": [], "target_roles": [], "inputs": {}},
        committed_version=1,
        deleted_at=datetime.now(UTC),
    )
    db_session.add(invalid_flow)
    sample_endpoint_hmac.flow_id = invalid_flow.id
    await db_session.commit()

    create_run_called = False

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal create_run_called
        create_run_called = True
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-should-not-run")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"event":"deploy"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-prevalidate-all",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert response is None
    assert status_code == 422
    assert create_run_called is False
    assert delivery.error_detail is not None
    assert delivery.error_detail.startswith("Linked flow not found or deleted")


@pytest.mark.asyncio
async def test_process_webhook_trigger_no_linked_flow_rejected(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    sample_endpoint_hmac.flow_id = None
    await db_session.commit()

    create_run_called = False

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal create_run_called
        create_run_called = True
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-should-not-run")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"event":"deploy"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-no-linked-flow",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert response is None
    assert status_code == 422
    assert create_run_called is False
    assert delivery.response_status == 422
    assert delivery.error_detail == "No linked flow"


@pytest.mark.asyncio
async def test_process_webhook_trigger_cross_org_flow_rejected(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    other_org = Organization(id=uuid4(), slug="other-org", name="Other Org", is_active=True)
    db_session.add(other_org)
    await db_session.commit()

    foreign_flow = FlowDefinition(
        id=uuid4(),
        name="Foreign Org Flow",
        definition_json={"nodes": [], "edges": [], "target_roles": [], "inputs": {}},
        committed_version=1,
        org_id=other_org.id,
    )
    db_session.add(foreign_flow)
    sample_endpoint_hmac.flow_id = foreign_flow.id
    await db_session.commit()

    create_run_called = False

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal create_run_called
        create_run_called = True
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-should-not-run")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"event":"deploy"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-cross-org-flow",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert response is None
    assert status_code == 422
    assert create_run_called is False
    assert delivery.response_status == 422
    assert delivery.error_detail == (
        f"Linked flow is not in the endpoint's organization: {foreign_flow.id}"
    )


@pytest.mark.asyncio
async def test_process_webhook_trigger_happy_flow(
    db_session: AsyncSession,
    sample_endpoint_flow: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_create_run_from_request(*args, **kwargs):
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-flow-123")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"event":"deploy-flow"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_flow,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-flow-happy",
        source_ip="10.0.0.77",
        resolve_secret_value="hmac-secret",
    )

    assert status_code == 202
    assert response is not None
    assert len(response.triggered_runs) == 1
    assert response.triggered_runs[0].target_type == "flow"
    assert response.triggered_runs[0].flow_id is not None
    assert delivery.response_status == 202


@pytest.mark.asyncio
async def test_process_webhook_trigger_audits_under_the_endpoint_org(
    db_session: AsyncSession,
    sample_endpoint_flow: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """The public hook route has no request org, so the audit entry must carry one.

    Left to the request-context default, ``run.started`` would be stored
    with ``org_id`` NULL and disappear from the owning org's audit log.
    """
    run_id = uuid4()

    async def fake_create_run_from_request(*args, **kwargs):
        return SimpleNamespace(run_id=run_id, workflow_id="workflow-flow-audit")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"event":"deploy-flow"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    _, _, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_flow,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-flow-audit",
        source_ip="10.0.0.77",
        resolve_secret_value="hmac-secret",
    )
    assert status_code == 202

    entries = (
        (await db_session.execute(select(AuditLog).where(AuditLog.event_type == "run.started")))
        .scalars()
        .all()
    )
    assert len(entries) == 1
    entry = entries[0]
    policy = get_route_policy("POST", "/hooks/{path_token}")
    assert policy is not None
    assert policy.snapshot == "mixed"
    assert entry.resource_type in policy.also_records
    assert entry.action in policy.actions
    assert entry.org_id == sample_endpoint_flow.org_id
    assert entry.resource_id == str(run_id)
    assert entry.details_json["after"]["webhook_endpoint_id"] == str(sample_endpoint_flow.id)


@pytest.mark.asyncio
async def test_process_webhook_trigger_rejects_uncommitted_flow_before_creating_runs(
    db_session: AsyncSession,
    sample_endpoint_flow: WebhookEndpointModel,
    sample_flow: FlowDefinition,
    monkeypatch: pytest.MonkeyPatch,
):
    sample_flow.committed_version = None
    await db_session.commit()

    create_run_called = False

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal create_run_called
        create_run_called = True
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-should-not-run")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"event":"deploy-flow"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_flow,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-flow-uncommitted",
        source_ip="10.0.0.77",
        resolve_secret_value="hmac-secret",
    )

    assert response is None
    assert status_code == 400
    assert create_run_called is False
    assert delivery.response_status == 400
    assert (
        delivery.error_detail
        == "Flow 'Webhook Service Flow' has no committed version. Commit the flow first."
    )


@pytest.mark.asyncio
async def test_process_webhook_trigger_uses_configured_version(
    db_session: AsyncSession,
    sample_endpoint_flow: WebhookEndpointModel,
    sample_flow: FlowDefinition,
    monkeypatch: pytest.MonkeyPatch,
):
    captured_run_create: RunCreate | None = None
    db_session.add(
        FlowDefinitionVersion(
            flow_id=sample_flow.id,
            version=2,
            definition_json={"graph": {"nodes": [], "edges": []}, "inputs": {}},
            created_by="tests",
        )
    )
    sample_endpoint_flow.flow_version = 2
    await db_session.commit()

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal captured_run_create
        captured_run_create = args[1]
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-flow-version-2")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"event":"deploy-flow"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_flow,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-flow-version-2",
        source_ip="10.0.0.77",
        resolve_secret_value="hmac-secret",
    )

    assert status_code == 202
    assert response is not None
    assert captured_run_create is not None
    assert captured_run_create.version == 2
    assert delivery.response_status == 202


@pytest.mark.asyncio
async def test_process_webhook_trigger_rejects_missing_configured_version(
    db_session: AsyncSession,
    sample_endpoint_flow: WebhookEndpointModel,
):
    sample_endpoint_flow.flow_version = 99
    await db_session.commit()

    ts = str(int(time.time()))
    body = b'{"event":"deploy-flow"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_flow,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-flow-version-missing",
        source_ip="10.0.0.77",
        resolve_secret_value="hmac-secret",
    )

    assert response is None
    assert status_code == 404
    assert delivery.response_status == 404
    assert (
        delivery.error_detail
        == "Configured flow version 99 not found for flow 'Webhook Service Flow'"
    )


@pytest.mark.asyncio
async def test_process_webhook_trigger_single_flow_maps_payload_to_run_inputs(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    captured_run_create: RunCreate | None = None

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal captured_run_create
        captured_run_create = args[1]
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-flow-inputs")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    peer_id = uuid4()
    ts = str(int(time.time()))
    body = (
        "{"
        f'"params":{{"deployment_id":"dep-1","dry_run":true}},'
        f'"related_targets":{{"peer_role":["{peer_id}"]}}'
        "}"
    ).encode()
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-single-flow-inputs",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert status_code == 202
    assert response is not None
    assert captured_run_create is not None
    assert captured_run_create.params == {"deployment_id": "dep-1", "dry_run": True}
    assert captured_run_create.related_targets == {"peer_role": [peer_id]}
    assert delivery.response_status == 202


@pytest.mark.asyncio
async def test_process_webhook_trigger_resolves_a_provider_reference_to_the_device(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """The wiring: a provider reference in the body reaches run creation as the device UUID."""
    captured_run_create: RunCreate | None = None

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal captured_run_create
        captured_run_create = args[1]
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-provider-ref")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )
    device = Device(
        id=uuid4(),
        org_id=sample_endpoint_hmac.org_id,
        name="edge-1",
        hostname="edge-1",
        mgmt_host="192.0.2.10",
        platform="ios-xe",
        provider_id="netbox:demo",
        external_id="1042",
    )
    db_session.add(device)
    await db_session.commit()

    ts = str(int(time.time()))
    body = b'{"related_targets":{"targets":[{"provider_id":"netbox:demo","external_id":"1042"}]}}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-provider-ref-hit",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert status_code == 202
    assert response is not None
    assert captured_run_create is not None
    assert captured_run_create.related_targets == {"targets": [device.id]}
    assert delivery.response_status == 202


@pytest.mark.asyncio
async def test_process_webhook_trigger_journals_an_unresolvable_provider_reference(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """A miss is rejected before any run exists, and the journal names the reference.

    This is the record an operator reads when NetBox fires an event rule
    before the next sync has imported the object, so the row must carry the
    pair that missed rather than a UUID that exists nowhere.
    """
    called = False

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal called
        called = True
        return SimpleNamespace(run_id=uuid4(), workflow_id="never")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"related_targets":{"targets":[{"provider_id":"netbox:demo","external_id":"9999"}]}}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-provider-ref-miss",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert status_code == 400
    assert response is None
    assert called is False
    assert delivery.response_status == 400
    assert delivery.error_detail is not None
    assert "targets: provider_id='netbox:demo' external_id='9999'" in delivery.error_detail


@pytest.mark.asyncio
async def test_process_webhook_trigger_whole_body_used_as_params(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """Without explicit params/related_targets keys the full body becomes params."""
    captured_run_create: RunCreate | None = None

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal captured_run_create
        captured_run_create = args[1]
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-whole-body")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"deployment_id":"dep-9","dry_run":false}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-whole-body-params",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert status_code == 202
    assert response is not None
    assert captured_run_create is not None
    assert captured_run_create.params == {"deployment_id": "dep-9", "dry_run": False}
    assert captured_run_create.related_targets == {}
    assert delivery.response_status == 202


@pytest.mark.asyncio
async def test_process_webhook_trigger_rejects_non_object_params(
    db_session: AsyncSession,
    sample_endpoint_hmac: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    create_run_called = False

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal create_run_called
        create_run_called = True
        return SimpleNamespace(run_id=uuid4(), workflow_id="should-not-run")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )

    ts = str(int(time.time()))
    body = b'{"params":"not-an-object"}'
    signature = hmac.new(b"hmac-secret", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_hmac,
        raw_body=body,
        timestamp=ts,
        signature=signature,
        auth_header=None,
        idempotency_key="idem-invalid-params-type",
        source_ip="10.0.0.42",
        resolve_secret_value="hmac-secret",
    )

    assert response is None
    assert status_code == 422
    assert create_run_called is False
    assert delivery.error_detail == "params must be an object"


@pytest.mark.asyncio
async def test_a_netbox_event_rule_body_in_bearer_mode_targets_the_device_it_is_about(
    db_session: AsyncSession,
    sample_endpoint_bearer: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """The documented recipe end to end: NetBox webhook -> bearer endpoint -> provider ref.

    The body is exactly what the documented body template renders for a
    ``dcim.device`` *Object updated* event; ``data.id`` arrives quoted.
    """
    captured_run_create: RunCreate | None = None

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal captured_run_create
        captured_run_create = args[1]
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-netbox-event")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )
    device = Device(
        id=uuid4(),
        org_id=sample_endpoint_bearer.org_id,
        name="ams1-edge-01",
        hostname="ams1-edge-01",
        mgmt_host="192.0.2.10",
        platform="ios-xe",
        provider_id="netbox:primary",
        external_id="1042",
    )
    db_session.add(device)
    await db_session.commit()

    body = (
        b'{"params": {"event": "updated", "netbox_device": "ams1-edge-01"}, '
        b'"related_targets": {"targets": ['
        b'{"provider_id": "netbox:primary", "external_id": "1042"}]}}'
    )
    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_bearer,
        raw_body=body,
        timestamp=None,
        signature=None,
        auth_header="Bearer bearer-secret",
        idempotency_key="netbox-request-7f3a",
        source_ip="10.0.0.42",
        resolve_secret_value="bearer-secret",
    )

    assert status_code == 202
    assert response is not None
    assert captured_run_create is not None
    assert captured_run_create.related_targets == {"targets": [device.id]}
    assert captured_run_create.params == {"event": "updated", "netbox_device": "ams1-edge-01"}
    assert delivery.response_status == 202


@pytest.mark.asyncio
async def test_an_unquoted_netbox_id_is_refused_naming_external_id(
    db_session: AsyncSession,
    sample_endpoint_bearer: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """`{{ data.id }}` left unquoted renders an integer, which is not a text external_id."""
    called = False

    async def fake_create_run_from_request(*args, **kwargs):
        nonlocal called
        called = True
        return SimpleNamespace(run_id=uuid4(), workflow_id="never")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )
    body = b'{"related_targets": {"targets": [{"provider_id": "netbox:primary", "external_id": 1042}]}}'

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_bearer,
        raw_body=body,
        timestamp=None,
        signature=None,
        auth_header="Bearer bearer-secret",
        idempotency_key="netbox-request-unquoted",
        source_ip="10.0.0.42",
        resolve_secret_value="bearer-secret",
    )

    assert status_code == 422
    assert response is None
    assert called is False
    assert delivery.error_detail is not None
    assert "external_id" in delivery.error_detail


# ==============================================================================
# HMAC-SHA512 (NetBox's X-Hook-Signature)
# ==============================================================================


class TestVerifyBodySignatureSha512:
    body = b'{"params": {"cert_name": "web-01"}}'

    def test_netboxs_signature_verifies(self):
        signature = netbox_signature(self.body, "netbox-secret")
        assert verify_body_signature_sha512(self.body, signature, "netbox-secret") is True

    def test_case_and_surrounding_spaces_do_not_matter(self):
        signature = netbox_signature(self.body, "netbox-secret")
        assert verify_body_signature_sha512(self.body, f" {signature.upper()} ", "netbox-secret")

    def test_another_secret_body_or_algorithm_fails(self):
        signature = netbox_signature(self.body, "netbox-secret")
        assert not verify_body_signature_sha512(self.body, signature, "other-secret")
        assert not verify_body_signature_sha512(self.body + b" ", signature, "netbox-secret")
        sha256 = hmac.new(b"netbox-secret", self.body, hashlib.sha256).hexdigest()
        assert not verify_body_signature_sha512(self.body, sha256, "netbox-secret")

    def test_a_non_ascii_signature_fails_without_raising(self):
        assert verify_body_signature_sha512(self.body, "é" * 128, "netbox-secret") is False


@pytest.mark.asyncio
async def test_a_netbox_signed_delivery_starts_a_run_and_binds_its_devices(
    db_session: AsyncSession,
    sample_endpoint_sha512: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    captured: list[RunCreate] = []

    async def fake_create_run_from_request(*args, **kwargs):
        captured.append(args[1])
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-netbox-sha512")

    monkeypatch.setattr(
        "apps.api.services.webhooks.create_run_from_request", fake_create_run_from_request
    )
    device = Device(
        id=uuid4(),
        org_id=sample_endpoint_sha512.org_id,
        name="web-01",
        hostname="web-01",
        mgmt_host="192.0.2.11",
        platform="linux",
        provider_id="netbox:lab",
        external_id="33",
    )
    db_session.add(device)
    await db_session.commit()
    body = (
        b'{"params": {"cert_name": "web-01-demo", "operation_id": "2"}, '
        b'"related_targets": {"fleet": [{"provider_id": "netbox:lab", "external_id": "33"}]}}'
    )

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_sha512,
        raw_body=body,
        timestamp=None,
        signature=None,
        auth_header=None,
        idempotency_key="netbox-op-2",
        source_ip="10.0.0.42",
        resolve_secret_value="netbox-secret",
        hook_signature=netbox_signature(body, "netbox-secret"),
    )

    assert status_code == 202
    assert response is not None
    assert delivery.signature_valid is True
    assert captured[0].related_targets == {"fleet": [device.id]}
    assert captured[0].params == {"cert_name": "web-01-demo", "operation_id": "2"}


@pytest.mark.parametrize(
    ("hook_signature", "secret", "detail"),
    [
        (None, "netbox-secret", "Missing X-Hook-Signature header"),
        ("  ", "netbox-secret", "Missing X-Hook-Signature header"),
        ("0" * 128, "netbox-secret", "Invalid HMAC-SHA512 signature"),
        ("signed", "   ", "Webhook secret not configured or not resolvable"),
    ],
)
@pytest.mark.asyncio
async def test_a_netbox_delivery_without_a_valid_signature_is_refused(
    db_session: AsyncSession,
    sample_endpoint_sha512: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
    hook_signature: str | None,
    secret: str,
    detail: str,
):
    async def fail_create_run(*args, **kwargs):
        raise AssertionError("no run may start")

    monkeypatch.setattr("apps.api.services.webhooks.create_run_from_request", fail_create_run)
    body = b'{"params": {"cert_name": "web-01-demo"}}'
    if hook_signature == "signed":
        hook_signature = netbox_signature(body, "netbox-secret")

    response, delivery, status_code = await process_webhook_trigger(
        db_session,
        sample_endpoint_sha512,
        raw_body=body,
        timestamp=None,
        signature=None,
        # A bearer token or Hegemony's own signature does not stand in for NetBox's.
        auth_header="Bearer netbox-secret",
        idempotency_key=f"netbox-refused-{uuid4()}",
        source_ip="10.0.0.42",
        resolve_secret_value=secret,
        hook_signature=hook_signature,
    )

    assert response is None
    assert status_code == 401
    assert delivery.signature_valid is False
    assert delivery.error_detail == detail
