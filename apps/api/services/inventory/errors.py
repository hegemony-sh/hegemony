# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Re-export shim for inventory provider error types.

The error envelope and exception now live in ``hegemony_inventory_sdk`` so out-of-tree
providers raise the same types core handles. New code should import from
``hegemony_inventory_sdk`` directly.
"""

from __future__ import annotations

from hegemony_inventory_sdk import (
    InventoryProviderError as InventoryProviderError,
    ProviderErrorEnvelope as ProviderErrorEnvelope,
    not_supported as not_supported,
)

__all__ = [
    "InventoryProviderError",
    "ProviderErrorEnvelope",
    "not_supported",
]
