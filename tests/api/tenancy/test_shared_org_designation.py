# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Managing the shared-org designation (organizations.is_shared).

The flag is data, not deployment configuration: platform admins set it via
the org admin API (the create/update routes are platform-admin-only in the
permission registry), config-exchange bundles carry it, and the middleware
resolves it through the TTL org cache.
"""

from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException

from apps.api.auth.org_cache import get_shared_org, reset_org_caches_for_tests
from apps.api.auth.principal import Principal
from apps.api.models import Organization
from apps.api.routers.orgs import create_organization, update_organization
from apps.api.schemas import OrganizationCreateRequest, OrganizationUpdateRequest


@pytest.fixture
def platform_admin():
    return Principal(
        sub="admin-sub",
        username="platform-admin",
        email="admin@example.com",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest_asyncio.fixture
async def designated_org(db_session):
    org = Organization(
        id=uuid4(), slug="shared", name="Shared Organization", is_active=True, is_shared=True
    )
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


class TestOrgAdminApi:
    @pytest.mark.asyncio
    async def test_create_with_is_shared(self, db_session, platform_admin):
        item = await create_organization(
            body=OrganizationCreateRequest(slug="tpl", name="Templates", is_shared=True),
            principal=platform_admin,
            db=db_session,
        )
        assert item.is_shared is True

    @pytest.mark.asyncio
    async def test_second_designation_conflicts(self, db_session, platform_admin, designated_org):
        with pytest.raises(HTTPException) as exc_info:
            await create_organization(
                body=OrganizationCreateRequest(slug="tpl", name="Templates", is_shared=True),
                principal=platform_admin,
                db=db_session,
            )
        assert exc_info.value.status_code == 409
        assert designated_org.slug in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_update_toggles_designation(self, db_session, platform_admin, designated_org):
        # Clearing the flag frees the designation ...
        item = await update_organization(
            org_ref=designated_org.slug,
            body=OrganizationUpdateRequest(is_shared=False),
            principal=platform_admin,
            db=db_session,
        )
        assert item.is_shared is False

        # ... so another org can take it.
        other = await create_organization(
            body=OrganizationCreateRequest(slug="tpl", name="Templates"),
            principal=platform_admin,
            db=db_session,
        )
        item = await update_organization(
            org_ref=str(other.id),
            body=OrganizationUpdateRequest(is_shared=True),
            principal=platform_admin,
            db=db_session,
        )
        assert item.is_shared is True

    @pytest.mark.asyncio
    async def test_update_conflict_while_designated(
        self, db_session, platform_admin, designated_org, default_org
    ):
        with pytest.raises(HTTPException) as exc_info:
            await update_organization(
                org_ref=default_org.slug,
                body=OrganizationUpdateRequest(is_shared=True),
                principal=platform_admin,
                db=db_session,
            )
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_redesignating_current_shared_org_is_a_noop(
        self, db_session, platform_admin, designated_org
    ):
        item = await update_organization(
            org_ref=designated_org.slug,
            body=OrganizationUpdateRequest(is_shared=True),
            principal=platform_admin,
            db=db_session,
        )
        assert item.is_shared is True


class TestSharedOrgCache:
    @pytest_asyncio.fixture(autouse=True)
    def _fresh_cache(self):
        reset_org_caches_for_tests()
        yield
        reset_org_caches_for_tests()

    @pytest.mark.asyncio
    async def test_resolves_active_designated_org(
        self, db_session, designated_org, session_factory
    ):
        cached = await get_shared_org(session_factory)
        assert cached is not None
        assert cached.id == designated_org.id
        assert cached.slug == designated_org.slug

    @pytest.mark.asyncio
    async def test_none_without_designation(self, db_session, default_org, session_factory):
        assert await get_shared_org(session_factory) is None

    @pytest.mark.asyncio
    async def test_inactive_designated_org_is_off(
        self, db_session, designated_org, session_factory
    ):
        designated_org.is_active = False
        await db_session.commit()
        assert await get_shared_org(session_factory) is None
