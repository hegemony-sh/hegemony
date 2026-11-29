# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Re-export shim for the inventory provider contract.

The contract now lives in the dependency-light ``hegemony_inventory_sdk`` wheel so
out-of-tree provider plugins can depend on it. This module keeps existing
``from apps.api.services.inventory.provider import X`` imports working. New code should
import from ``hegemony_inventory_sdk`` directly.
"""

from __future__ import annotations

from hegemony_inventory_sdk import (
    AccessConfig as AccessConfig,
    ChangeEvent as ChangeEvent,
    DeviceDescriptor as DeviceDescriptor,
    InventoryProvider as InventoryProvider,
    ObjectDescriptor as ObjectDescriptor,
    ProviderCallContext as ProviderCallContext,
    ProviderTestResult as ProviderTestResult,
    ResourceRef as ResourceRef,
    SiteRef as SiteRef,
)

__all__ = [
    "AccessConfig",
    "ChangeEvent",
    "DeviceDescriptor",
    "InventoryProvider",
    "ObjectDescriptor",
    "ProviderCallContext",
    "ProviderTestResult",
    "ResourceRef",
    "SiteRef",
]
