# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Temporal client configuration for Hegemony API."""

from temporalio.client import Client

from packages.core import get_settings

settings = get_settings()

# Re-export task queue for use by routers
TASK_QUEUE = settings.temporal_task_queue


async def get_temporal_client() -> Client:
    """Get a Temporal client instance."""
    return await Client.connect(settings.temporal_host, namespace=settings.temporal_namespace)
