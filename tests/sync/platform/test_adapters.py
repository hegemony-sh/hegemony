# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import (
    Device,
    FlowDefinition,
    GitRepository,
    InventoryProviderConfig,
    NotificationDestination,
    PermissionActionOverride,
    PermissionOverride,
    Schedule,
    WebhookEndpoint,
)
from apps.api.services import notification_registry
from apps.api.services.notification_registry import DestinationTypeInfo
from apps.api.services.sync._shared.canonical import stable_hash
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters import (
    ADAPTER_REGISTRY,
)
from apps.api.services.sync.serialization.adapters.device import DeviceAdapter
from apps.api.services.sync.serialization.adapters.git_repository import GitRepositoryAdapter
from apps.api.services.sync.serialization.adapters.inventory_provider_config import (
    InventoryProviderConfigAdapter,
)
from apps.api.services.sync.serialization.adapters.notification_destination import (
    NotificationDestinationAdapter,
)
from apps.api.services.sync.serialization.adapters.permission_action_override import (
    PermissionActionOverrideAdapter,
)
from apps.api.services.sync.serialization.adapters.permission_override import (
    PermissionOverrideAdapter,
)
from apps.api.services.sync.serialization.adapters.schedule import ScheduleAdapter
from apps.api.services.sync.serialization.adapters.webhook import WebhookEndpointAdapter
from packages.core.enums import PlatformSyncResourceFamily, ScheduleStatus, ScheduleType
from tests.inventory_fakes import (
    registered_git_reference_provider_type,
    registered_object_type_provider_type,
    registered_token_provider_type,
)


def test_adapter_registry_covers_all_resource_families() -> None:
    families = set(PlatformSyncResourceFamily)
    registered = set(ADAPTER_REGISTRY)
    assert families == registered

    for family in PlatformSyncResourceFamily:
        adapter = ADAPTER_REGISTRY[family]
        assert hasattr(adapter, "supported")
        assert adapter.supported is True


def test_only_the_flow_adapter_can_delete() -> None:
    """Git never deletes platform records; only a per-flow Git pull retires a flow."""
    deleting = {
        family for family, adapter in ADAPTER_REGISTRY.items() if hasattr(adapter, "apply_delete")
    }
    assert deleting == {PlatformSyncResourceFamily.FLOW}


@pytest.mark.asyncio
async def test_platform_sync_profile_adapter_round_trips_by_repo_name(db_session) -> None:
    from apps.api.models import PlatformSyncProfile
    from apps.api.services.sync.serialization.adapters.platform_sync_profile import (
        PlatformSyncProfileAdapter,
    )

    repo = GitRepository(
        id=uuid4(), name="backups-repo", url="https://example.com/backups.git", branch="main"
    )
    db_session.add(repo)
    await db_session.flush()

    profile = PlatformSyncProfile(
        id=uuid4(),
        name="nightly-backup",
        git_repo_id=repo.id,
        branch="main",
        base_path="platform/sync",
        included_families=["variable", "site"],
        excluded_families=[],
        last_export_sha="deadbeef",  # runtime state must NOT appear in the payload
    )
    db_session.add(profile)
    await db_session.flush()

    adapter = PlatformSyncProfileAdapter()
    items = await adapter.export_items(db_session)
    assert len(items) == 1
    payload = items[0].payload
    # References the repo by name, not id, and carries no runtime state.
    assert payload["git_repository"] == "backups-repo"
    assert payload["included_families"] == ["variable", "site"]
    assert "git_repo_id" not in payload
    assert not any(key.startswith("last_") for key in payload)
    # A profile only exports, so nothing about applying Git travels with it.
    assert {"mode", "destructive_policy", "auto_apply_non_destructive"}.isdisjoint(payload)
    adapter.export_payload_model().model_validate(payload)

    # Importing a fresh profile resolves the repo name back to an id.
    await adapter.apply_upsert(
        db_session,
        natural_key="weekly-backup",
        payload={
            "name": "weekly-backup",
            "git_repository": "backups-repo",
            "branch": "main",
            "base_path": "platform/weekly",
        },
    )
    await db_session.flush()
    created = (
        await db_session.execute(
            select(PlatformSyncProfile).where(PlatformSyncProfile.name == "weekly-backup")
        )
    ).scalar_one()
    assert created.git_repo_id == repo.id
    assert created.base_path == "platform/weekly"


@pytest.mark.asyncio
async def test_platform_sync_profile_adapter_rejects_missing_repo(db_session) -> None:
    from apps.api.services.sync.serialization.adapters.platform_sync_profile import (
        PlatformSyncProfileAdapter,
    )

    adapter = PlatformSyncProfileAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="p1",
            payload={
                "name": "p1",
                "git_repository": "does-not-exist",
                "branch": "main",
                "base_path": "platform/sync",
            },
        )
    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"


@pytest.mark.asyncio
async def test_platform_sync_profile_is_synced_by_default(db_session) -> None:
    """An all-configuration profile includes the profiles needed to restore sync."""
    from apps.api.models import PlatformSyncProfile
    from apps.api.services.sync.platform.engine.lease import _effective_families

    profile = PlatformSyncProfile(
        id=uuid4(),
        name="everything",
        git_repo_id=uuid4(),
        branch="main",
        base_path="platform/sync",
        included_families=[],
        excluded_families=[],
    )
    families = _effective_families(profile)
    assert PlatformSyncResourceFamily.PLATFORM_SYNC_PROFILE in families

    # A narrowed family list can still opt in explicitly.
    profile.included_families = ["platform_sync_profile", "variable"]
    families = _effective_families(profile)
    assert PlatformSyncResourceFamily.PLATFORM_SYNC_PROFILE in families

    # Or an all-configuration backup can explicitly leave profile definitions out.
    profile.included_families = []
    profile.excluded_families = ["platform_sync_profile"]
    families = _effective_families(profile)
    assert PlatformSyncResourceFamily.PLATFORM_SYNC_PROFILE not in families


@pytest.mark.asyncio
async def test_git_repository_adapter_rejects_empty_update_url(db_session) -> None:
    repo = GitRepository(
        id=uuid4(),
        name="repo-main",
        url="https://example.com/original.git",
        branch="main",
    )
    db_session.add(repo)
    await db_session.flush()

    adapter = GitRepositoryAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="repo-main",
            payload={"name": "repo-main", "url": "   "},
        )

    assert excinfo.value.code == "BUNDLE_INVALID"
    await db_session.refresh(repo)
    assert repo.url == "https://example.com/original.git"


@pytest.mark.asyncio
async def test_git_repository_adapter_rejects_insecure_url_without_opt_in(db_session) -> None:
    """Bundle import must not persist an http:// URL unless the bundle opts in."""
    adapter = GitRepositoryAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="insecure-repo",
            payload={"name": "insecure-repo", "url": "http://internal.example/repo.git"},
        )
    assert excinfo.value.code == "BUNDLE_INVALID"

    # With the opt-in the same URL imports cleanly.
    await adapter.apply_upsert(
        db_session,
        natural_key="insecure-repo",
        payload={
            "name": "insecure-repo",
            "url": "http://internal.example/repo.git",
            "allow_insecure_url": True,
        },
    )
    await db_session.flush()


@pytest.mark.asyncio
async def test_git_repository_adapter_revalidates_when_opt_in_turned_off(db_session) -> None:
    """Flipping allow_insecure_url off on an http:// repo must be rejected."""
    repo = GitRepository(
        id=uuid4(),
        name="repo-insecure",
        url="http://internal.example/repo.git",
        branch="main",
        allow_insecure_url=True,
    )
    db_session.add(repo)
    await db_session.flush()

    adapter = GitRepositoryAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="repo-insecure",
            payload={"name": "repo-insecure", "allow_insecure_url": False},
        )
    assert excinfo.value.code == "BUNDLE_INVALID"


@pytest.mark.asyncio
async def test_device_adapter_rejects_provider_owned_name_conflict(db_session) -> None:
    provider_device = Device(
        id=uuid4(),
        provider_id="netbox:primary",
        external_id="nb-1",
        name="edge-1",
        display_name="edge-1",
        mgmt_host="192.0.2.10",
        platform="ios-xe",
    )
    db_session.add(provider_device)
    await db_session.commit()

    adapter = DeviceAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="edge-1",
            payload={"name": "edge-1", "mgmt_host": "192.0.2.11"},
        )

    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"


@pytest.mark.asyncio
async def test_device_adapter_exports_only_local_devices(db_session) -> None:
    db_session.add_all(
        [
            Device(
                id=uuid4(),
                provider_id="local",
                name="local-edge",
                display_name="local-edge",
                mgmt_host="192.0.2.10",
                platform="ios-xe",
            ),
            Device(
                id=uuid4(),
                provider_id="netbox:primary",
                external_id="nb-2",
                name="provider-edge",
                display_name="provider-edge",
                mgmt_host="192.0.2.11",
                platform="ios-xe",
            ),
        ]
    )
    await db_session.commit()

    items = await DeviceAdapter().export_items(db_session)

    assert [item.natural_key for item in items] == ["local-edge"]


@pytest.mark.asyncio
async def test_inventory_provider_adapter_uses_provider_type_in_natural_key(db_session) -> None:
    db_session.add_all(
        [
            InventoryProviderConfig(
                id="netbox:shared",
                provider_type="netbox",
                name="shared",
                enabled=True,
                config={"url": "https://netbox.example", "token_ref": "vault://netbox/token"},
                config_version=1,
            ),
            InventoryProviderConfig(
                id="git:shared",
                provider_type="git",
                name="shared",
                enabled=True,
                config={"git_repo_id": str(uuid4()), "path": "inventory"},
                config_version=1,
            ),
        ]
    )
    await db_session.commit()

    items = await InventoryProviderConfigAdapter().export_items(db_session)

    assert [item.natural_key for item in items] == ["git:shared", "netbox:shared"]
    assert [item.relative_path for item in items] == [
        "inventory_providers/git-shared.yaml",
        "inventory_providers/netbox-shared.yaml",
    ]


@pytest.mark.asyncio
async def test_inventory_provider_adapter_restores_soft_deleted_deterministic_row(
    db_session,
) -> None:
    deleted_at = datetime.now(UTC)
    db_session.add(
        InventoryProviderConfig(
            id="netbox:primary",
            provider_type="netbox",
            name="primary",
            enabled=False,
            config={"url": "https://old-netbox.example", "token_ref": "vault://netbox/old"},
            config_version=1,
            deleted_at=deleted_at,
            deleted_by="tester",
        )
    )
    await db_session.commit()

    with registered_token_provider_type("netbox"):
        await InventoryProviderConfigAdapter().apply_upsert(
            db_session,
            natural_key="netbox:primary",
            payload={
                "name": "primary",
                "provider_type": "netbox",
                "enabled": True,
                "config": {"url": "https://netbox.example", "token_ref": "vault://netbox/token"},
            },
        )
    await db_session.commit()

    restored = (
        await db_session.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == "netbox:primary")
        )
    ).scalar_one()
    assert restored.deleted_at is None
    assert restored.deleted_by is None
    assert restored.enabled is True
    assert restored.config_version == 2


@pytest.mark.asyncio
async def test_inventory_provider_git_repository_reference_import_resolves_uuid(
    db_session,
) -> None:
    repo = GitRepository(
        id=uuid4(),
        name="inv-repo",
        url="https://example.com/inv.git",
        branch="main",
    )
    db_session.add(repo)
    await db_session.flush()

    with registered_git_reference_provider_type("git"):
        await InventoryProviderConfigAdapter().apply_upsert(
            db_session,
            natural_key="git:inv",
            payload={
                "name": "inv",
                "provider_type": "git",
                "enabled": True,
                "config": {
                    "git_repository": "inv-repo",
                    "branch": "main",
                    "path": "inventory",
                },
            },
        )
    await db_session.flush()

    row = (
        await db_session.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == "git:inv")
        )
    ).scalar_one()
    assert row.config["git_repo_id"] == str(repo.id)
    assert "git_repository" not in row.config


@pytest.mark.asyncio
async def test_inventory_provider_git_repository_reference_export_emits_name(
    db_session,
) -> None:
    repo = GitRepository(
        id=uuid4(),
        name="inv-repo",
        url="https://example.com/inv.git",
        branch="main",
    )
    db_session.add(repo)
    db_session.add(
        InventoryProviderConfig(
            id="git:inv",
            provider_type="git",
            name="inv",
            enabled=True,
            config={"git_repo_id": str(repo.id), "branch": "main", "path": "inventory"},
            config_version=1,
        )
    )
    await db_session.flush()

    with registered_git_reference_provider_type("git"):
        items = await InventoryProviderConfigAdapter().export_items(db_session)

    [item] = items
    config = item.payload["config"]
    assert config["git_repository"] == "inv-repo"
    assert "git_repo_id" not in config


@pytest.mark.asyncio
async def test_inventory_provider_git_repository_reference_export_skips_deleted_repo(
    db_session,
) -> None:
    """A soft-deleted repository is dangling: the raw UUID stays in the export."""
    repo = GitRepository(
        id=uuid4(),
        name="gone-repo",
        url="https://example.com/gone.git",
        branch="main",
        deleted_at=datetime.now(UTC),
    )
    db_session.add(repo)
    db_session.add(
        InventoryProviderConfig(
            id="git:inv",
            provider_type="git",
            name="inv",
            enabled=True,
            config={"git_repo_id": str(repo.id), "branch": "main", "path": "inventory"},
            config_version=1,
        )
    )
    await db_session.flush()

    with registered_git_reference_provider_type("git"):
        items = await InventoryProviderConfigAdapter().export_items(db_session)

    [item] = items
    config = item.payload["config"]
    assert config["git_repo_id"] == str(repo.id)
    assert "git_repository" not in config


@pytest.mark.asyncio
async def test_inventory_provider_git_repository_reference_reimport_is_noop(
    db_session,
) -> None:
    repo = GitRepository(
        id=uuid4(),
        name="inv-repo",
        url="https://example.com/inv.git",
        branch="main",
    )
    db_session.add(repo)
    await db_session.flush()

    adapter = InventoryProviderConfigAdapter()
    with registered_git_reference_provider_type("git"):
        await adapter.apply_upsert(
            db_session,
            natural_key="git:inv",
            payload={
                "name": "inv",
                "provider_type": "git",
                "enabled": True,
                "config": {
                    "git_repository": "inv-repo",
                    "branch": "main",
                    "path": "inventory",
                },
            },
        )
        await db_session.flush()

        [exported] = await adapter.export_items(db_session)
        assert exported.payload["config"]["git_repository"] == "inv-repo"
        assert "git_repo_id" not in exported.payload["config"]

        # Re-importing the exported (name-form) bundle must not change the stored row,
        # and its live payload must match the exported form so the plan engine sees a NOOP.
        await adapter.apply_upsert(
            db_session, natural_key="git:inv", payload=dict(exported.payload)
        )
        await db_session.flush()
        live = (await adapter.load_live_payloads(db_session))["git:inv"]

    row = (
        await db_session.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == "git:inv")
        )
    ).scalar_one()
    assert row.config_version == 1
    assert stable_hash(exported.payload) == stable_hash(live)


@pytest.mark.asyncio
async def test_inventory_provider_git_repository_reference_unknown_name_raises(
    db_session,
) -> None:
    with registered_git_reference_provider_type("git"):
        with pytest.raises(PlatformSyncError) as excinfo:
            await InventoryProviderConfigAdapter().apply_upsert(
                db_session,
                natural_key="git:inv",
                payload={
                    "name": "inv",
                    "provider_type": "git",
                    "enabled": True,
                    "config": {
                        "git_repository": "missing-repo",
                        "branch": "main",
                        "path": "inventory",
                    },
                },
            )

    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "missing-repo" in excinfo.value.detail
    rows = (await db_session.execute(select(InventoryProviderConfig))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_inventory_provider_git_repository_reference_ambiguous_raises(
    db_session,
) -> None:
    """A bundle carrying both the alias and the raw uuid key is ambiguous."""
    with registered_git_reference_provider_type("git"):
        with pytest.raises(PlatformSyncError) as excinfo:
            await InventoryProviderConfigAdapter().apply_upsert(
                db_session,
                natural_key="git:inv",
                payload={
                    "name": "inv",
                    "provider_type": "git",
                    "enabled": True,
                    "config": {
                        "git_repository": "inv-repo",
                        "git_repo_id": "00000000-0000-0000-0000-000000000001",
                        "branch": "main",
                        "path": "inventory",
                    },
                },
            )

    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "both" in excinfo.value.detail


@pytest.mark.asyncio
async def test_notification_destination_base_type_imports(db_session) -> None:
    await NotificationDestinationAdapter().apply_upsert(
        db_session,
        natural_key="ops-shoutrrr",
        payload={
            "name": "ops-shoutrrr",
            "type": "shoutrrr",
            "enabled": True,
            "config_json": {"url_secret": "{{ secret('vault://x/url') }}"},
        },
    )
    await db_session.flush()
    row = (
        await db_session.execute(
            select(NotificationDestination).where(NotificationDestination.name == "ops-shoutrrr")
        )
    ).scalar_one()
    assert row.type == "shoutrrr"


@pytest.mark.asyncio
async def test_notification_destination_preset_type_imports(db_session, monkeypatch) -> None:
    info = DestinationTypeInfo(
        destination_type="discord",
        display_name="Discord",
        description="",
        config_schema={"required": ["token", "webhook_id"]},
        base_transport="shoutrrr",
    )
    monkeypatch.setattr(
        notification_registry, "get_destination_type", lambda t: info if t == "discord" else None
    )
    await NotificationDestinationAdapter().apply_upsert(
        db_session,
        natural_key="ops-discord",
        payload={
            "name": "ops-discord",
            "type": "discord",
            "enabled": True,
            "config_json": {
                "token": "{{ secret('vault://x/token') }}",
                "webhook_id": "demo-webhook-id",
            },
        },
    )
    await db_session.flush()
    row = (
        await db_session.execute(
            select(NotificationDestination).where(NotificationDestination.name == "ops-discord")
        )
    ).scalar_one()
    assert row.type == "discord"
    assert row.config_json["webhook_id"] == "demo-webhook-id"


@pytest.mark.asyncio
async def test_notification_destination_unknown_type_raises(db_session, monkeypatch) -> None:
    monkeypatch.setattr(notification_registry, "get_destination_type", lambda t: None)
    with pytest.raises(PlatformSyncError) as excinfo:
        await NotificationDestinationAdapter().apply_upsert(
            db_session,
            natural_key="ops-bogus",
            payload={"name": "ops-bogus", "type": "bogus", "config_json": {}},
        )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "bogus" in excinfo.value.detail


@pytest.mark.asyncio
async def test_notification_destination_preset_missing_required_raises(
    db_session, monkeypatch
) -> None:
    info = DestinationTypeInfo(
        destination_type="discord",
        display_name="Discord",
        description="",
        config_schema={"required": ["token", "webhook_id"]},
        base_transport="shoutrrr",
    )
    monkeypatch.setattr(
        notification_registry, "get_destination_type", lambda t: info if t == "discord" else None
    )
    with pytest.raises(PlatformSyncError) as excinfo:
        await NotificationDestinationAdapter().apply_upsert(
            db_session,
            natural_key="ops-discord",
            payload={
                "name": "ops-discord",
                "type": "discord",
                "config_json": {"token": "{{ secret('vault://x/token') }}"},
            },
        )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "webhook_id" in excinfo.value.detail


@pytest.mark.asyncio
async def test_permission_override_rejects_identity_mismatch(db_session) -> None:
    adapter = PermissionOverrideAdapter()

    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="GET /api/devices",
            payload={"method": "POST", "path": "/api/devices", "policy": "allow"},
        )

    assert excinfo.value.code == "BUNDLE_INVALID"
    result = await db_session.execute(select(PermissionOverride))
    assert result.scalars().all() == []


@pytest.mark.asyncio
async def test_permission_override_accepts_registered_demo_route(db_session) -> None:
    adapter = PermissionOverrideAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="POST /orgs",
        payload={"method": "POST", "path": "/orgs", "policy": "admin"},
    )
    await db_session.flush()

    row = (await db_session.execute(select(PermissionOverride))).scalar_one()
    assert (row.method, row.path, row.policy) == ("POST", "/orgs", "admin")


@pytest.mark.asyncio
async def test_permission_override_rejects_unregistered_route(db_session) -> None:
    adapter = PermissionOverrideAdapter()
    with pytest.raises(PlatformSyncError, match="not registered"):
        await adapter.apply_upsert(
            db_session,
            natural_key="POST /api/v1/orgs",
            payload={"method": "POST", "path": "/api/v1/orgs", "policy": "admin"},
        )


@pytest.mark.asyncio
async def test_permission_action_override_rejects_identity_mismatch(db_session) -> None:
    adapter = PermissionActionOverrideAdapter()

    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="flow:view",
            payload={"action": "flow:manage", "policy": "admin"},
        )

    assert excinfo.value.code == "BUNDLE_INVALID"
    result = await db_session.execute(select(PermissionActionOverride))
    assert result.scalars().all() == []


@pytest.mark.asyncio
async def test_permission_action_override_accepts_registered_action(db_session) -> None:
    adapter = PermissionActionOverrideAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="flow:view",
        payload={"action": "flow:view", "policy": "admin"},
    )
    await db_session.flush()

    row = (await db_session.execute(select(PermissionActionOverride))).scalar_one()
    assert (row.action, row.policy) == ("flow:view", "admin")

    # A second upsert updates the existing row in place instead of duplicating it.
    await adapter.apply_upsert(
        db_session,
        natural_key="flow:view",
        payload={"action": "flow:view", "policy": "operator"},
    )
    await db_session.flush()
    rows = (await db_session.execute(select(PermissionActionOverride))).scalars().all()
    assert [(r.action, r.policy) for r in rows] == [("flow:view", "operator")]


@pytest.mark.asyncio
async def test_permission_action_override_rejects_unknown_action(db_session) -> None:
    adapter = PermissionActionOverrideAdapter()
    with pytest.raises(PlatformSyncError, match="not registered"):
        await adapter.apply_upsert(
            db_session,
            natural_key="flow:teleport",
            payload={"action": "flow:teleport", "policy": "admin"},
        )


@pytest.mark.asyncio
async def test_permission_action_override_rejects_incompatible_policy(db_session) -> None:
    adapter = PermissionActionOverrideAdapter()

    # Structural actions (public/internal/custom) cannot be reallocated.
    with pytest.raises(PlatformSyncError, match="not valid") as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="system:health",
            payload={"action": "system:health", "policy": "admin"},
        )
    assert excinfo.value.code == "BUNDLE_INVALID"

    # Neither can the pinned permission:manage, so a synced bundle cannot hand
    # the permission matrix to a lower role either.
    with pytest.raises(PlatformSyncError, match="not valid") as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="permission:manage",
            payload={"action": "permission:manage", "policy": "operator"},
        )
    assert excinfo.value.code == "BUNDLE_INVALID"

    # A target-org policy needs {org_ref} on every route of the action.
    with pytest.raises(PlatformSyncError, match="not valid"):
        await adapter.apply_upsert(
            db_session,
            natural_key="flow:view",
            payload={"action": "flow:view", "policy": "org_admin"},
        )

    result = await db_session.execute(select(PermissionActionOverride))
    assert result.scalars().all() == []


@pytest.mark.asyncio
async def test_permission_action_override_exports_ordered_by_action(db_session) -> None:
    db_session.add_all(
        [
            PermissionActionOverride(id=uuid4(), action="run:trigger", policy="admin"),
            PermissionActionOverride(id=uuid4(), action="flow:view", policy="operator"),
        ]
    )
    await db_session.flush()

    adapter = PermissionActionOverrideAdapter()
    items = await adapter.export_items(db_session)

    assert [item.natural_key for item in items] == ["flow:view", "run:trigger"]
    assert [item.relative_path for item in items] == [
        "permission_action_overrides/flow-view.yaml",
        "permission_action_overrides/run-trigger.yaml",
    ]
    assert items[0].payload == {"action": "flow:view", "policy": "operator"}
    for item in items:
        adapter.export_payload_model().model_validate(item.payload)

    live = await adapter.load_live_payloads(db_session)
    assert set(live) == {"flow:view", "run:trigger"}


@pytest.mark.asyncio
async def test_schedule_adapter_rejects_invalid_cadence(db_session) -> None:
    adapter = ScheduleAdapter()

    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="bad-once",
            payload={
                "name": "bad-once",
                "schedule_type": "one_time",
                "cron_expression": "0 * * * *",
            },
        )

    assert excinfo.value.code == "BUNDLE_INVALID"
    result = await db_session.execute(select(Schedule))
    assert result.scalars().all() == []


@pytest.mark.asyncio
async def test_schedule_adapter_preserves_runtime_timestamps_when_omitted(db_session) -> None:
    """last_run_at is run HISTORY and survives any re-import; next_run_at is
    DERIVED from the cadence, so a re-import that changes the cron recomputes
    it (the stale value would fire on the old timetable). Preservation of
    next_run_at under an unchanged cadence is covered separately below."""
    last_run_at = datetime.now(UTC) - timedelta(hours=1)
    next_run_at = datetime.now(UTC) + timedelta(hours=1)
    existing = Schedule(
        id=uuid4(),
        name="nightly",
        flow_name="",
        flow_definition_version=1,
        schedule_type=ScheduleType.RECURRING,
        status=ScheduleStatus.ACTIVE,
        cron_expression="0 * * * *",
        interval_seconds=None,
        timezone="UTC",
        related_targets_json={},
        params_json={},
        last_run_at=last_run_at,
        next_run_at=next_run_at,
    )
    db_session.add(existing)
    await db_session.commit()

    adapter = ScheduleAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="nightly",
        payload={
            "name": "nightly",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "5 * * * *",
        },
    )
    await db_session.commit()
    await db_session.refresh(existing)

    assert existing.cron_expression == "5 * * * *"
    assert existing.last_run_at is not None
    assert existing.next_run_at is not None
    assert existing.last_run_at.replace(tzinfo=UTC) == last_run_at
    # Cadence changed (":0" -> ":5"): the stale next fire was recomputed.
    assert existing.next_run_at.replace(tzinfo=UTC) != next_run_at
    assert existing.next_run_at.minute == 5


@pytest.mark.asyncio
async def test_schedule_adapter_honors_explicit_flow_definition_version(db_session) -> None:
    older = FlowDefinition(
        id=uuid4(),
        name="deploy-flow",
        version=1,
        definition_json={"nodes": [], "edges": []},
        schema_version=2,
    )
    newer = FlowDefinition(
        id=uuid4(),
        name="deploy-flow",
        version=2,
        definition_json={"nodes": [], "edges": []},
        schema_version=2,
    )
    db_session.add_all([older, newer])
    await db_session.commit()

    adapter = ScheduleAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="pinned-schedule",
        payload={
            "name": "pinned-schedule",
            "flow_name": "deploy-flow",
            "flow_definition_version": 1,
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 * * * *",
        },
    )
    await db_session.commit()

    schedule = (
        await db_session.execute(select(Schedule).where(Schedule.name == "pinned-schedule"))
    ).scalar_one()
    assert schedule.flow_id == older.id
    assert schedule.flow_definition_version == 1


@pytest.mark.asyncio
async def test_schedule_adapter_preserves_flow_link_when_flow_fields_omitted(
    db_session,
) -> None:
    flow = FlowDefinition(
        id=uuid4(),
        name="deploy-flow",
        version=2,
        definition_json={"nodes": [], "edges": []},
        schema_version=2,
    )
    existing = Schedule(
        id=uuid4(),
        name="linked-schedule",
        flow_id=flow.id,
        flow_name=flow.name,
        flow_definition_version=flow.version,
        schedule_type=ScheduleType.RECURRING,
        status=ScheduleStatus.ACTIVE,
        cron_expression="0 * * * *",
        interval_seconds=None,
        timezone="UTC",
        related_targets_json={},
        params_json={},
    )
    db_session.add_all([flow, existing])
    await db_session.commit()

    adapter = ScheduleAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="linked-schedule",
        payload={
            "name": "linked-schedule",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "5 * * * *",
        },
    )
    await db_session.commit()
    await db_session.refresh(existing)

    assert existing.cron_expression == "5 * * * *"
    assert existing.flow_id == flow.id
    assert existing.flow_name == flow.name
    assert existing.flow_definition_version == flow.version


@pytest.mark.asyncio
async def test_webhook_adapter_rejects_unknown_auth_mode(db_session) -> None:
    adapter = WebhookEndpointAdapter()

    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="hook-a",
            payload={"name": "hook-a", "auth_mode": "totally-unknown"},
        )

    assert excinfo.value.code == "BUNDLE_INVALID"


@pytest.mark.asyncio
async def test_webhook_adapter_resolves_latest_live_flow_by_name(db_session) -> None:
    older = FlowDefinition(
        id=uuid4(),
        name="deploy-flow",
        version=1,
        definition_json={"nodes": [], "edges": []},
        schema_version=2,
    )
    newer = FlowDefinition(
        id=uuid4(),
        name="deploy-flow",
        version=2,
        definition_json={"nodes": [], "edges": []},
        schema_version=2,
    )
    db_session.add_all([older, newer])
    await db_session.commit()

    adapter = WebhookEndpointAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="hook-a",
        payload={"name": "hook-a", "target_flow_name": "deploy-flow"},
    )
    await db_session.commit()

    endpoint = (
        await db_session.execute(select(WebhookEndpoint).where(WebhookEndpoint.name == "hook-a"))
    ).scalar_one()
    assert endpoint.flow_id == newer.id


@pytest.mark.asyncio
async def test_webhook_adapter_update_keeps_the_endpoint_path_token(db_session) -> None:
    """A payload without a token — every Configuration Exchange bundle — must not rotate the URL."""
    flow = FlowDefinition(
        id=uuid4(),
        name="deploy-flow",
        version=1,
        definition_json={"nodes": [], "edges": []},
        schema_version=2,
    )
    db_session.add(flow)
    await db_session.commit()

    adapter = WebhookEndpointAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="hook-a",
        payload={"name": "hook-a", "target_flow_name": "deploy-flow", "description": "v1"},
    )
    await db_session.commit()
    endpoint = (
        await db_session.execute(select(WebhookEndpoint).where(WebhookEndpoint.name == "hook-a"))
    ).scalar_one()
    first_token = endpoint.path_token
    assert first_token

    await adapter.apply_upsert(
        db_session,
        natural_key="hook-a",
        payload={"name": "hook-a", "target_flow_name": "deploy-flow", "description": "v2"},
    )
    await db_session.commit()
    await db_session.refresh(endpoint)

    assert endpoint.description == "v2"
    assert endpoint.path_token == first_token


@pytest.mark.asyncio
async def test_webhook_adapter_honours_a_free_requested_token_and_dodges_a_taken_one(
    db_session,
) -> None:
    """Platform Sync payloads carry the token: keep it while free, mint one on conflict."""
    flow = FlowDefinition(
        id=uuid4(),
        name="deploy-flow",
        version=1,
        definition_json={"nodes": [], "edges": []},
        schema_version=2,
    )
    db_session.add(flow)
    await db_session.commit()

    adapter = WebhookEndpointAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="hook-a",
        payload={"name": "hook-a", "target_flow_name": "deploy-flow", "path_token": "hook-a-tok"},
    )
    await adapter.apply_upsert(
        db_session,
        natural_key="hook-b",
        payload={"name": "hook-b", "target_flow_name": "deploy-flow", "path_token": "hook-a-tok"},
    )
    await db_session.commit()

    rows = {
        row.name: row.path_token
        for row in (await db_session.execute(select(WebhookEndpoint))).scalars().all()
    }
    assert rows["hook-a"] == "hook-a-tok"
    assert rows["hook-b"] != "hook-a-tok"
    assert rows["hook-b"].startswith("hook-b-")


@pytest.mark.asyncio
async def test_webhook_adapter_accepts_legacy_single_entry_target_flow_names(db_session) -> None:
    flow = FlowDefinition(
        id=uuid4(),
        name="deploy-flow",
        version=1,
        definition_json={"nodes": [], "edges": []},
        schema_version=2,
    )
    db_session.add(flow)
    await db_session.commit()

    adapter = WebhookEndpointAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="hook-legacy",
        payload={"name": "hook-legacy", "target_flow_names": ["deploy-flow"]},
    )
    await db_session.commit()

    endpoint = (
        await db_session.execute(
            select(WebhookEndpoint).where(WebhookEndpoint.name == "hook-legacy")
        )
    ).scalar_one()
    assert endpoint.flow_id == flow.id


@pytest.mark.asyncio
async def test_webhook_adapter_rejects_legacy_repeated_target_flow_name(db_session) -> None:
    """A repeated name is still a multi-entry list, and stays a rejection.

    Deduplicating first would let this alias accept a bundle that the
    config-exchange import of the same YAML rejects, so the same file would
    behave differently depending on which route loaded it.
    """
    adapter = WebhookEndpointAdapter()

    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="hook-repeat",
            payload={"name": "hook-repeat", "target_flow_names": ["deploy-flow", "deploy-flow"]},
        )

    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "exactly one flow" in str(excinfo.value)


@pytest.mark.asyncio
async def test_webhook_adapter_rejects_legacy_multi_entry_target_flow_names(db_session) -> None:
    adapter = WebhookEndpointAdapter()

    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="hook-multi",
            payload={"name": "hook-multi", "target_flow_names": ["deploy-flow", "other-flow"]},
        )

    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "exactly one flow" in str(excinfo.value)


@pytest.mark.asyncio
async def test_schedule_adapter_computes_next_run_for_imported_active(db_session) -> None:
    """An imported ACTIVE schedule must get a next_run_at — bundles omit
    runtime fields, and the due-schedules poller skips NULL next_run_at, so
    without this the schedule never fires (and the UI shows no next run)."""
    adapter = ScheduleAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="hourly-sweep",
        payload={
            "name": "hourly-sweep",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 * * * *",
            "enabled": True,
        },
    )
    await db_session.commit()

    row = (
        await db_session.execute(select(Schedule).where(Schedule.name == "hourly-sweep"))
    ).scalar_one()
    assert row.status == ScheduleStatus.ACTIVE
    assert row.next_run_at is not None
    assert row.next_run_at.replace(tzinfo=UTC) > datetime.now(UTC)

    # Re-import of an existing row with NULL next_run_at repairs it too.
    row.next_run_at = None
    await db_session.commit()
    await adapter.apply_upsert(
        db_session,
        natural_key="hourly-sweep",
        payload={
            "name": "hourly-sweep",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 * * * *",
        },
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert row.next_run_at is not None


@pytest.mark.asyncio
async def test_schedule_adapter_recomputes_next_run_on_cadence_change(db_session) -> None:
    """A re-import that changes the cadence (or re-enables a disabled
    schedule) must recompute the stale next_run_at instead of keeping the
    old timetable; an explicit payload next_run_at stays authoritative."""
    adapter = ScheduleAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="cadence-shift",
        payload={
            "name": "cadence-shift",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 * * * *",
            "enabled": True,
        },
    )
    await db_session.commit()
    row = (
        await db_session.execute(select(Schedule).where(Schedule.name == "cadence-shift"))
    ).scalar_one()

    # Simulate a stale value from the old hourly cadence, then re-import with
    # a far-future monthly cadence: the stale near-term fire must be replaced.
    stale = datetime.now(UTC) + timedelta(minutes=5)
    row.next_run_at = stale
    await db_session.commit()
    await adapter.apply_upsert(
        db_session,
        natural_key="cadence-shift",
        payload={
            "name": "cadence-shift",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 0 1 * *",  # monthly
        },
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert row.next_run_at is not None
    assert row.next_run_at.replace(tzinfo=UTC) != stale

    # Unchanged cadence keeps the computed value untouched...
    kept = row.next_run_at
    await adapter.apply_upsert(
        db_session,
        natural_key="cadence-shift",
        payload={
            "name": "cadence-shift",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 0 1 * *",
        },
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert row.next_run_at == kept

    # ...and an explicit payload value always wins over recomputation.
    explicit = datetime.now(UTC) + timedelta(days=3)
    await adapter.apply_upsert(
        db_session,
        natural_key="cadence-shift",
        payload={
            "name": "cadence-shift",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 * * * *",
            "next_run_at": explicit.isoformat(),
        },
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert row.next_run_at.replace(tzinfo=UTC) == explicit

    # Re-enabling a DISABLED schedule with a stale next_run_at recomputes it
    # for the cadence instead of retaining the pre-pause timetable.
    row.status = ScheduleStatus.DISABLED
    stale_paused = datetime.now(UTC) - timedelta(days=1)
    row.next_run_at = stale_paused
    await db_session.commit()
    await adapter.apply_upsert(
        db_session,
        natural_key="cadence-shift",
        payload={
            "name": "cadence-shift",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 * * * *",
            "enabled": True,
        },
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert row.status == ScheduleStatus.ACTIVE
    assert row.next_run_at is not None
    assert row.next_run_at.replace(tzinfo=UTC) > datetime.now(UTC)


@pytest.mark.asyncio
async def test_schedule_adapter_maps_enabled_false_to_disabled(db_session) -> None:
    """`enabled: false` (bundle shorthand) was silently ignored — the payload
    field existed but never mapped to status, importing as ACTIVE."""
    adapter = ScheduleAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="paused-audit",
        payload={
            "name": "paused-audit",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 9 1 * *",
            "enabled": False,
        },
    )
    await db_session.commit()

    row = (
        await db_session.execute(select(Schedule).where(Schedule.name == "paused-audit"))
    ).scalar_one()
    assert row.status == ScheduleStatus.DISABLED
    assert row.next_run_at is None


@pytest.mark.asyncio
async def test_schedule_adapter_disabling_active_schedule_clears_next_run(db_session) -> None:
    """Re-importing an ACTIVE schedule with enabled:false (same cadence) must
    clear the stale next_run_at — a paused schedule advertising the old
    timetable's next fire misleads the UI and the poller."""
    adapter = ScheduleAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="pausable-sweep",
        payload={
            "name": "pausable-sweep",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 * * * *",
            "enabled": True,
        },
    )
    await db_session.commit()
    row = (
        await db_session.execute(select(Schedule).where(Schedule.name == "pausable-sweep"))
    ).scalar_one()
    assert row.status == ScheduleStatus.ACTIVE
    assert row.next_run_at is not None

    await adapter.apply_upsert(
        db_session,
        natural_key="pausable-sweep",
        payload={
            "name": "pausable-sweep",
            "schedule_type": ScheduleType.RECURRING.value,
            "cron_expression": "0 * * * *",
            "enabled": False,
        },
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert row.status == ScheduleStatus.DISABLED
    assert row.next_run_at is None


@pytest.mark.asyncio
async def test_inventory_provider_export_refuses_a_stored_config_that_does_not_validate(
    db_session,
) -> None:
    """`config: {}` would import as an empty provider; the export names the problem instead."""
    db_session.add(
        InventoryProviderConfig(
            id="tokenprov:broken",
            provider_type="tokenprov",
            name="broken",
            enabled=True,
            config={"url": "https://x", "token_ref": "vault://t", "legacy_key": "old"},
            config_version=1,
        )
    )
    await db_session.commit()

    with registered_token_provider_type("tokenprov"):
        with pytest.raises(PlatformSyncError) as excinfo:
            await InventoryProviderConfigAdapter().export_items(db_session)

    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"
    assert "tokenprov:broken" in str(excinfo.value.detail)
    assert "legacy_key" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_inventory_provider_sync_interval_round_trips_through_a_bundle(db_session) -> None:
    """A manual-only provider (0) stays manual after import; absent means the default."""
    db_session.add(
        InventoryProviderConfig(
            id="tokenprov:manual",
            provider_type="tokenprov",
            name="manual",
            enabled=True,
            config={"url": "https://x", "token_ref": "vault://t"},
            config_version=1,
            sync_interval_seconds=0,
        )
    )
    await db_session.commit()

    with registered_token_provider_type("tokenprov"):
        items = await InventoryProviderConfigAdapter().export_items(db_session)
        exported = next(item for item in items if item.natural_key == "tokenprov:manual")
        assert exported.payload["sync_interval_seconds"] == 0

        await InventoryProviderConfigAdapter().apply_upsert(
            db_session,
            natural_key="tokenprov:fresh",
            payload={
                "name": "fresh",
                "provider_type": "tokenprov",
                "enabled": True,
                "config": {"url": "https://x", "token_ref": "vault://t"},
                "sync_interval_seconds": 0,
            },
        )
        await InventoryProviderConfigAdapter().apply_upsert(
            db_session,
            natural_key="tokenprov:defaulted",
            payload={
                "name": "defaulted",
                "provider_type": "tokenprov",
                "enabled": True,
                "config": {"url": "https://x", "token_ref": "vault://t"},
            },
        )
    await db_session.commit()

    rows = {
        row.name: row
        for row in (
            await db_session.execute(
                select(InventoryProviderConfig).where(
                    InventoryProviderConfig.provider_type == "tokenprov"
                )
            )
        )
        .scalars()
        .all()
    }
    assert rows["fresh"].sync_interval_seconds == 0
    assert rows["defaulted"].sync_interval_seconds == 1800


@pytest.mark.asyncio
async def test_inventory_provider_import_invalidates_the_preview_cache(
    db_session, monkeypatch
) -> None:
    from apps.api.services.sync.serialization.adapters import inventory_provider_config as mod

    invalidated: list[str] = []

    class FakeCache:
        def invalidate_provider(self, provider_id: str) -> None:
            invalidated.append(provider_id)

    monkeypatch.setattr(mod, "get_preview_cache", lambda: FakeCache())

    with registered_token_provider_type("tokenprov"):
        await InventoryProviderConfigAdapter().apply_upsert(
            db_session,
            natural_key="tokenprov:cached",
            payload={
                "name": "cached",
                "provider_type": "tokenprov",
                "enabled": True,
                "config": {"url": "https://x", "token_ref": "vault://t"},
            },
        )

    assert invalidated == ["tokenprov:cached"]


@pytest.mark.asyncio
async def test_inventory_provider_adapter_round_trips_object_types(db_session) -> None:
    adapter = InventoryProviderConfigAdapter()
    base_payload = {
        "name": "scoped",
        "provider_type": "netbox",
        "enabled": True,
        "config": {"url": "https://netbox.example", "token_ref": "vault://netbox/token"},
    }
    with registered_object_type_provider_type("netbox", "ip_prefix", "vlan"):
        await adapter.apply_upsert(
            db_session,
            natural_key="netbox:scoped",
            payload={**base_payload, "object_types": ["vlan", "vlan"]},
        )
        await db_session.commit()
        row = (
            await db_session.execute(
                select(InventoryProviderConfig).where(InventoryProviderConfig.id == "netbox:scoped")
            )
        ).scalar_one()
        assert row.object_types == ["vlan"]

        items = await adapter.export_items(db_session)
        exported = next(item.payload for item in items if item.natural_key == "netbox:scoped")
        assert exported["object_types"] == ["vlan"]

        # A bundle without the key means "every served type" and re-evaluates
        # the schedule so the next sync applies it.
        row.next_sync_at = datetime.now(UTC) + timedelta(hours=1)
        await db_session.commit()
        await adapter.apply_upsert(db_session, natural_key="netbox:scoped", payload=base_payload)
        await db_session.commit()
        await db_session.refresh(row)
        assert row.object_types is None
        assert row.next_sync_at is None

        with pytest.raises(PlatformSyncError) as unserved:
            await adapter.apply_upsert(
                db_session,
                natural_key="netbox:scoped",
                payload={**base_payload, "object_types": ["rack"]},
            )
        assert "rack" in str(unserved.value)
        with pytest.raises(PlatformSyncError) as malformed:
            await adapter.apply_upsert(
                db_session,
                natural_key="netbox:scoped",
                payload={**base_payload, "object_types": "vlan"},
            )
        assert "list of object type ids" in str(malformed.value)
