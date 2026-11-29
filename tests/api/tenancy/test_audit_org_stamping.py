# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit entries are stamped with the active organization.

``emit_audit_log`` derives ``org_id`` from the request-scoped
``current_org_id`` ContextVar by default (NULL for platform/unscoped
requests) and honours an explicit override. On a platform-scoped request the
organization the request named (``platform_request_org_id``) does not count:
such entries take the organization passed in or carried by their entity, and
are NULL otherwise. ``AuditLog`` is a nullable-org table, not an
``OrgScopedMixin`` subclass, so neither the production before_flush stamper
nor the SELECT net touch it — the value comes solely from ``emit_audit_log``.
"""

import types
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from apps.api.audit import emit_audit_log
from apps.api.models import AuditLog
from apps.api.tenancy import current_org_id, platform_request_org_id


async def _emit_and_fetch_org(db_session, **kwargs) -> UUID | None:
    """Emit an audit entry and return the persisted ``org_id`` value.

    The value is read while the entry is still attached; the session is
    rolled back afterwards so tests stay isolated.
    """
    resource_id = str(uuid4())
    await emit_audit_log(
        db_session,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="device",
        resource_id=resource_id,
        **kwargs,
    )
    await db_session.flush()
    result = await db_session.execute(select(AuditLog).where(AuditLog.resource_id == resource_id))
    org_id = result.scalar_one().org_id
    await db_session.rollback()
    return org_id


@contextmanager
def _request_scope(active: UUID, *, platform: UUID | None = None) -> Iterator[None]:
    """Bind ``current_org_id`` (and the platform request's org) as the middleware does."""
    org_token = current_org_id.set(active)
    platform_token = platform_request_org_id.set(platform)
    try:
        yield
    finally:
        platform_request_org_id.reset(platform_token)
        current_org_id.reset(org_token)


class TestAuditOrgStamping:
    @pytest.mark.asyncio
    async def test_active_org_is_stamped_from_contextvar(self, db_session, second_org):
        # Capture the id before the helper's rollback expires the fixture row.
        expected = second_org.id
        token = current_org_id.set(expected)
        try:
            org_id = await _emit_and_fetch_org(db_session)
        finally:
            current_org_id.reset(token)
        assert org_id == expected

    @pytest.mark.asyncio
    async def test_unscoped_request_leaves_org_null(self, db_session):
        # ContextVar defaults to UNSCOPED — platform-level event, NULL org.
        assert await _emit_and_fetch_org(db_session) is None

    @pytest.mark.asyncio
    async def test_explicit_org_overrides_contextvar(self, db_session, default_org, second_org):
        expected = default_org.id
        token = current_org_id.set(second_org.id)
        try:
            org_id = await _emit_and_fetch_org(db_session, org_id=expected)
        finally:
            current_org_id.reset(token)
        assert org_id == expected

    @pytest.mark.asyncio
    async def test_explicit_none_forces_platform_null(self, db_session, second_org):
        token = current_org_id.set(second_org.id)
        try:
            org_id = await _emit_and_fetch_org(db_session, org_id=None)
        finally:
            current_org_id.reset(token)
        assert org_id is None


class TestPlatformRequestOrg:
    """A platform route acts platform-wide, whichever organization the request named."""

    @pytest.mark.asyncio
    async def test_requested_org_on_a_platform_request_is_not_stamped(self, db_session, second_org):
        org = second_org.id
        with _request_scope(org, platform=org):
            assert await _emit_and_fetch_org(db_session) is None

    @pytest.mark.asyncio
    async def test_org_scoped_request_keeps_its_org(self, db_session, second_org):
        expected = second_org.id
        with _request_scope(expected):
            assert await _emit_and_fetch_org(db_session) == expected

    @pytest.mark.asyncio
    async def test_explicit_org_wins_on_a_platform_request(
        self, db_session, default_org, second_org
    ):
        expected = second_org.id
        with _request_scope(default_org.id, platform=default_org.id):
            assert await _emit_and_fetch_org(db_session, org_id=expected) == expected

    @pytest.mark.asyncio
    async def test_entity_org_is_used_on_a_platform_request(
        self, db_session, default_org, second_org
    ):
        expected = second_org.id
        entity = types.SimpleNamespace(id=uuid4(), org_id=expected)
        with _request_scope(default_org.id, platform=default_org.id):
            assert await _emit_and_fetch_org(db_session, entity=entity) == expected

    @pytest.mark.asyncio
    async def test_handler_bound_to_another_org_keeps_that_org(
        self, db_session, default_org, second_org
    ):
        """Handler code that binds a specific organization (a provider sync) is honoured."""
        expected = second_org.id
        with _request_scope(expected, platform=default_org.id):
            assert await _emit_and_fetch_org(db_session) == expected
