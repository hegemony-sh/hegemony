# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Local inventory provider error behavior."""

from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device
from apps.api.services.inventory.errors import InventoryProviderError
from apps.api.services.inventory.provider import ProviderCallContext
from apps.api.services.inventory.providers.local.provider import LocalInventoryProvider
from hegemony_inventory_sdk import ProviderErrorCode, ResourceType


def _context() -> ProviderCallContext:
    return ProviderCallContext(provider_id="local", operation="get")


@pytest.mark.asyncio
async def test_local_provider_get_missing_device_raises_safe_not_found(
    db_session: AsyncSession,
) -> None:
    provider = LocalInventoryProvider(db=db_session)

    with pytest.raises(InventoryProviderError) as exc_info:
        await provider.get(ResourceType.DEVICE, str(uuid4()), context=_context())

    assert exc_info.value.envelope.code == ProviderErrorCode.NOT_FOUND
    assert exc_info.value.envelope.retryable is False


@pytest.mark.asyncio
async def test_local_provider_get_invalid_id_raises_safe_not_found(
    db_session: AsyncSession,
) -> None:
    provider = LocalInventoryProvider(db=db_session)

    with pytest.raises(InventoryProviderError) as exc_info:
        await provider.get(ResourceType.SITE, "not-a-uuid", context=_context())

    assert exc_info.value.envelope.code == ProviderErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_local_provider_invalid_site_filter_raises_malformed_query(
    db_session: AsyncSession,
) -> None:
    provider = LocalInventoryProvider(db=db_session)

    with pytest.raises(InventoryProviderError) as exc_info:
        await provider.query_devices(
            "site=not-a-uuid",
            context=ProviderCallContext(provider_id="local", operation="query_devices"),
        )

    assert exc_info.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    assert exc_info.value.envelope.retryable is False


def _device(name: str, *, provider_id: str = "local", tags: dict, tags_local: dict) -> Device:
    return Device(
        id=uuid4(),
        provider_id=provider_id,
        external_id=None if provider_id == "local" else f"ext-{name}",
        name=name,
        hostname=name,
        mgmt_host="192.0.2.10",
        mgmt_port=22,
        mgmt_ips=[],
        platform="ios-xe",
        tags=tags,
        tags_local=tags_local,
        descriptive={},
        access_config={},
    )


@pytest.mark.asyncio
async def test_local_provider_serves_only_local_rows_by_their_effective_tags(
    db_session: AsyncSession,
) -> None:
    """The local provider applies the same tag rule as search, over its own rows only.

    A device another provider materialized is that provider's to serve;
    re-describing it as local would give it a second identity keyed on its
    row id.
    """
    local = _device("edge-1", tags={"role": "core"}, tags_local={"role": "edge", "rack": "r1"})
    foreign = _device("edge-2", provider_id="netbox:primary", tags={"role": "edge"}, tags_local={})
    db_session.add_all([local, foreign])
    await db_session.commit()
    provider = LocalInventoryProvider(db=db_session)
    context = ProviderCallContext(provider_id="local", operation="query_devices")

    by_role = await provider.query_devices("tag.role=edge", context=context)
    assert [d.external_id for d in by_role] == [str(local.id)]
    assert by_role[0].tags == {"role": "edge", "rack": "r1"}
    assert await provider.query_devices("tag.role=core", context=context) == []

    everything = await provider.query_devices("", context=context)
    assert [d.external_id for d in everything] == [str(local.id)]


@pytest.mark.asyncio
async def test_local_provider_lists_a_winrm_device(db_session: AsyncSession) -> None:
    """A Windows device saved through the API is listed with its WinRM login.

    Regression: the inventory validation did not know the ``winrm`` scope, so
    listing local devices failed outright once one of them used WinRM.
    """
    windows = _device("win-1", tags={}, tags_local={})
    windows.access_config = {
        "winrm": {
            "username_ref": "Administrator",
            "password_ref": "{{ secret('vault://lab/win/password') }}",
            "verify_tls": False,
        }
    }
    db_session.add(windows)
    await db_session.commit()
    provider = LocalInventoryProvider(db=db_session)

    devices = await provider.query_devices(
        "", context=ProviderCallContext(provider_id="local", operation="query_devices")
    )

    assert [d.access_config for d in devices] == [windows.access_config]


@pytest.mark.asyncio
async def test_local_provider_lists_a_device_with_a_gnmi_port(db_session: AsyncSession) -> None:
    """A device saved through the API with its own gNMI port is listed with it.

    Regression: the inventory validation did not know the ``gnmi`` scope, so
    listing local devices failed outright once one of them had a gNMI port.
    """
    router = _device("srl-1", tags={}, tags_local={})
    router.access_config = {"gnmi": {"port": 57400}}
    db_session.add(router)
    await db_session.commit()
    provider = LocalInventoryProvider(db=db_session)

    devices = await provider.query_devices(
        "", context=ProviderCallContext(provider_id="local", operation="query_devices")
    )

    assert [d.access_config for d in devices] == [{"gnmi": {"port": 57400}}]
