# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory provider validation error mapping."""

from types import SimpleNamespace

import pytest

from apps.api.services.inventory import validation
from apps.api.services.inventory.errors import InventoryProviderError
from hegemony_inventory_sdk import ProviderErrorCode


@pytest.mark.asyncio
async def test_provider_url_dns_failure_is_safe_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        validation,
        "get_settings",
        lambda: SimpleNamespace(
            inventory_provider_allowed_hosts="",
            inventory_provider_allowed_cidrs="192.0.2.0/24",
        ),
    )

    def fail_resolve(_hostname: str) -> list[str]:
        raise OSError("temporary resolver failure")

    monkeypatch.setattr(validation, "_resolve_addresses", fail_resolve)

    with pytest.raises(InventoryProviderError) as exc_info:
        await validation.validate_provider_url(
            "https://inventory.example",
            provider_id="netbox:primary",
            provider_type="netbox",
            operation="test_connection",
        )

    envelope = exc_info.value.envelope
    assert envelope.code == ProviderErrorCode.UNAVAILABLE
    assert envelope.retryable is True
    assert envelope.message == "Provider hostname resolution failed"


@pytest.mark.asyncio
async def test_provider_url_invalid_resolved_address_is_safe_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        validation,
        "get_settings",
        lambda: SimpleNamespace(
            inventory_provider_allowed_hosts="",
            inventory_provider_allowed_cidrs="192.0.2.0/24",
        ),
    )
    monkeypatch.setattr(validation, "_resolve_addresses", lambda _hostname: ["not-an-ip"])

    with pytest.raises(InventoryProviderError) as exc_info:
        await validation.validate_provider_url(
            "https://inventory.example",
            provider_id="netbox:primary",
            provider_type="netbox",
            operation="test_connection",
        )

    assert exc_info.value.envelope.code == ProviderErrorCode.UNAVAILABLE
    assert exc_info.value.envelope.message == "Provider resolved address is invalid"
    assert exc_info.value.envelope.retryable is False
