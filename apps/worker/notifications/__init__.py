# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Worker-side notification dispatch module.

This module provides notification dispatch directly from workers,
eliminating the need to call API endpoints for notification delivery.

Components:
- providers: Email and Shoutrrr notification providers
- format: Message formatting helpers
- dispatcher: Main dispatch functions for sending notifications
"""

from .dispatcher import (
    DispatchFailure,
    DispatchResult,
    dispatch_to_destination,
    format_and_send,
)
from .format import format_notification_message
from .registry import (
    NotificationProviderInfo,
    ensure_providers_loaded,
    get_notification_provider,
    list_notification_provider_types,
)

__all__ = [
    "DispatchFailure",
    "DispatchResult",
    "NotificationProviderInfo",
    "dispatch_to_destination",
    "ensure_providers_loaded",
    "format_and_send",
    "format_notification_message",
    "get_notification_provider",
    "list_notification_provider_types",
]
