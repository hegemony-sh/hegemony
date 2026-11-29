# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Layout × transport capability matrix for the CX façade.

See techspec §9 for the rationale behind the blocked combinations.
"""

from __future__ import annotations

from packages.core.enums import (
    ConfigExchangeLayout,
    ConfigExchangeOperation,
    ConfigExchangeTransport,
)

# Per techspec §9.2 capability matrix.
SUPPORTED_LAYOUT_TRANSPORTS: dict[ConfigExchangeLayout, frozenset[ConfigExchangeTransport]] = {
    ConfigExchangeLayout.SINGLE_YAML: frozenset(
        {
            ConfigExchangeTransport.DOWNLOAD,
            ConfigExchangeTransport.UPLOAD,
            ConfigExchangeTransport.INLINE,
        }
    ),
    ConfigExchangeLayout.EXPLODED_PLATFORM: frozenset({ConfigExchangeTransport.GIT}),
    ConfigExchangeLayout.FLOW_YAML: frozenset(
        {
            ConfigExchangeTransport.DOWNLOAD,
            ConfigExchangeTransport.UPLOAD,
            ConfigExchangeTransport.GIT,
        }
    ),
}


# Operations supported per layout. Two-step PLAN/APPLY only applies to
# SINGLE_YAML upload/inline (techspec §9.3); other layouts use direct
# IMPORT/EXPORT semantics handled by their native engines. The exploded
# platform layout only goes out: platform sync exports it, and nothing reads
# it back into the platform.
SUPPORTED_LAYOUT_OPERATIONS: dict[ConfigExchangeLayout, frozenset[ConfigExchangeOperation]] = {
    ConfigExchangeLayout.SINGLE_YAML: frozenset(
        {
            ConfigExchangeOperation.EXPORT,
            ConfigExchangeOperation.IMPORT,
            ConfigExchangeOperation.PLAN,
            ConfigExchangeOperation.APPLY,
        }
    ),
    ConfigExchangeLayout.EXPLODED_PLATFORM: frozenset({ConfigExchangeOperation.EXPORT}),
    ConfigExchangeLayout.FLOW_YAML: frozenset(
        {
            ConfigExchangeOperation.EXPORT,
            ConfigExchangeOperation.IMPORT,
        }
    ),
}


def is_supported(
    layout: ConfigExchangeLayout,
    transport: ConfigExchangeTransport,
    operation: ConfigExchangeOperation,
) -> bool:
    """Return True iff the (layout, transport, operation) triple is allowed."""
    if transport not in SUPPORTED_LAYOUT_TRANSPORTS.get(layout, frozenset()):
        return False
    if operation not in SUPPORTED_LAYOUT_OPERATIONS.get(layout, frozenset()):
        return False
    # APPLY uses an existing plan_id → does not need a transport-specific input,
    # but we still require it match the original plan's transport (validated at
    # apply time in the facade). Inline/upload-only PLAN→APPLY pairs ride here.
    return operation != ConfigExchangeOperation.APPLY or transport in {
        ConfigExchangeTransport.UPLOAD,
        ConfigExchangeTransport.INLINE,
    }
