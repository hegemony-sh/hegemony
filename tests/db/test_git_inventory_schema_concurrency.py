# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Concurrent Git declarations cannot publish conflicting shared type schemas."""

import asyncio
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from apps.api.models import InventoryDiscoveredObjectType, InventoryProviderConfig
from apps.api.services.inventory.discovery import discover_provider_object_types
from hegemony_inventory_sdk import (
    DiscoveryResult,
    InventoryProvider,
    InventoryProviderError,
    ObjectFieldMapping,
    ObjectTypeSpec,
)
from tests.db import test_inventory_schema_cache_postgresql as pg
from tests.db.test_inventory_schema_cache_postgresql import (
    _LOCK_WAIT_SECONDS,
    _blocked_on_lock,
    _default_org,
    _settle,
)
from tests.inventory_fakes import DiscoveringProvider, registered_discovering_provider_type

sessions = pg.sessions
pytestmark = pg.pytestmark


async def test_conflicting_git_discoveries_serialize_before_publication(sessions):
    suffix = uuid4().hex
    object_type = f"example.{suffix}"
    provider_ids = [f"git:first-{suffix}", f"git:second-{suffix}"]

    def result(attribute_type):
        return DiscoveryResult(
            object_types=(
                ObjectTypeSpec(
                    id=object_type,
                    display_name="Service",
                    field_schema={
                        "type": "object",
                        "properties": {"port": {"type": attribute_type}},
                    },
                ),
            ),
            mappings={
                object_type: ObjectFieldMapping(
                    object_type=object_type, identity="id", name_field="name"
                )
            },
        )

    first_result, second_result = result("integer"), result("string")
    with _default_org(), registered_discovering_provider_type("git", first_result):
        async with sessions() as setup:
            setup.add_all(
                [
                    InventoryProviderConfig(
                        id=provider_id,
                        provider_type="git",
                        name=provider_id,
                        enabled=True,
                        config_version=1,
                        config={},
                    )
                    for provider_id in provider_ids
                ]
            )
            await setup.commit()
        async with sessions() as first, sessions() as second:
            waiting = None
            try:
                await discover_provider_object_types(
                    first,
                    provider_id=provider_ids[0],
                    provider=cast(
                        InventoryProvider,
                        DiscoveringProvider(provider_id=provider_ids[0], result=first_result),
                    ),
                )
                waiting = asyncio.create_task(
                    discover_provider_object_types(
                        second,
                        provider_id=provider_ids[1],
                        provider=cast(
                            InventoryProvider,
                            DiscoveringProvider(provider_id=provider_ids[1], result=second_result),
                        ),
                    )
                )
                await _blocked_on_lock(sessions, wait_events=("advisory",))
                assert not waiting.done()
                await first.commit()
                with pytest.raises(
                    InventoryProviderError, match="conflicts with an existing schema"
                ):
                    await asyncio.wait_for(waiting, timeout=_LOCK_WAIT_SECONDS)
                await second.rollback()
                rows = (
                    (
                        await second.execute(
                            select(InventoryDiscoveredObjectType).where(
                                InventoryDiscoveredObjectType.object_type == object_type
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows) == 1 and rows[0].provider_config_id == provider_ids[0]
            finally:
                if waiting is not None:
                    await _settle(waiting)
                await first.rollback()
                await second.rollback()
                async with sessions() as cleanup:
                    await cleanup.execute(
                        delete(InventoryDiscoveredObjectType).where(
                            InventoryDiscoveredObjectType.provider_config_id.in_(provider_ids)
                        )
                    )
                    await cleanup.execute(
                        delete(InventoryProviderConfig).where(
                            InventoryProviderConfig.id.in_(provider_ids)
                        )
                    )
                    await cleanup.commit()
