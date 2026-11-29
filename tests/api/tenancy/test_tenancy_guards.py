# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the session-level tenancy guards (safety net).

The guards are installed globally (apps.api.db imports install them); these
tests drive them directly through the ContextVar.
"""

from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from apps.api.models import Site
from apps.api.tenancy import DEFAULT_ORG_ID, current_org_id, require_current_org_id
from apps.api.tenancy_orm import org_filter, org_scoped, require_same_org


def test_require_current_org_id_fails_closed_without_scope():
    with pytest.raises(RuntimeError, match="requires an active organization"):
        require_current_org_id("bulk materialization")


def test_require_current_org_id_returns_active_scope():
    org_id = uuid4()
    token = current_org_id.set(org_id)
    try:
        assert require_current_org_id("bulk materialization") == org_id
    finally:
        current_org_id.reset(token)


async def _make_site(db_session, org_id, name):
    site = Site(id=uuid4(), name=name, org_id=org_id)
    db_session.add(site)
    await db_session.commit()
    return site


class TestSelectScoping:
    @pytest.mark.asyncio
    async def test_unfiltered_select_is_scoped_when_org_active(
        self, db_session, default_org, second_org
    ):
        await _make_site(db_session, default_org.id, "default-site")
        await _make_site(db_session, second_org.id, "b-site")

        # UNSCOPED context: both rows visible (worker/maintenance behavior)
        result = await db_session.execute(select(Site))
        assert len(result.scalars().all()) == 2

        # Active org context: a *missed* explicit filter still cannot leak
        token = current_org_id.set(second_org.id)
        try:
            result = await db_session.execute(select(Site))
            sites = result.scalars().all()
            assert [s.name for s in sites] == ["b-site"]
        finally:
            current_org_id.reset(token)

    @pytest.mark.asyncio
    async def test_sequential_org_switches_never_reuse_cached_criteria(
        self, db_session, default_org, second_org
    ):
        """Two different orgs queried back-to-back on the same session/engine.

        Guards against a statement-cache regression where the loader-criteria
        lambda's captured org id could be conflated between tenants (the
        with_loader_criteria closure is the org isolation boundary).
        """
        await _make_site(db_session, default_org.id, "default-site")
        await _make_site(db_session, second_org.id, "b-site")

        expectations = [
            (default_org.id, ["default-site"]),
            (second_org.id, ["b-site"]),
            (default_org.id, ["default-site"]),
            (second_org.id, ["b-site"]),
        ]
        for org_id, expected in expectations:
            token = current_org_id.set(org_id)
            try:
                result = await db_session.execute(select(Site))
                assert sorted(s.name for s in result.scalars().all()) == expected
            finally:
                current_org_id.reset(token)

    @pytest.mark.asyncio
    async def test_explicit_org_filter_helpers(self, db_session, default_org, second_org):
        await _make_site(db_session, default_org.id, "default-site")
        await _make_site(db_session, second_org.id, "b-site")

        result = await db_session.execute(select(Site).where(org_filter(Site, second_org.id)))
        assert [s.name for s in result.scalars().all()] == ["b-site"]

        stmt = org_scoped(select(Site), Site, default_org.id)
        result = await db_session.execute(stmt)
        assert [s.name for s in result.scalars().all()] == ["default-site"]


class TestFlushStamping:
    @pytest.mark.asyncio
    async def test_new_rows_get_active_org_stamped(self, db_session, second_org):
        token = current_org_id.set(second_org.id)
        try:
            site = Site(id=uuid4(), name="stamped")
            db_session.add(site)
            await db_session.flush()
            assert site.org_id == second_org.id
        finally:
            current_org_id.reset(token)
        await db_session.rollback()

    @pytest.mark.asyncio
    async def test_explicit_org_wins_over_stamping(self, db_session, default_org, second_org):
        token = current_org_id.set(second_org.id)
        try:
            site = Site(id=uuid4(), name="explicit", org_id=default_org.id)
            db_session.add(site)
            await db_session.flush()
            assert site.org_id == default_org.id
        finally:
            current_org_id.reset(token)
        await db_session.rollback()

    @pytest.mark.asyncio
    async def test_unscoped_context_stamps_default_org_in_tests_only(self, db_session):
        # The production guard leaves org_id alone when UNSCOPED; the
        # test-suite listener (conftest_db) then fills DEFAULT_ORG_ID so
        # legacy fixtures keep working.
        site = Site(id=uuid4(), name="test-default")
        db_session.add(site)
        await db_session.flush()
        assert site.org_id == DEFAULT_ORG_ID
        await db_session.rollback()


class TestRequireSameOrg:
    @pytest.mark.asyncio
    async def test_matching_org_passes_and_returns_entity(self, db_session, default_org):
        site = await _make_site(db_session, default_org.id, "mine")
        assert require_same_org(site, default_org.id, resource="Site") is site

    @pytest.mark.asyncio
    async def test_cross_org_raises_404(self, db_session, default_org, second_org):
        site = await _make_site(db_session, default_org.id, "mine")
        with pytest.raises(HTTPException) as exc_info:
            require_same_org(site, second_org.id, resource="Site")
        assert exc_info.value.status_code == 404

    def test_none_raises_404(self, second_org):
        with pytest.raises(HTTPException) as exc_info:
            require_same_org(None, second_org.id, resource="Site")
        assert exc_info.value.status_code == 404
