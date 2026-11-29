# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Contract tests binding the host to the notification SDK ABI.

Mirrors ``tests/api/test_inventory_sdk_contract.py``: the host's registry facades and
services implementation must satisfy the SDK Protocols, the ABI versions must agree, and
the SDK must stay dependency-light.
"""

import inspect
import subprocess
import sys

from apps.api.services.notification_registry import (
    NOTIFICATION_PLUGIN_API_VERSION as API_ABI,
    NotificationPluginRegistry as ApiRegistry,
)
from apps.worker.notifications.registry import (
    NOTIFICATION_PLUGIN_API_VERSION as WORKER_ABI,
    NOTIFICATION_PLUGIN_ENTRY_POINT_GROUP as WORKER_GROUP,
    NotificationPluginRegistry as WorkerRegistry,
)
from apps.worker.notifications.services import WorkerNotificationServices
from hegemony_notification_sdk import (
    NOTIFICATION_PLUGIN_ENTRY_POINT_GROUP,
    SDK_ABI_VERSION,
    NotificationPluginRegistry as SDKRegistry,
    NotificationServices,
)


def test_host_facades_satisfy_sdk_registry_protocol():
    assert isinstance(WorkerRegistry(), SDKRegistry)
    assert isinstance(ApiRegistry(), SDKRegistry)


def test_worker_services_satisfies_services_protocol():
    assert isinstance(WorkerNotificationServices(), NotificationServices)


def test_host_facade_signatures_match_sdk_protocol():
    assert inspect.signature(WorkerRegistry.register_destination_type) == inspect.signature(
        SDKRegistry.register_destination_type
    )
    assert inspect.signature(WorkerRegistry.register_preset) == inspect.signature(
        SDKRegistry.register_preset
    )
    assert inspect.signature(ApiRegistry.register_destination_type) == inspect.signature(
        SDKRegistry.register_destination_type
    )
    assert inspect.signature(ApiRegistry.register_preset) == inspect.signature(
        SDKRegistry.register_preset
    )


def test_worker_services_signatures_match_sdk_protocol():
    assert inspect.signature(WorkerNotificationServices.resolve_secret_ref) == inspect.signature(
        NotificationServices.resolve_secret_ref
    )
    assert inspect.signature(WorkerNotificationServices.validate_secret_ref) == inspect.signature(
        NotificationServices.validate_secret_ref
    )
    assert inspect.signature(WorkerNotificationServices.render_message) == inspect.signature(
        NotificationServices.render_message
    )
    assert inspect.signature(WorkerNotificationServices.render_template) == inspect.signature(
        NotificationServices.render_template
    )
    assert inspect.signature(WorkerNotificationServices.contains_template) == inspect.signature(
        NotificationServices.contains_template
    )
    assert inspect.iscoroutinefunction(WorkerNotificationServices.resolve_secret_ref)
    assert inspect.iscoroutinefunction(WorkerNotificationServices.render_template)


def test_abi_versions_agree_with_sdk():
    assert WORKER_ABI == SDK_ABI_VERSION
    assert API_ABI == SDK_ABI_VERSION


def test_entry_point_group_matches_sdk():
    assert (
        WORKER_GROUP == NOTIFICATION_PLUGIN_ENTRY_POINT_GROUP == "hegemony.notification_providers"
    )


def test_sdk_imports_nothing_heavy():
    """Importing the SDK must not pull FastAPI, SQLAlchemy, Temporal, or the platform."""
    code = (
        "import sys, hegemony_notification_sdk\n"
        "heavy = {'fastapi', 'sqlalchemy', 'temporalio', 'apps', 'packages'}\n"
        "leaked = heavy & set(sys.modules)\n"
        "assert not leaked, leaked\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
