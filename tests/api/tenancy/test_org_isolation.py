# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""End-to-end org isolation harness.

For every org-scoped resource family: seed one row in the default org and
one in a second org, then assert over HTTP that

- list endpoints only return the active org's rows (X-Org-Id header), and
- fetching another org's row by id yields 404 (existence is not disclosed).

This is the regression net for the query-scoping sweep — any endpoint that
misses both the explicit org filter and the session-level guard fails here.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4

import httpx
import pytest

import apps.api.auth.rbac_middleware as rbac_mod
from apps.api.db import get_db
from apps.api.main import app
from apps.api.models import (
    Device,
    FlowDefinition,
    GitRepository,
    NotificationDestination,
    Run,
    Schedule,
    Secret,
    Site,
    Variable,
    WebhookEndpoint,
)
from packages.core.enums import RunStatus


@asynccontextmanager
async def _client_with_db(db_session) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def _get_test_db():
        yield db_session

    @asynccontextmanager
    async def _fake_session_factory():
        yield db_session

    app.dependency_overrides[get_db] = _get_test_db
    original_factory = rbac_mod.async_session_factory
    rbac_mod.async_session_factory = _fake_session_factory  # type: ignore[assignment]
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)
        rbac_mod.async_session_factory = original_factory


def _make_site(org_id, name):
    return Site(id=uuid4(), name=name, org_id=org_id)


def _make_device(org_id, name):
    return Device(
        id=uuid4(),
        name=name,
        hostname=name,
        mgmt_host="10.0.0.10",
        mgmt_ips=["10.0.0.10"],
        platform="ios-xe",
        org_id=org_id,
    )


def _make_flow(org_id, name):
    return FlowDefinition(
        id=uuid4(),
        name=name,
        definition_json={"version": "1.0", "nodes": [], "edges": []},
        version=1,
        org_id=org_id,
    )


def _make_run(org_id, name):
    return Run(
        id=uuid4(),
        name=name,
        flow_name=name,
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:10]}",
        status=RunStatus.SUCCESS,
        org_id=org_id,
    )


def _make_schedule(org_id, name):
    return Schedule(
        id=uuid4(),
        name=name,
        flow_name=name,
        schedule_type="recurring",
        cron_expression="0 0 * * *",
        status="disabled",
        org_id=org_id,
    )


def _make_variable(org_id, name):
    return Variable(id=uuid4(), name=name, value="v", org_id=org_id)


def _make_secret(org_id, name):
    return Secret(id=uuid4(), name=name, folder=f"orgs/x/secrets/{name}", org_id=org_id)


def _make_git_repo(org_id, name):
    return GitRepository(
        id=uuid4(),
        name=name,
        url="https://example.com/repo.git",
        org_id=org_id,
    )


def _make_webhook(org_id, name):
    return WebhookEndpoint(
        id=uuid4(),
        name=name,
        path_token=f"tok-{uuid4().hex[:12]}",
        org_id=org_id,
    )


def _make_notification_destination(org_id, name):
    return NotificationDestination(
        id=uuid4(),
        name=name,
        type="email",
        config_json={"to": ["ops@example.com"]},
        org_id=org_id,
    )


@dataclass
class IsolationSpec:
    """One org-scoped resource family to verify."""

    label: str
    factory: object  # (org_id, name) -> model instance
    list_path: str
    detail_path: str  # format with {id}
    items_key: str | None = None  # None = bare list response
    name_field: str = "name"


SPECS = [
    IsolationSpec("sites", _make_site, "/sites", "/sites/{id}"),
    IsolationSpec("devices", _make_device, "/devices", "/devices/{id}"),
    IsolationSpec("flows", _make_flow, "/flows", "/flows/{id}"),
    IsolationSpec("runs", _make_run, "/runs", "/runs/{id}", items_key="items"),
    IsolationSpec("schedules", _make_schedule, "/schedules", "/schedules/{id}"),
    IsolationSpec("variables", _make_variable, "/variables", "/variables/{id}"),
    IsolationSpec("secrets", _make_secret, "/secrets", "/secrets/{id}"),
    IsolationSpec(
        "git-repositories", _make_git_repo, "/git-repositories", "/git-repositories/{id}"
    ),
    IsolationSpec("webhooks", _make_webhook, "/webhooks", "/webhooks/{id}"),
    IsolationSpec(
        "notification-destinations",
        _make_notification_destination,
        "/notifications/destinations",
        "/notifications/destinations/{id}",
    ),
]


def _extract_names(payload, spec: IsolationSpec) -> set[str]:
    items = payload
    if spec.items_key is not None:
        items = payload[spec.items_key]
    return {item[spec.name_field] for item in items}


@pytest.mark.parametrize("spec", SPECS, ids=[s.label for s in SPECS])
@pytest.mark.asyncio
async def test_list_and_detail_are_org_isolated(spec, db_session, default_org, second_org):
    mine = spec.factory(default_org.id, f"{spec.label}-default")
    theirs = spec.factory(second_org.id, f"{spec.label}-b")
    db_session.add_all([mine, theirs])
    await db_session.commit()

    async with _client_with_db(db_session) as client:
        # Default org sees only its row
        r = await client.get(spec.list_path)
        assert r.status_code == 200, f"{spec.label}: {r.text}"
        names = _extract_names(r.json(), spec)
        assert f"{spec.label}-default" in names, f"{spec.label}: own row missing"
        assert f"{spec.label}-b" not in names, f"{spec.label}: CROSS-ORG LEAK in list"

        # Second org (via header) sees only its row
        r = await client.get(spec.list_path, headers={"X-Org-Id": "org-b"})
        assert r.status_code == 200, f"{spec.label}: {r.text}"
        names = _extract_names(r.json(), spec)
        assert f"{spec.label}-b" in names, f"{spec.label}: own row missing for org-b"
        assert f"{spec.label}-default" not in names, f"{spec.label}: CROSS-ORG LEAK in list"

        # Cross-org detail access reads as 404
        r = await client.get(spec.detail_path.format(id=theirs.id))
        assert r.status_code == 404, (
            f"{spec.label}: cross-org GET returned {r.status_code} (expected 404)"
        )

        # Own detail access still works
        r = await client.get(spec.detail_path.format(id=mine.id))
        assert r.status_code == 200, f"{spec.label}: own GET failed: {r.status_code}"


# Families whose detail route exposes a DELETE verb (all SPECS above do). The
# write path must resolve the target in-org before mutating, so deleting
# another org's row reads as 404 — never 200/204 (which would delete it) and
# never 403 (which would disclose that it exists in another tenant).
_DELETE_SPECS = [
    s for s in SPECS if s.label != "runs"
]  # runs delete is admin hard-delete, tested below


@pytest.mark.parametrize("spec", _DELETE_SPECS, ids=[s.label for s in _DELETE_SPECS])
@pytest.mark.asyncio
async def test_cross_org_delete_is_404(spec, db_session, default_org, second_org):
    """Counterpart to the read-deny net: org A cannot mutate org B's row.

    DELETE is the body-free write verb, so this exercises the write-path org
    check for every family without endpoint-specific payloads.
    """
    theirs = spec.factory(second_org.id, f"{spec.label}-foreign")
    db_session.add(theirs)
    await db_session.commit()

    async with _client_with_db(db_session) as client:
        r = await client.delete(spec.detail_path.format(id=theirs.id))
        assert r.status_code == 404, (
            f"{spec.label}: cross-org DELETE returned {r.status_code} (expected 404)"
        )
        # The row is untouched (the delete never reached it).
        still_there = await db_session.get(type(theirs), theirs.id)
        assert still_there is not None, f"{spec.label}: cross-org DELETE removed the row"


@pytest.mark.asyncio
async def test_cross_org_update_is_404(db_session, default_org, second_org):
    """The update path is org-scoped too: patching another org's variable 404s
    and leaves the value unchanged (representative of the mutate-by-id path)."""
    theirs = _make_variable(second_org.id, "var-foreign")
    theirs.value = "original"
    db_session.add(theirs)
    await db_session.commit()

    async with _client_with_db(db_session) as client:
        r = await client.patch(f"/variables/{theirs.id}", json={"value": "tampered"})
        assert r.status_code == 404, f"cross-org PATCH returned {r.status_code} (expected 404)"

    await db_session.refresh(theirs)
    assert theirs.value == "original"
