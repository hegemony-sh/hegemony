# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Local inventory provider registration."""

from hegemony_inventory_sdk import Capability, ResourceType

from ...registry import register_provider_type
from .config import LocalProviderConfig
from .provider import LocalInventoryProvider


@register_provider_type(
    provider_type="local",
    display_name="Local inventory",
    description="Hegemony's built-in database inventory",
    capabilities=[Capability.READ.value, Capability.QUERY.value],
    supported_resources=[ResourceType.DEVICE.value, ResourceType.SITE.value],
    config_model=LocalProviderConfig,
    default_config={},
)
def build_local_provider(**kwargs):
    return LocalInventoryProvider(**kwargs)


__all__ = ["LocalInventoryProvider"]
