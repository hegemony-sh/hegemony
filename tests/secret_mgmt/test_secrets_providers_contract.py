# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Contract tests for /secrets/providers response shape.

These tests validate the schema contract consumed by UI secret-reference validation.
"""

import re
from uuid import uuid4

import pytest

pytest_plugins = ["tests.conftest_db"]


class TestSecretsProvidersContract:
    """Tests for provider schema stability and dynamic backend inclusion."""

    @pytest.mark.asyncio
    async def test_env_and_file_are_not_offered(self, db_session):
        """env()/file() are platform configuration only, so orgs are never offered them."""
        from apps.api.routers.secrets import get_providers

        providers = await get_providers(db=db_session)

        schemes = {p["scheme"] for p in providers}
        assert "env" not in schemes
        assert "file" not in schemes

    @pytest.mark.asyncio
    async def test_dynamic_provider_included_only_for_enabled_backends(self, db_session):
        from apps.api.models import SecretBackend
        from apps.api.routers.secrets import get_providers

        enabled_backend = SecretBackend(
            id=uuid4(),
            tag="vault_external",
            scheme="vault_external",
            name="External Vault",
            type="vault_kv2",
            schema_type="vault_token",
            is_default=False,
            enabled=True,
            config={"address": "http://vault:8200", "kv_mount": "hegemony"},
        )
        disabled_backend = SecretBackend(
            id=uuid4(),
            tag="vault_disabled",
            scheme="vault_disabled",
            name="Disabled Vault",
            type="vault_kv2",
            schema_type="vault_token",
            is_default=False,
            enabled=False,
            config={"address": "http://vault:8200", "kv_mount": "hegemony"},
        )

        db_session.add(enabled_backend)
        db_session.add(disabled_backend)
        await db_session.commit()

        providers = await get_providers(db=db_session)
        by_scheme = {p["scheme"]: p for p in providers}

        assert "vault_external" in by_scheme
        assert "vault_disabled" not in by_scheme

        dynamic = by_scheme["vault_external"]
        assert set(("scheme", "pattern", "pattern_str", "description")).issubset(dynamic)
        # Ensure pattern is valid regex and can be compiled by UI/runtime consumers
        re.compile(dynamic["pattern"])
        assert dynamic["type"] == "dynamic"
        assert dynamic["backend_id"] == str(enabled_backend.id)
        # Dynamic providers expose Jinja {{ secret('...') }} syntax
        assert "vault_external://" in dynamic["pattern"]
        assert dynamic["pattern_str"] == "{{ secret('vault_external://path/to/key') }}"
