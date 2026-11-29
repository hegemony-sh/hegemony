# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Database integration tests for API routers.

These tests use an in-memory SQLite database to test router endpoints
with real database operations. Imports fixtures from conftest_db.py.

Run with: pytest tests/test_db_integration.py -v
"""

from uuid import uuid4

import pytest
from sqlalchemy import select

# Import fixtures from conftest_db
pytest_plugins = ["tests.conftest_db"]


# ============================================================
# Device Model Tests
# ============================================================


class TestDeviceModel:
    """Tests for Device model CRUD operations."""

    @pytest.mark.asyncio
    async def test_create_device(self, db_session, sample_site):
        """Test creating a device."""
        from apps.api.models import Device

        device = Device(
            id=uuid4(),
            name="new-router",
            hostname="new-router",
            mgmt_host="192.168.1.1",
            mgmt_ips=["192.168.1.1"],
            platform="ios-xe",
            site_id=sample_site.id,
            access_config={
                "ssh": {
                    "username_ref": "{{ env('TEST_SSH_USER') }}",
                    "password_ref": "{{ env('TEST_SSH_PASS') }}",
                }
            },
            tags={"role": "edge"},
        )
        db_session.add(device)
        await db_session.commit()

        assert device.id is not None
        assert device.hostname == "new-router"

    @pytest.mark.asyncio
    async def test_query_device_by_tags(self, db_session, sample_device):
        """Test querying devices by tags."""
        from apps.api.models import Device

        # Query devices with role=core tag
        result = await db_session.execute(select(Device))
        devices = result.scalars().all()

        # Filter by tags in Python (SQLite doesn't support JSONB operators)
        core_devices = [d for d in devices if d.tags.get("role") == "core"]

        assert len(core_devices) == 1
        assert core_devices[0].id == sample_device.id


# ============================================================
# Site Model Tests
# ============================================================


class TestSiteModel:
    """Tests for Site model operations."""

    @pytest.mark.asyncio
    async def test_create_site_hierarchy(self, db_session):
        """Test creating a site hierarchy."""
        from sqlalchemy.orm import selectinload

        from apps.api.models import Site

        # Create parent site
        parent = Site(
            id=uuid4(),
            name="Global",
            tags={"level": "root"},
        )
        db_session.add(parent)
        await db_session.commit()

        # Create child site
        child = Site(
            id=uuid4(),
            name="Europe",
            parent_id=parent.id,
            tags={"level": "region"},
        )
        db_session.add(child)
        await db_session.commit()

        # Verify relationship using eager loading
        result = await db_session.execute(
            select(Site).options(selectinload(Site.children)).where(Site.id == parent.id)
        )
        parent_loaded = result.scalar_one()
        assert len(parent_loaded.children) == 1
        assert parent_loaded.children[0].name == "Europe"

    @pytest.mark.asyncio
    async def test_site_with_devices(self, db_session, sample_site, sample_device):
        """Test site-device relationship."""
        from sqlalchemy.orm import selectinload

        from apps.api.models import Site

        # Reload with eager loading
        result = await db_session.execute(
            select(Site).options(selectinload(Site.devices)).where(Site.id == sample_site.id)
        )
        site_loaded = result.scalar_one()

        assert len(site_loaded.devices) == 1
        assert site_loaded.devices[0].id == sample_device.id


# ============================================================
# Flow Definition Model Tests
# ============================================================


class TestFlowDefinitionModel:
    """Tests for FlowDefinition model operations."""

    @pytest.mark.asyncio
    async def test_create_flow(self, db_session):
        """Test creating a flow definition."""
        from apps.api.models import FlowDefinition

        flow = FlowDefinition(
            id=uuid4(),
            name="Test Flow",
            description="A test flow",
            definition_json={
                "version": "1.0",
                "nodes": [
                    {"node_id": "start", "node_type": "start"},
                    {"node_id": "end", "node_type": "terminal"},
                ],
                "edges": [{"from_node": "start", "to_node": "end"}],
            },
            version=1,
        )
        db_session.add(flow)
        await db_session.commit()

        assert flow.id is not None
        assert flow.version == 1

    @pytest.mark.asyncio
    async def test_query_active_flows(self, db_session, sample_flow):
        """Test querying flows (non-deleted)."""
        from apps.api.models import FlowDefinition

        result = await db_session.execute(
            select(FlowDefinition).where(FlowDefinition.deleted_at.is_(None))
        )
        active_flows = result.scalars().all()

        assert len(active_flows) >= 1
        assert any(f.id == sample_flow.id for f in active_flows)


# ============================================================
# Run Model Tests
# ============================================================


class TestRunModel:
    """Tests for Run model operations."""

    @pytest.mark.asyncio
    async def test_create_run(self, db_session, sample_flow):
        """Test creating a run."""
        from apps.api.models import Run
        from packages.core.enums import RunStatus

        run = Run(
            id=uuid4(),
            name="Test Run",
            flow_id=sample_flow.id,
            flow_version=sample_flow.version,
            flow_name=sample_flow.name,
            workflow_id=f"test-workflow-{uuid4().hex[:8]}",
            status=RunStatus.PENDING,
            related_targets_json={},
            display_targets_json={},
        )
        db_session.add(run)
        await db_session.commit()

        assert run.id is not None
        assert run.status == RunStatus.PENDING

    @pytest.mark.asyncio
    async def test_run_flow_relationship(self, db_session, sample_run, sample_flow):
        """Test run-flow relationship."""
        await db_session.refresh(sample_run)

        assert sample_run.flow_id == sample_flow.id


# ============================================================
# Target Resolver Integration Tests
# ============================================================


class TestTargetResolverIntegration:
    """Integration tests for target_resolver with real database."""

    @pytest.mark.asyncio
    async def test_resolve_role_selector(self, db_session):
        """Role selectors contribute no payload; worker resolves at runtime."""
        from apps.api.target_resolver import resolve_targets

        result = await resolve_targets([{"type": "role", "role": "core"}])

        assert result == {"ips": []}

    @pytest.mark.asyncio
    async def test_resolve_ip_selector(self, db_session):
        """IP selectors yield a deduplicated address list."""
        from apps.api.target_resolver import resolve_targets

        result = await resolve_targets([{"type": "ip", "addresses": ["192.0.2.10", "192.0.2.11"]}])

        assert result == {"ips": ["192.0.2.10", "192.0.2.11"]}

    @pytest.mark.asyncio
    async def test_resolve_unsupported_selector_raises(self, db_session):
        from apps.api.target_resolver import resolve_targets

        with pytest.raises(ValueError, match="Unsupported target selector type"):
            await resolve_targets([{"type": "tags", "match": {"role": "core"}}])


# ==========================================================
# Internal OpenBao Backend Auto-Provisioning Tests
# ==========================================================


class TestInternalVaultBackend:
    """Tests for internal Vault backend auto-provisioning helper."""

    @pytest.mark.asyncio
    async def test_ensure_internal_backend_creates_default(self, db_session, monkeypatch, tmp_path):
        from apps.api.models import SecretBackend
        from apps.api.routers.settings import INTERNAL_VAULT_TAG, ensure_internal_vault_backend
        from packages.core.settings import reset_settings

        monkeypatch.setenv("HEGEMONY_SECRETS_DIR", str(tmp_path))
        reset_settings()

        backend = await ensure_internal_vault_backend(db_session)

        assert backend.tag == INTERNAL_VAULT_TAG
        assert backend.is_default is True
        assert backend.enabled is True

        result = await db_session.execute(
            select(SecretBackend).where(SecretBackend.tag == INTERNAL_VAULT_TAG)
        )
        stored = result.scalar_one_or_none()
        assert stored is not None
        assert stored.is_default is True

    @pytest.mark.asyncio
    async def test_ensure_internal_backend_missing_creds_still_creates(
        self, db_session, monkeypatch, tmp_path
    ):
        from apps.api.routers.settings import ensure_internal_vault_backend
        from packages.core.settings import reset_settings

        monkeypatch.setenv("HEGEMONY_SECRETS_DIR", str(tmp_path))
        reset_settings()

        backend = await ensure_internal_vault_backend(db_session)
        assert backend.tag == "vault_internal"

    @pytest.mark.asyncio
    async def test_ensure_internal_backend_preserves_external_default(
        self, db_session, monkeypatch, tmp_path
    ):
        from apps.api.models import SecretBackend
        from apps.api.routers.settings import (
            INTERNAL_VAULT_TAG,
            build_internal_vault_backend_config,
            ensure_internal_vault_backend,
        )
        from packages.core.settings import reset_settings

        monkeypatch.setenv("HEGEMONY_SECRETS_DIR", str(tmp_path))
        reset_settings()

        external_default = SecretBackend(
            tag="vault_external",
            scheme="vault_external",
            name="External Vault",
            type="vault_kv2",
            schema_type="vault_approle",
            is_default=True,
            enabled=True,
            config={
                "address": "https://vault.example.com",
                "kv_mount": "kv",
                "role_id": "{{ env('VAULT_ROLE_ID') }}",
                "secret_id": "{{ env('VAULT_SECRET_ID') }}",
            },
            description="Externally managed Vault",
            created_by="test",
            updated_by="test",
        )
        internal_backend = SecretBackend(
            tag=INTERNAL_VAULT_TAG,
            scheme="vault",
            name="Internal OpenBao",
            type="vault_kv2",
            schema_type="vault_approle",
            is_default=False,
            enabled=True,
            config={"address": "http://old-vault:8200", "kv_mount": "old"},
            description="Managed internal Vault backend (auto-provisioned)",
            created_by="system",
            updated_by="system",
        )
        db_session.add_all([external_default, internal_backend])
        await db_session.commit()

        backend = await ensure_internal_vault_backend(db_session)

        assert backend.id == internal_backend.id
        assert backend.is_default is False
        assert backend.config == build_internal_vault_backend_config()

        await db_session.refresh(external_default)
        assert external_default.is_default is True

    @pytest.mark.asyncio
    async def test_ensure_internal_backend_create_does_not_override_existing_default(
        self, db_session, monkeypatch, tmp_path
    ):
        from apps.api.models import SecretBackend
        from apps.api.routers.settings import INTERNAL_VAULT_TAG, ensure_internal_vault_backend
        from packages.core.settings import reset_settings

        monkeypatch.setenv("HEGEMONY_SECRETS_DIR", str(tmp_path))
        reset_settings()

        external_default = SecretBackend(
            tag="vault_external",
            scheme="vault_external",
            name="External Vault",
            type="vault_kv2",
            schema_type="vault_approle",
            is_default=True,
            enabled=True,
            config={
                "address": "https://vault.example.com",
                "kv_mount": "kv",
                "role_id": "{{ env('VAULT_ROLE_ID') }}",
                "secret_id": "{{ env('VAULT_SECRET_ID') }}",
            },
            description="Externally managed Vault",
            created_by="test",
            updated_by="test",
        )
        db_session.add(external_default)
        await db_session.commit()

        backend = await ensure_internal_vault_backend(db_session)

        assert backend.tag == INTERNAL_VAULT_TAG
        assert backend.is_default is False

        await db_session.refresh(external_default)
        assert external_default.is_default is True

    @pytest.mark.asyncio
    async def test_ensure_internal_backend_ignores_disabled_default_on_create(
        self, db_session, monkeypatch, tmp_path
    ):
        from apps.api.models import SecretBackend
        from apps.api.routers.settings import INTERNAL_VAULT_TAG, ensure_internal_vault_backend
        from packages.core.settings import reset_settings

        monkeypatch.setenv("HEGEMONY_SECRETS_DIR", str(tmp_path))
        reset_settings()

        disabled_default = SecretBackend(
            tag="vault_disabled",
            scheme="vault_disabled",
            name="Disabled Vault",
            type="vault_kv2",
            schema_type="vault_approle",
            is_default=True,
            enabled=False,
            config={
                "address": "https://vault.example.com",
                "kv_mount": "kv",
                "role_id": "{{ env('VAULT_ROLE_ID') }}",
                "secret_id": "{{ env('VAULT_SECRET_ID') }}",
            },
            description="Disabled default backend",
            created_by="test",
            updated_by="test",
        )
        db_session.add(disabled_default)
        await db_session.commit()

        backend = await ensure_internal_vault_backend(db_session)

        assert backend.tag == INTERNAL_VAULT_TAG
        assert backend.is_default is True

        await db_session.refresh(disabled_default)
        assert disabled_default.enabled is False
        assert disabled_default.is_default is False

    @pytest.mark.asyncio
    async def test_ensure_internal_backend_recovers_from_concurrent_create_race(
        self, db_session, monkeypatch, tmp_path
    ):
        from sqlalchemy.exc import IntegrityError
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from apps.api.models import SecretBackend
        from apps.api.routers.settings import (
            INTERNAL_VAULT_DESCRIPTION,
            INTERNAL_VAULT_NAME,
            INTERNAL_VAULT_SCHEMA,
            INTERNAL_VAULT_SCHEME,
            INTERNAL_VAULT_TAG,
            INTERNAL_VAULT_TYPE,
            build_internal_vault_backend_config,
            ensure_internal_vault_backend,
        )
        from packages.core.settings import reset_settings

        monkeypatch.setenv("HEGEMONY_SECRETS_DIR", str(tmp_path))
        reset_settings()

        original_commit = db_session.commit
        commit_attempts = 0

        async def commit_with_race():
            nonlocal commit_attempts
            commit_attempts += 1
            if commit_attempts == 1:
                competing_session_factory = async_sessionmaker(
                    db_session.bind,
                    expire_on_commit=False,
                )
                async with competing_session_factory() as competing_session:
                    competing_session.add(
                        SecretBackend(
                            tag=INTERNAL_VAULT_TAG,
                            scheme=INTERNAL_VAULT_SCHEME,
                            name=INTERNAL_VAULT_NAME,
                            type=INTERNAL_VAULT_TYPE,
                            schema_type=INTERNAL_VAULT_SCHEMA,
                            is_default=False,
                            enabled=True,
                            config=build_internal_vault_backend_config(),
                            description=INTERNAL_VAULT_DESCRIPTION,
                            created_by="system",
                            updated_by="system",
                        )
                    )
                    await competing_session.commit()

                raise IntegrityError(
                    "INSERT INTO secrets_backends", {}, Exception("concurrent create")
                )

            await original_commit()

        monkeypatch.setattr(db_session, "commit", commit_with_race)

        backend = await ensure_internal_vault_backend(db_session)

        assert commit_attempts == 2
        assert backend.tag == INTERNAL_VAULT_TAG
        assert backend.is_default is True

        result = await db_session.execute(
            select(SecretBackend).where(SecretBackend.tag == INTERNAL_VAULT_TAG)
        )
        stored = result.scalar_one()
        assert stored.is_default is True

    @pytest.mark.asyncio
    async def test_ensure_internal_backend_recovers_from_disabled_concurrent_create_race(
        self, db_session, monkeypatch, tmp_path
    ):
        from sqlalchemy.exc import IntegrityError
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from apps.api.models import SecretBackend
        from apps.api.routers.settings import (
            INTERNAL_VAULT_DESCRIPTION,
            INTERNAL_VAULT_NAME,
            INTERNAL_VAULT_SCHEMA,
            INTERNAL_VAULT_SCHEME,
            INTERNAL_VAULT_TAG,
            INTERNAL_VAULT_TYPE,
            build_internal_vault_backend_config,
            ensure_internal_vault_backend,
        )
        from packages.core.settings import reset_settings

        monkeypatch.setenv("HEGEMONY_SECRETS_DIR", str(tmp_path))
        reset_settings()

        original_commit = db_session.commit
        commit_attempts = 0

        async def commit_with_race():
            nonlocal commit_attempts
            commit_attempts += 1
            if commit_attempts == 1:
                competing_session_factory = async_sessionmaker(
                    db_session.bind,
                    expire_on_commit=False,
                )
                async with competing_session_factory() as competing_session:
                    competing_session.add(
                        SecretBackend(
                            tag=INTERNAL_VAULT_TAG,
                            scheme=INTERNAL_VAULT_SCHEME,
                            name=INTERNAL_VAULT_NAME,
                            type=INTERNAL_VAULT_TYPE,
                            schema_type=INTERNAL_VAULT_SCHEMA,
                            is_default=False,
                            enabled=False,
                            config=build_internal_vault_backend_config(),
                            description=INTERNAL_VAULT_DESCRIPTION,
                            created_by="system",
                            updated_by="system",
                        )
                    )
                    await competing_session.commit()

                raise IntegrityError(
                    "INSERT INTO secrets_backends", {}, Exception("concurrent create")
                )

            await original_commit()

        monkeypatch.setattr(db_session, "commit", commit_with_race)

        backend = await ensure_internal_vault_backend(db_session)

        assert commit_attempts == 2
        assert backend.tag == INTERNAL_VAULT_TAG
        assert backend.is_default is True

        result = await db_session.execute(
            select(SecretBackend).where(SecretBackend.tag == INTERNAL_VAULT_TAG)
        )
        stored = result.scalar_one()
        assert stored.is_default is True
