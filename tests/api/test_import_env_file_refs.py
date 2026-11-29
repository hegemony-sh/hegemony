# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Configuration Exchange imports refuse env()/file() in org content only."""

from __future__ import annotations

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, FlowAttachment, SecretBackend, Variable
from apps.api.schemas_config_exchange import CURRENT_SCHEMA_VERSION, ImportRequest
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters.common import reject_env_file_refs
from apps.api.services.sync.serialization.layouts.single_yaml import import_single_yaml
from packages.core.enums import PlatformSyncResourceFamily

REFUSAL = "only available in platform configuration"


async def _import(db: AsyncSession, **sections):
    data = {"schema_version": CURRENT_SCHEMA_VERSION, **sections}
    request = ImportRequest(yaml_content=yaml.dump(data, default_flow_style=False))
    return await import_single_yaml(request, db, created_by=None)


@pytest.mark.asyncio
async def test_device_with_env_ref_is_an_item_error(db_session: AsyncSession):
    result = await _import(
        db_session,
        devices=[
            {
                "name": "router-env",
                "mgmt_host": "10.0.0.1",
                "access_config": {"ssh": {"username_ref": "{{ env('SSH_USER') }}"}},
            }
        ],
    )

    assert any(REFUSAL in error for error in result.devices.errors), result.devices.errors
    assert await db_session.scalar(select(Device).where(Device.name == "router-env")) is None


@pytest.mark.asyncio
async def test_variable_with_file_ref_is_an_item_error(db_session: AsyncSession):
    result = await _import(
        db_session,
        variables=[{"name": "deploy_key", "value": "{{ file('deploy_key') }}"}],
    )

    assert any(REFUSAL in error for error in result.variables.errors), result.variables.errors
    assert await db_session.scalar(select(Variable).where(Variable.name == "deploy_key")) is None


@pytest.mark.asyncio
async def test_flow_attachment_content_is_not_scanned(db_session: AsyncSession):
    """Attachments are files handed to steps, never rendered by the platform."""
    result = await _import(
        db_session,
        flows=[{"name": "att-flow", "definition": {"nodes": [], "edges": []}}],
        flow_attachments=[
            {
                "flow": "att-flow",
                "filename": "template.j2",
                "content": "token={{ env('HOME') }}\n",
            }
        ],
    )

    assert not result.flow_attachments.errors, result.flow_attachments.errors
    attachment = await db_session.scalar(
        select(FlowAttachment).where(FlowAttachment.filename == "template.j2")
    )
    assert attachment is not None


@pytest.mark.asyncio
async def test_secret_backend_config_keeps_env_refs(db_session: AsyncSession):
    """Secret backends are platform configuration: their bootstrap token may use env()."""
    result = await _import(
        db_session,
        secret_backends=[
            {
                "tag": "vault_ext",
                "scheme": "vault_ext",
                "name": "External Vault",
                "type": "vault",
                "config": {
                    "address": "https://vault.example.com",
                    "token": "{{ env('HEGEMONY_EXT_VAULT_TOKEN') }}",
                },
            }
        ],
    )

    assert not result.secret_backends.errors, result.secret_backends.errors
    backend = await db_session.scalar(select(SecretBackend).where(SecretBackend.tag == "vault_ext"))
    assert backend is not None
    assert backend.config["token"] == "{{ env('HEGEMONY_EXT_VAULT_TOKEN') }}"


@pytest.mark.parametrize(
    "family",
    [
        PlatformSyncResourceFamily.SECRET_BACKEND,
        PlatformSyncResourceFamily.INVENTORY_PROVIDER_CONFIG,
        PlatformSyncResourceFamily.SECRET,
    ],
)
def test_platform_families_are_exempt(family):
    reject_env_file_refs(family, {"config": {"token": "{{ env('X') }}"}})


@pytest.mark.parametrize(
    "family",
    [
        PlatformSyncResourceFamily.FLOW,
        PlatformSyncResourceFamily.DEVICE,
        PlatformSyncResourceFamily.VARIABLE,
        PlatformSyncResourceFamily.SCHEDULE,
        PlatformSyncResourceFamily.NOTIFICATION_DESTINATION,
        PlatformSyncResourceFamily.WEBHOOK_ENDPOINT,
        PlatformSyncResourceFamily.GIT_REPOSITORY,
        PlatformSyncResourceFamily.FILE_REPOSITORY,
    ],
)
def test_org_families_are_refused(family):
    with pytest.raises(PlatformSyncError) as raised:
        reject_env_file_refs(family, {"params": {"token": "{{ file('x') }}"}})

    assert raised.value.code == "BUNDLE_INVALID"
    assert REFUSAL in raised.value.detail
