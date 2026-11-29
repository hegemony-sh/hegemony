# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the shared-organization read fallback and write guard.

The designated shared org (organizations.is_shared) exposes everything its
members create read-only to every other org. These tests drive the ORM
layer directly through the two ContextVars (current_org_id +
shared_org_id), exactly like the middleware does for interactive
org-scoped requests.
"""

from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from apps.api.models import Organization, Site, Variable
from apps.api.tenancy_orm import (
    org_read_filter,
    org_read_scoped,
    require_readable_org,
    shared_org_for_read,
)
from tests.tenancy_helpers import org_context_vars as _org_context


@pytest_asyncio.fixture
async def shared_org(db_session):
    """A third organization acting as the designated shared org."""
    org = Organization(
        id=uuid4(), slug="shared", name="Shared Organization", is_active=True, is_shared=True
    )
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


async def _make_variable(db_session, org_id, name):
    var = Variable(id=uuid4(), name=name, value="x", org_id=org_id)
    db_session.add(var)
    await db_session.commit()
    return var


async def _make_site(db_session, org_id, name):
    site = Site(id=uuid4(), name=name, org_id=org_id)
    db_session.add(site)
    await db_session.commit()
    return site


class TestSharedReadFallbackNet:
    @pytest.mark.asyncio
    async def test_shared_rows_visible_only_with_fallback(
        self, db_session, default_org, second_org, shared_org
    ):
        await _make_variable(db_session, default_org.id, "own-var")
        await _make_variable(db_session, second_org.id, "other-var")
        await _make_variable(db_session, shared_org.id, "shared-var")

        # Fallback inactive: strictly own rows.
        with _org_context(default_org.id):
            result = await db_session.execute(select(Variable))
            assert sorted(v.name for v in result.scalars().all()) == ["own-var"]

        # Fallback active: own + shared, never the third org's.
        with _org_context(default_org.id, shared_org.id):
            result = await db_session.execute(select(Variable))
            assert sorted(v.name for v in result.scalars().all()) == ["own-var", "shared-var"]

    @pytest.mark.asyncio
    async def test_every_org_scoped_model_is_shared_readable(
        self, db_session, default_org, second_org, shared_org
    ):
        """No object-type allowlist: whatever the shared org creates — sites
        included — is readable under the fallback; other orgs' rows never."""
        await _make_site(db_session, default_org.id, "own-site")
        await _make_site(db_session, second_org.id, "other-site")
        await _make_site(db_session, shared_org.id, "shared-site")

        with _org_context(default_org.id, shared_org.id):
            result = await db_session.execute(select(Site))
            assert sorted(s.name for s in result.scalars().all()) == ["own-site", "shared-site"]

        # Fallback inactive: strictly own rows again.
        with _org_context(default_org.id):
            result = await db_session.execute(select(Site))
            assert [s.name for s in result.scalars().all()] == ["own-site"]

    @pytest.mark.asyncio
    async def test_alternating_org_pairs_never_reuse_cached_criteria(
        self, db_session, default_org, second_org, shared_org
    ):
        """Statement-cache guard for the widened criterion, mirroring the
        sequential two-org test for the strict one."""
        await _make_variable(db_session, default_org.id, "a-var")
        await _make_variable(db_session, second_org.id, "b-var")
        await _make_variable(db_session, shared_org.id, "shared-var")

        expectations = [
            (default_org.id, shared_org.id, ["a-var", "shared-var"]),
            (second_org.id, shared_org.id, ["b-var", "shared-var"]),
            (default_org.id, None, ["a-var"]),
            (second_org.id, None, ["b-var"]),
            (default_org.id, shared_org.id, ["a-var", "shared-var"]),
        ]
        for own_id, shared_id, expected in expectations:
            with _org_context(own_id, shared_id):
                result = await db_session.execute(select(Variable))
                assert sorted(v.name for v in result.scalars().all()) == expected

    @pytest.mark.asyncio
    async def test_shared_org_member_view_stays_single_org(
        self, db_session, default_org, shared_org
    ):
        """current == shared (middleware never sets the fallback then, but the
        ORM layer must also treat it as inactive if it ever were)."""
        await _make_variable(db_session, default_org.id, "own-var")
        await _make_variable(db_session, shared_org.id, "shared-var")

        with _org_context(shared_org.id, shared_org.id):
            result = await db_session.execute(select(Variable))
            assert [v.name for v in result.scalars().all()] == ["shared-var"]


class TestSharedWriteGuard:
    @pytest.mark.asyncio
    async def test_insert_into_shared_org_rejected(self, db_session, default_org, shared_org):
        with _org_context(default_org.id, shared_org.id):
            db_session.add(Variable(id=uuid4(), name="smuggled", value="x", org_id=shared_org.id))
            with pytest.raises(HTTPException) as exc_info:
                await db_session.flush()
            assert exc_info.value.status_code == 403
        await db_session.rollback()

    @pytest.mark.asyncio
    async def test_update_of_shared_row_rejected(self, db_session, default_org, shared_org):
        var = await _make_variable(db_session, shared_org.id, "shared-var")
        with _org_context(default_org.id, shared_org.id):
            var.value = "tampered"
            with pytest.raises(HTTPException) as exc_info:
                await db_session.flush()
            assert exc_info.value.status_code == 403
        await db_session.rollback()

    @pytest.mark.asyncio
    async def test_delete_of_shared_row_rejected(self, db_session, default_org, shared_org):
        var = await _make_variable(db_session, shared_org.id, "shared-var")
        with _org_context(default_org.id, shared_org.id):
            await db_session.delete(var)
            with pytest.raises(HTTPException) as exc_info:
                await db_session.flush()
            assert exc_info.value.status_code == 403
        await db_session.rollback()

    @pytest.mark.asyncio
    async def test_reparenting_shared_row_rejected(self, db_session, default_org, shared_org):
        """Stealing a shared row by re-stamping org_id is a write to shared data."""
        var = await _make_variable(db_session, shared_org.id, "shared-var")
        with _org_context(default_org.id, shared_org.id):
            var.org_id = default_org.id
            with pytest.raises(HTTPException) as exc_info:
                await db_session.flush()
            assert exc_info.value.status_code == 403
        await db_session.rollback()

    @pytest.mark.asyncio
    async def test_own_org_writes_unaffected_by_fallback(self, db_session, default_org, shared_org):
        var = await _make_variable(db_session, default_org.id, "own-var")
        with _org_context(default_org.id, shared_org.id):
            var.value = "updated"
            db_session.add(Variable(id=uuid4(), name="own-new", value="y"))
            await db_session.flush()
            assert var.value == "updated"
        await db_session.rollback()

    @pytest.mark.asyncio
    async def test_shared_org_members_write_normally(self, db_session, shared_org):
        """Acting inside the shared org itself, writes go through untouched."""
        var = await _make_variable(db_session, shared_org.id, "shared-var")
        with _org_context(shared_org.id, shared_org.id):
            var.value = "managed"
            await db_session.flush()
            assert var.value == "managed"
        await db_session.rollback()


class TestReadHelpers:
    @pytest.mark.asyncio
    async def test_org_read_filter_and_scoped(
        self, db_session, default_org, second_org, shared_org
    ):
        await _make_variable(db_session, default_org.id, "own-var")
        await _make_variable(db_session, second_org.id, "other-var")
        await _make_variable(db_session, shared_org.id, "shared-var")

        # Fallback inactive: identical to the strict filter.
        result = await db_session.execute(
            select(Variable).where(org_read_filter(Variable, default_org.id))
        )
        assert sorted(v.name for v in result.scalars().all()) == ["own-var"]

        with _org_context(default_org.id, shared_org.id):
            result = await db_session.execute(
                org_read_scoped(select(Variable), Variable, default_org.id)
            )
            assert sorted(v.name for v in result.scalars().all()) == ["own-var", "shared-var"]

    def test_shared_org_for_read(self, default_org, shared_org):
        assert shared_org_for_read(default_org.id) is None
        with _org_context(default_org.id, shared_org.id):
            assert shared_org_for_read(default_org.id) == shared_org.id
            # The shared org's own context never gets a fallback.
            assert shared_org_for_read(shared_org.id) is None

    @pytest.mark.asyncio
    async def test_require_readable_org(self, db_session, default_org, second_org, shared_org):
        own = await _make_variable(db_session, default_org.id, "own-var")
        other = await _make_variable(db_session, second_org.id, "other-var")
        shared = await _make_variable(db_session, shared_org.id, "shared-var")

        with _org_context(default_org.id, shared_org.id):
            assert require_readable_org(own, default_org.id) is own
            assert require_readable_org(shared, default_org.id) is shared
            with pytest.raises(HTTPException) as exc_info:
                require_readable_org(other, default_org.id, resource="Variable")
            assert exc_info.value.status_code == 404

        # Fallback inactive: shared rows are unreadable again.
        with pytest.raises(HTTPException):
            require_readable_org(shared, default_org.id)
        with pytest.raises(HTTPException):
            require_readable_org(None, default_org.id)


class TestSingleSharedOrgConstraint:
    @pytest.mark.asyncio
    async def test_at_most_one_org_may_carry_the_flag(self, db_session, shared_org):
        """The partial unique index rejects a second is_shared org."""
        from sqlalchemy.exc import IntegrityError

        db_session.add(
            Organization(id=uuid4(), slug="shared-2", name="Second", is_active=True, is_shared=True)
        )
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await db_session.rollback()
