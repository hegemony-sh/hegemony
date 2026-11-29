# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from apps.api.auth.permissions import lookup_permission
from apps.api.auth.principal import Principal
from apps.api.models import (
    ConfigExchangeLock,
    GitRepository,
    PlatformSyncProfile,
)
from apps.api.routers.platform_sync import (
    create_platform_sync_profile,
    get_platform_sync_profile,
    trigger_platform_sync_export,
    update_platform_sync_profile,
)
from apps.api.schemas_platform_sync import (
    PlatformSyncExportRequest,
    PlatformSyncProfileCreate,
    PlatformSyncProfileUpdate,
)
from apps.api.services.sync._shared.layout_ownership import (
    OWNER_KIND_FLOW,
    OWNER_KIND_PLATFORM_PROFILE,
)
from packages.core.enums import PlatformSyncTriggerSource


@pytest.fixture
def mock_principal() -> Principal:
    return Principal(
        sub="admin-user-1",
        username="admin",
        email="admin@example.com",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


async def _create_git_repo(db_session) -> GitRepository:
    repo = GitRepository(
        id=uuid4(),
        name="platform-sync-repo",
        url="git@github.com:org/platform-sync.git",
        branch="main",
    )
    db_session.add(repo)
    await db_session.commit()
    await db_session.refresh(repo)
    return repo


async def _create_user(db_session, *, sub: str = "admin-user-1"):
    from apps.api.models import User

    user = User(
        id=uuid4(),
        sub=sub,
        username="admin",
        email="admin@example.com",
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest.mark.asyncio
async def test_platform_sync_profile_crud_happy_path(db_session, mock_principal):
    repo = await _create_git_repo(db_session)

    created = await create_platform_sync_profile(
        request=PlatformSyncProfileCreate(
            name="platform-backup",
            description="Backup profile",
            git_repo_id=repo.id,
            branch="main",
            base_path="platform/state",
            enabled=True,
            schedule_enabled=False,
            schedule_interval_seconds=None,
        ),
        principal=mock_principal,
        db=db_session,
    )

    assert created.name == "platform-backup"
    assert created.schedule_enabled is False
    assert created.schedule_interval_seconds is None

    fetched = await get_platform_sync_profile(created.id, db=db_session)
    assert fetched.id == created.id

    updated = await update_platform_sync_profile(
        created.id,
        request=PlatformSyncProfileUpdate(description="Updated profile"),
        principal=mock_principal,
        db=db_session,
    )
    assert updated.description == "Updated profile"


@pytest.mark.asyncio
async def test_create_platform_sync_profile_ignores_a_legacy_mode_key(db_session, mock_principal):
    """A client written while profiles had a mode still creates its profile.

    An exporting ``mode`` and the apply settings that came with it neither
    fail the request nor reach the row; the profile exports like every
    profile now does.
    """
    repo = await _create_git_repo(db_session)

    request = PlatformSyncProfileCreate.model_validate(
        {
            "name": "legacy-client-profile",
            "mode": "bidirectional",
            "destructive_policy": "allow_automated",
            "auto_apply_non_destructive": True,
            "git_repo_id": str(repo.id),
            "branch": "main",
            "base_path": "platform/legacy",
        }
    )
    created = await create_platform_sync_profile(
        request=request, principal=mock_principal, db=db_session
    )

    assert created.name == "legacy-client-profile"
    assert created.base_path == "platform/legacy"
    for legacy_key in ("mode", "destructive_policy", "auto_apply_non_destructive"):
        assert legacy_key not in created.model_dump()
    stored = await db_session.get(PlatformSyncProfile, created.id)
    assert stored is not None
    assert not hasattr(stored, "mode")

    # A patch carrying only the old key changes nothing.
    updated = await update_platform_sync_profile(
        created.id,
        request=PlatformSyncProfileUpdate.model_validate({"mode": "backup"}),
        principal=mock_principal,
        db=db_session,
    )
    assert updated.model_dump(exclude={"updated_at"}) == created.model_dump(exclude={"updated_at"})


@pytest.mark.parametrize("mode", ["mirror", "sideways"])
def test_a_mode_that_never_exported_is_refused_on_create_and_update(mode: str) -> None:
    """A Mirror profile read Git into the platform; taking it as an export is refused.

    The same rule as a YAML import: exporting would start writing the platform
    over the files the profile used to read.
    """
    with pytest.raises(ValidationError, match=f"mode '{mode}' is no longer supported"):
        PlatformSyncProfileCreate.model_validate(
            {
                "name": "legacy-mirror",
                "mode": mode,
                "git_repo_id": str(uuid4()),
                "branch": "main",
                "base_path": "platform/mirror",
            }
        )
    with pytest.raises(ValidationError, match=f"mode '{mode}' is no longer supported"):
        PlatformSyncProfileUpdate.model_validate({"mode": mode})


def test_a_legacy_mode_key_does_not_excuse_an_invalid_profile() -> None:
    """Ignoring ``mode`` must not skip the checks the rest of the request still gets."""
    with pytest.raises(ValidationError, match="base_path must not contain path traversal"):
        PlatformSyncProfileCreate.model_validate(
            {
                "name": "legacy-bad-path",
                "mode": "backup",
                "git_repo_id": str(uuid4()),
                "branch": "main",
                "base_path": "../unsafe",
            }
        )


@pytest.mark.asyncio
async def test_create_platform_sync_profile_persists_layout_owner(db_session, mock_principal):
    repo = await _create_git_repo(db_session)

    created = await create_platform_sync_profile(
        request=PlatformSyncProfileCreate(
            name="layout-owner-profile",
            description=None,
            git_repo_id=repo.id,
            branch="main",
            base_path="platform/state",
            enabled=True,
            schedule_enabled=False,
            schedule_interval_seconds=None,
        ),
        principal=mock_principal,
        db=db_session,
    )

    lock = (
        await db_session.execute(
            select(ConfigExchangeLock).where(
                ConfigExchangeLock.owner_kind == OWNER_KIND_PLATFORM_PROFILE,
                ConfigExchangeLock.owner_id == created.id,
            )
        )
    ).scalar_one()
    assert lock.git_repo_id == repo.id
    assert lock.branch == "main"
    assert lock.base_path == "platform/state/"


@pytest.mark.asyncio
async def test_create_platform_sync_profile_rejects_flow_layout_overlap(db_session, mock_principal):
    repo = await _create_git_repo(db_session)
    db_session.add(
        ConfigExchangeLock(
            git_repo_id=repo.id,
            branch="main",
            base_path="platform/flows/conflicting-flow.yaml",
            owner_kind=OWNER_KIND_FLOW,
            owner_id=uuid4(),
        )
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as excinfo:
        await create_platform_sync_profile(
            request=PlatformSyncProfileCreate(
                name="overlapping-profile",
                description=None,
                git_repo_id=repo.id,
                branch="main",
                base_path="platform",
                enabled=True,
                schedule_enabled=False,
                schedule_interval_seconds=None,
            ),
            principal=mock_principal,
            db=db_session,
        )

    assert excinfo.value.status_code == 409
    detail = excinfo.value.detail
    assert isinstance(detail, dict)
    assert detail["code"] == "LAYOUT_OVERLAP"
    conflict = detail["conflict"]
    assert isinstance(conflict, dict)
    assert conflict["owner_kind"] == OWNER_KIND_FLOW


@pytest.mark.asyncio
async def test_create_platform_sync_profile_duplicate_name_raises(db_session, mock_principal):
    repo = await _create_git_repo(db_session)
    db_session.add(
        PlatformSyncProfile(
            id=uuid4(),
            name="dup-name",
            git_repo_id=repo.id,
            branch="main",
            base_path="sync/path",
            enabled=True,
            schedule_enabled=False,
            schedule_interval_seconds=None,
            included_families=[],
            excluded_families=[],
        )
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as excinfo:
        await create_platform_sync_profile(
            request=PlatformSyncProfileCreate(
                name="dup-name",
                description=None,
                git_repo_id=repo.id,
                branch="main",
                base_path="platform/another",
                enabled=True,
                schedule_enabled=False,
                schedule_interval_seconds=None,
            ),
            principal=mock_principal,
            db=db_session,
        )

    assert excinfo.value.status_code == 409


@pytest.mark.asyncio
async def test_repo_branch_path_unique_is_per_org(db_session, default_org, second_org):
    """The repo/branch/path unique index is scoped per org.

    A shared git repository can be targeted from more than one consumer org's
    profile, so the same (git_repo_id, branch, base_path) is allowed across
    orgs but still collides within a single org.
    """
    repo = await _create_git_repo(db_session)

    def _profile(org_id, name):
        return PlatformSyncProfile(
            id=uuid4(),
            name=name,
            git_repo_id=repo.id,
            branch="main",
            base_path="sync/shared-path",
            enabled=True,
            schedule_enabled=False,
            schedule_interval_seconds=None,
            included_families=[],
            excluded_families=[],
            org_id=org_id,
        )

    # Same triple in two different orgs coexists.
    db_session.add(_profile(default_org.id, "org-a-profile"))
    db_session.add(_profile(second_org.id, "org-b-profile"))
    await db_session.commit()

    # A second profile with the same triple *within* one org still collides.
    db_session.add(_profile(default_org.id, "org-a-dup"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


def test_platform_sync_profile_invalid_base_path_fails_validation() -> None:
    with pytest.raises(ValidationError):
        PlatformSyncProfileCreate(
            name="bad-path",
            description=None,
            git_repo_id=uuid4(),
            branch="main",
            base_path="../unsafe",
            enabled=True,
            schedule_enabled=False,
            schedule_interval_seconds=None,
        )


def test_platform_sync_schedule_semantics_validation() -> None:
    valid = PlatformSyncProfileCreate(
        name="sched-ok",
        description=None,
        git_repo_id=uuid4(),
        branch="main",
        base_path="safe/path",
        enabled=True,
        schedule_enabled=False,
        schedule_interval_seconds=None,
    )
    assert valid.schedule_interval_seconds is None

    with pytest.raises(ValidationError):
        PlatformSyncProfileCreate(
            name="sched-bad",
            description=None,
            git_repo_id=uuid4(),
            branch="main",
            base_path="safe/path",
            enabled=True,
            schedule_enabled=True,
            schedule_interval_seconds=None,
        )


@pytest.mark.asyncio
async def test_platform_sync_export_route_calls_engine_and_returns_operation_response(
    db_session, mock_principal, monkeypatch
):
    from apps.api.routers import platform_sync as platform_sync_router

    user = await _create_user(db_session, sub=mock_principal.sub)
    repo = await _create_git_repo(db_session)
    profile = await create_platform_sync_profile(
        request=PlatformSyncProfileCreate(
            name="ops-profile",
            description="ops",
            git_repo_id=repo.id,
            branch="main",
            base_path="platform/ops",
            enabled=True,
            schedule_enabled=False,
            schedule_interval_seconds=None,
        ),
        principal=mock_principal,
        db=db_session,
    )

    seen: dict[str, object] = {}
    run_id = uuid4()

    async def _fake_export(*args, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(run_id=run_id, message="export ok")

    monkeypatch.setattr(platform_sync_router, "export_profile", _fake_export)

    export_resp = await trigger_platform_sync_export(
        profile_id=profile.id,
        _request=PlatformSyncExportRequest(),
        _principal=mock_principal,
        db=db_session,
    )

    assert export_resp.accepted is True
    assert export_resp.operation.value == "export"
    assert export_resp.queued_run_id == run_id
    assert export_resp.message == "export ok"
    assert seen["profile_id"] == profile.id
    assert seen["trigger_source"] == PlatformSyncTriggerSource.MANUAL
    assert seen["actor_user_id"] == user.id
    assert seen["requested_by"] == mock_principal.sub


@pytest.mark.asyncio
async def test_platform_sync_export_route_turns_an_engine_error_into_its_coded_http_error(
    db_session, mock_principal, monkeypatch
):
    """A principal with no local user row still exports; the engine's error keeps its code."""
    from apps.api.routers import platform_sync as platform_sync_router
    from apps.api.services.sync.platform.errors import PlatformSyncError

    repo = await _create_git_repo(db_session)
    profile = await create_platform_sync_profile(
        request=PlatformSyncProfileCreate(
            name="ops-profile-failing",
            git_repo_id=repo.id,
            branch="main",
            base_path="platform/ops-failing",
        ),
        principal=mock_principal,
        db=db_session,
    )
    seen: dict[str, object] = {}

    async def _failing_export(*args, **kwargs):
        seen.update(kwargs)
        raise PlatformSyncError("PROFILE_DISABLED")

    monkeypatch.setattr(platform_sync_router, "export_profile", _failing_export)

    with pytest.raises(HTTPException) as excinfo:
        await trigger_platform_sync_export(
            profile_id=profile.id,
            _request=PlatformSyncExportRequest(),
            _principal=mock_principal,
            db=db_session,
        )

    assert seen["actor_user_id"] is None
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail == {
        "detail": "Platform sync profile is disabled",
        "code": "PROFILE_DISABLED",
    }


def test_platform_sync_manual_export_request_rejects_trigger_source_and_schedule() -> None:
    with pytest.raises(ValidationError):
        PlatformSyncExportRequest.model_validate({"trigger_source": "schedule"})

    with pytest.raises(ValidationError):
        PlatformSyncExportRequest.model_validate({"schedule": "*/5 * * * *"})


def test_platform_sync_routes_are_admin_only_in_permissions_registry() -> None:
    for method, path in [
        ("GET", "/platform-sync/profiles"),
        ("POST", "/platform-sync/profiles"),
        ("GET", "/platform-sync/profiles/{profile_id}"),
        ("PATCH", "/platform-sync/profiles/{profile_id}"),
        ("DELETE", "/platform-sync/profiles/{profile_id}"),
        ("GET", "/platform-sync/profiles/{profile_id}/runs"),
        ("GET", "/platform-sync/runs/{run_id}"),
        ("POST", "/platform-sync/profiles/{profile_id}/export"),
    ]:
        rule = lookup_permission(method, path)
        assert rule is not None
        assert rule.policy == "roles"
        assert rule.required_roles == frozenset({"admin"})


def test_platform_sync_router_only_exports_and_reads() -> None:
    """Git never applies configuration to the platform, so no route plans or applies."""
    from apps.api.routers.platform_sync import router

    routes = {
        (method, route.path)
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }

    assert routes == {
        ("GET", "/platform-sync/profiles"),
        ("POST", "/platform-sync/profiles"),
        ("GET", "/platform-sync/profiles/{profile_id}"),
        ("PATCH", "/platform-sync/profiles/{profile_id}"),
        ("DELETE", "/platform-sync/profiles/{profile_id}"),
        ("GET", "/platform-sync/profiles/{profile_id}/runs"),
        ("GET", "/platform-sync/runs/{run_id}"),
        ("POST", "/platform-sync/profiles/{profile_id}/export"),
    }
