# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for discovery of backend secrets not created via Hegemony.

Covers the bounded backend walker, the discovery helper's managed-row exclusion,
the GET /secrets/discovered endpoint, and its RBAC rule. Fixture style mirrors
``tests/api/test_settings_secret_backend_update.py``.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth.permissions import EDITOR_ROLES, lookup_permission
from apps.api.models import Base, Secret, SecretBackend
from apps.api.routers import secrets as secrets_router
from apps.api.tenancy import DEFAULT_ORG_ID, OrgContext
from tests.tenancy_helpers import org_context_vars


def _org(slug: str = "default") -> OrgContext:
    """An organization by slug; ``default`` is the default organization itself."""
    return OrgContext(
        org_id=DEFAULT_ORG_ID if slug == "default" else uuid4(),
        org_slug=slug,
        org_name=slug.title(),
        role="operator",
        is_platform_admin=False,
    )


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """Create an in-memory SQLite database for testing."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with async_session() as session:
        yield session

    await engine.dispose()


class _FakeListableClient:
    """One vault container with two items, plus a nested folder."""

    def __init__(self) -> None:
        self.tree = {
            "": ["Engineering/", "loose-item"],
            "Engineering": ["database", "nested/"],
            "Engineering/nested": ["deep-item"],
        }

    def list(self, path: str = "") -> list[str]:
        return self.tree.get(path, [])

    def read(self, path: str):  # pragma: no cover - not exercised here
        return None


def _async_client(client: Any):
    async def _get(_db, _backend):
        return client

    return _get


def _backend_row(scheme: str = "op") -> SecretBackend:
    return SecretBackend(
        id=uuid4(),
        tag=f"tag_{uuid4().hex[:8]}",
        scheme=scheme,
        name="Discovery Backend",
        type="vault",
        is_default=False,
        enabled=True,
        config={},
    )


# --- walker --------------------------------------------------------------------------


def test_walk_backend_leaves_collects_nested_paths():
    leaves = secrets_router._walk_backend_leaves(_FakeListableClient())
    assert leaves == ["loose-item", "Engineering/database", "Engineering/nested/deep-item"]


def test_walk_backend_leaves_respects_depth_limit():
    leaves = secrets_router._walk_backend_leaves(_FakeListableClient(), max_depth=1)
    assert leaves == ["loose-item", "Engineering/database"]


def test_walk_backend_leaves_truncates_at_entry_limit():
    leaves = secrets_router._walk_backend_leaves(_FakeListableClient(), max_entries=2)
    assert leaves == ["loose-item"]


def test_walk_backend_leaves_requires_list_support():
    class _PlainClient:
        def read(self, path: str):
            return None

    assert secrets_router._walk_backend_leaves(_PlainClient()) == []


# --- discovery helper + endpoint -------------------------------------------------------


@pytest.mark.asyncio
async def test_discovered_endpoint_excludes_managed_secrets(db_session: AsyncSession, monkeypatch):
    backend = _backend_row()
    db_session.add(backend)
    # "Engineering/database" is registered in Hegemony; the other two leaves are not.
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="database",
            backend_id=backend.id,
            folder="Engineering/database",
        )
    )
    await db_session.commit()

    monkeypatch.setattr(
        secrets_router, "get_backend_client_for", _async_client(_FakeListableClient())
    )

    response = await secrets_router.list_discovered_secrets(org=_org(), db=db_session)

    folders = [item.folder for item in response.items]
    assert folders == ["loose-item", "Engineering/nested/deep-item"]
    for item in response.items:
        assert item.backend_id == backend.id
        assert item.backend_tag == backend.tag
        assert item.backend_scheme == "op"


@pytest.mark.asyncio
async def test_discovered_endpoint_skips_unlistable_backends(db_session: AsyncSession, monkeypatch):
    db_session.add(_backend_row())
    await db_session.commit()

    class _PlainClient:
        def read(self, path: str):
            return None

    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(_PlainClient()))

    response = await secrets_router.list_discovered_secrets(org=_org(), db=db_session)
    assert response.items == []


class _MultiOrgClient:
    """Backend holding two orgs' namespaces plus a shared/global path."""

    def __init__(self) -> None:
        self.tree = {
            "": ["orgs/", "shared-item"],
            "orgs": ["default/", "netops-team/"],
            "orgs/default": ["secrets/"],
            "orgs/default/secrets": ["meridian-admin"],
            "orgs/netops-team": ["secrets/"],
            "orgs/netops-team/secrets": ["router-creds"],
        }

    def list(self, path: str = "") -> list[str]:
        return self.tree.get(path, [])

    def read(self, path: str):  # pragma: no cover - not exercised here
        return None


@pytest.mark.asyncio
async def test_discovered_excludes_other_org_namespace(db_session: AsyncSession, monkeypatch):
    """A tenant never sees paths under another org's ``orgs/<slug>/`` prefix."""
    db_session.add(_backend_row())
    await db_session.commit()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(_MultiOrgClient()))

    response = await secrets_router.list_discovered_secrets(org=_org("netops-team"), db=db_session)

    folders = {item.folder for item in response.items}
    # Only the organization's own namespace is visible: not the other
    # tenant's, and not the path outside orgs/, which belongs to the default
    # organization.
    assert folders == {"orgs/netops-team/secrets/router-creds"}


@pytest.mark.asyncio
async def test_discovered_lists_paths_outside_orgs_for_the_default_org(
    db_session: AsyncSession, monkeypatch
):
    """The default organization owns the paths outside ``orgs/`` and sees them."""
    db_session.add(_backend_row())
    await db_session.commit()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(_MultiOrgClient()))

    response = await secrets_router.list_discovered_secrets(org=_org("default"), db=db_session)

    folders = {item.folder for item in response.items}
    assert folders == {"orgs/default/secrets/meridian-admin", "shared-item"}


@pytest.mark.asyncio
async def test_the_default_slug_alone_lists_no_paths_outside_orgs(
    db_session: AsyncSession, monkeypatch
):
    """The organization's id decides, never its slug."""
    db_session.add(_backend_row())
    await db_session.commit()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(_MultiOrgClient()))
    impostor = OrgContext(
        org_id=uuid4(),
        org_slug="default",
        org_name="Default",
        role="operator",
        is_platform_admin=False,
    )

    response = await secrets_router.list_discovered_secrets(org=impostor, db=db_session)

    assert "shared-item" not in {item.folder for item in response.items}


@pytest.mark.asyncio
async def test_discovered_excludes_paths_managed_by_another_org(
    db_session: AsyncSession, monkeypatch
):
    """A path another org already manages is not offered as unmanaged.

    One backend path holds at most one managed secret deployment-wide, so a claim of
    it would only fail. The request-scoped session guard hides the other org's row,
    which used to make the path look unmanaged. The caller is the default
    organization, which is the one that sees paths outside ``orgs/`` at all.
    """
    caller, owner = _org("default"), _org("netops-team")
    backend = _backend_row()
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=owner.org_id,
            name="loose-item",
            backend_id=backend.id,
            folder="loose-item",
        )
    )
    await db_session.commit()
    monkeypatch.setattr(
        secrets_router, "get_backend_client_for", _async_client(_FakeListableClient())
    )

    with org_context_vars(caller.org_id):
        response = await secrets_router.list_discovered_secrets(org=caller, db=db_session)

    folders = {item.folder for item in response.items}
    assert folders == {"Engineering/database", "Engineering/nested/deep-item"}


def test_discovered_route_is_editor_gated():
    """Discovering backend secrets is flow building: editors and admins only."""
    rule = lookup_permission("GET", "/secrets/discovered")
    assert rule is not None, "Missing RBAC rule for GET /secrets/discovered"
    assert rule.policy == "roles"
    assert rule.required_roles == EDITOR_ROLES
