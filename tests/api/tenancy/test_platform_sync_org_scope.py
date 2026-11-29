# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync engine confines every export to the profile's organization.

The engine runs both in-request (platform admins, whose active org may differ
from the profile's) and from unscoped background maintenance jobs. The export
entrypoint must bind ``current_org_id`` to ``profile.org_id`` before any
org-scoped adapter read, and restore the prior context afterwards — so an
export can never pull one tenant's resources into another tenant's Git repo.
"""

from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import PlatformSyncProfile
from apps.api.services.sync.platform.engine import export as export_mod
from apps.api.services.sync.platform.engine.lease import _profile_org_scope
from apps.api.tenancy import UNSCOPED, current_org_id
from packages.core.enums import PlatformSyncTriggerSource

# The engine's DB access is monkeypatched away in these tests, so a stand-in
# typed as AsyncSession keeps the calls type-correct without a real session.
_DB = cast(AsyncSession, object())


class _FakeProfile:
    def __init__(self, org_id):
        self.org_id = org_id


def _profile(org_id) -> PlatformSyncProfile:
    # Only .org_id is read by the scope helper; a real ORM row is unnecessary.
    return cast(PlatformSyncProfile, _FakeProfile(org_id))


class TestProfileOrgScope:
    @pytest.mark.asyncio
    async def test_binds_and_restores(self):
        org = uuid4()
        assert current_org_id.get() is UNSCOPED
        async with _profile_org_scope(_profile(org)):
            assert current_org_id.get() == org
        assert current_org_id.get() is UNSCOPED

    @pytest.mark.asyncio
    async def test_restores_on_exception(self):
        org = uuid4()
        with pytest.raises(RuntimeError):
            async with _profile_org_scope(_profile(org)):
                assert current_org_id.get() == org
                raise RuntimeError("boom")
        assert current_org_id.get() is UNSCOPED

    @pytest.mark.asyncio
    async def test_restores_prior_org_not_just_unscoped(self):
        outer = uuid4()
        inner = uuid4()
        token = current_org_id.set(outer)
        try:
            async with _profile_org_scope(_profile(inner)):
                assert current_org_id.get() == inner
            assert current_org_id.get() == outer
        finally:
            current_org_id.reset(token)


class TestEngineEntrypointsBindProfileOrg:
    """The export entrypoint scopes to profile.org_id before delegating."""

    @pytest.mark.asyncio
    async def test_export_profile_binds_profile_org(self, monkeypatch):
        org = uuid4()

        async def _fake_load(_db, _profile_id):
            return _FakeProfile(org), object()

        captured: dict[str, object] = {}

        async def _fake_scoped(_db, *, profile, repo, **_kwargs):
            captured["org"] = current_org_id.get()
            return "export-sentinel"

        monkeypatch.setattr(export_mod, "_load_profile_and_repo", _fake_load)
        monkeypatch.setattr(export_mod, "_export_profile_scoped", _fake_scoped)

        assert current_org_id.get() is UNSCOPED
        result = await export_mod.export_profile(
            _DB,
            profile_id=uuid4(),
            trigger_source=PlatformSyncTriggerSource.SCHEDULE,
            actor_user_id=None,
            requested_by=None,
        )
        assert result == "export-sentinel"
        assert captured["org"] == org
        assert current_org_id.get() is UNSCOPED

    @pytest.mark.asyncio
    async def test_scope_restored_even_when_operation_raises(self, monkeypatch):
        org = uuid4()

        async def _fake_load(_db, _profile_id):
            return _FakeProfile(org), object()

        async def _boom(_db, *, profile, repo, **_kwargs):
            assert current_org_id.get() == org
            raise RuntimeError("operation failed")

        monkeypatch.setattr(export_mod, "_load_profile_and_repo", _fake_load)
        monkeypatch.setattr(export_mod, "_export_profile_scoped", _boom)

        with pytest.raises(RuntimeError):
            await export_mod.export_profile(
                _DB,
                profile_id=uuid4(),
                trigger_source=PlatformSyncTriggerSource.SCHEDULE,
                actor_user_id=None,
                requested_by=None,
            )
        assert current_org_id.get() is UNSCOPED
