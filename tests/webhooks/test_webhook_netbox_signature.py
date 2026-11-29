# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Route-level tests for auth mode hmac_sha512: NetBox's own webhook signature.

NetBox signs a webhook that has a secret with ``X-Hook-Signature``, the hex
HMAC-SHA512 of the request body. These tests send a real Starlette request
through the public trigger route, so the header is read where the route
reads it. One test also checks the audit entries the route writes against
the coverage registry.
"""

import asyncio
import hashlib
import hmac
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

import apps.api.services.webhooks as webhooks_service
from apps.api.audit_coverage import get_route_policy
from apps.api.models import AuditLog, FlowDefinition, WebhookEndpoint as WebhookEndpointModel
from apps.api.routers.hooks import trigger_webhook
from apps.api.services.webhooks import _buckets, _ingress_buckets
from packages.core.enums import WebhookAuthMode

SECRET = "netbox-webhook-secret"
#: A route call that takes longer than this fails the test, with the traceback
#: of where it waited, instead of holding the CI job until it times out.
ROUTE_TIMEOUT_SECONDS = 30
BODY = b'{"params": {"cert_name": "web-01-demo", "operation_id": "2"}}'


@pytest.fixture(autouse=True)
def clear_buckets():
    _buckets.clear()
    _ingress_buckets.clear()
    webhooks_service._global_ingress_bucket = None
    yield
    _buckets.clear()
    _ingress_buckets.clear()
    webhooks_service._global_ingress_bucket = None


@pytest_asyncio.fixture
async def endpoint(db_session: AsyncSession):
    flow = FlowDefinition(
        id=uuid4(),
        name="NetBox-triggered flow",
        definition_json={"nodes": [], "edges": [], "target_roles": [], "inputs": {}},
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()
    ep = WebhookEndpointModel(
        id=uuid4(),
        name="NetBox renew",
        enabled=True,
        path_token="token-netbox",
        auth_mode=WebhookAuthMode.HMAC_SHA512,
        replay_window_seconds=0,
        rate_limit_per_minute=60,
        flow_id=flow.id,
        created_at=datetime.now(UTC),
        created_by="tests",
    )
    db_session.add(ep)
    await db_session.commit()
    await db_session.refresh(ep)
    return ep


@pytest.fixture(autouse=True)
def fake_secret_and_run(monkeypatch: pytest.MonkeyPatch):
    async def secret(*args, **kwargs):
        return SECRET

    async def create_run(*args, **kwargs):
        return SimpleNamespace(run_id=uuid4(), workflow_id="workflow-netbox")

    monkeypatch.setattr("apps.api.routers.hooks._resolve_webhook_secret_value", secret)
    monkeypatch.setattr("apps.api.services.webhooks.create_run_from_request", create_run)


def _request(body: bytes, headers: dict[str, str]) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/hooks/token-netbox",
        "raw_path": b"/hooks/token-netbox",
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": ("203.0.113.7", 51234),
        "server": ("testserver", 80),
    }
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


async def _post(db_session: AsyncSession, headers: dict[str, str]) -> int:
    request = _request(BODY, {"content-type": "application/json", **headers})
    try:
        response = await asyncio.wait_for(
            trigger_webhook("token-netbox", request, db=db_session),
            timeout=ROUTE_TIMEOUT_SECONDS,
        )
    except HTTPException as exc:
        return exc.status_code
    return getattr(response, "status_code", 202)


def _netbox_signature(body: bytes, secret: str) -> str:
    """NetBox's extras.webhooks.generate_signature."""
    return hmac.new(key=secret.encode("utf8"), msg=body, digestmod=hashlib.sha512).hexdigest()


@pytest.mark.asyncio
async def test_netboxs_signature_header_authenticates_the_delivery(
    db_session: AsyncSession, endpoint: WebhookEndpointModel
):
    status = await _post(
        db_session,
        {
            "X-Hook-Signature": _netbox_signature(BODY, SECRET),
            "X-Idempotency-Key": "netbox-op-2",
        },
    )
    assert status == 202


@pytest.mark.asyncio
async def test_a_delivery_without_netboxs_signature_is_refused(
    db_session: AsyncSession, endpoint: WebhookEndpointModel
):
    assert await _post(db_session, {"Authorization": f"Bearer {SECRET}"}) == 401


@pytest.mark.asyncio
async def test_a_delivery_signed_with_another_secret_is_refused(
    db_session: AsyncSession, endpoint: WebhookEndpointModel
):
    signature = _netbox_signature(BODY, "another-secret")
    assert await _post(db_session, {"X-Hook-Signature": signature}) == 401


@pytest.mark.asyncio
async def test_the_route_records_the_snapshot_shapes_the_registry_declares(
    db_session: AsyncSession, endpoint: WebhookEndpointModel
):
    """Endpoint entries carry no state and the started run an after-state, so mixed."""
    assert await _post(db_session, {"X-Hook-Signature": _netbox_signature(BODY, "wrong")}) == 401
    signed = {
        "X-Hook-Signature": _netbox_signature(BODY, SECRET),
        "X-Idempotency-Key": "netbox-audit",
    }
    assert await _post(db_session, signed) == 202

    policy = get_route_policy("POST", "/hooks/{path_token}")
    assert policy is not None
    assert policy.snapshot == "mixed"
    entries = (await db_session.execute(select(AuditLog))).scalars().all()
    rows = {row.event_type: row for row in entries}
    assert len(entries) == len(rows) == 3
    assert set(rows) == {"webhook.rejected", "webhook.triggered", "run.started"}
    for event_type in ("webhook.rejected", "webhook.triggered"):
        entry = rows[event_type]
        assert entry.resource_type == policy.resource_type
        assert entry.action in policy.actions
        assert "before" not in entry.details_json
        assert "after" not in entry.details_json
    run = rows["run.started"]
    assert run.resource_type in policy.also_records
    assert run.action in policy.actions
    assert "after" in run.details_json
    assert "before" not in run.details_json
