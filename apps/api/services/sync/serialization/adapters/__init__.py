# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapters, one per resource family.

An adapter is the only thing that knows how a family's ORM rows become a portable
payload and back. ADAPTER_REGISTRY binds families to adapters; get_adapter raises
for a family with no adapter rather than exporting nothing, and
get_supported_families reports the ones a caller may sync.
"""

from __future__ import annotations

from packages.core.enums import PlatformSyncResourceFamily

from .base import PlatformSyncAdapter
from .device import DeviceAdapter
from .file_repository import FileRepositoryAdapter
from .flow import FlowAdapter
from .flow_notification_subscription import FlowNotificationSubscriptionAdapter
from .git_repository import GitRepositoryAdapter
from .inventory_provider_config import InventoryProviderConfigAdapter
from .notification_destination import NotificationDestinationAdapter
from .permission_action_override import PermissionActionOverrideAdapter
from .permission_override import PermissionOverrideAdapter
from .permission_step_up_override import PermissionStepUpOverrideAdapter
from .platform_setting import PlatformSettingAdapter
from .platform_sync_profile import PlatformSyncProfileAdapter
from .registry_credential import RegistryCredentialAdapter
from .schedule import ScheduleAdapter
from .secret import SecretAdapter
from .secret_backend import SecretBackendAdapter
from .site import SiteAdapter
from .variable import VariableAdapter
from .webhook import WebhookEndpointAdapter

ADAPTER_REGISTRY: dict[PlatformSyncResourceFamily, PlatformSyncAdapter] = {
    PlatformSyncResourceFamily.VARIABLE: VariableAdapter(),
    PlatformSyncResourceFamily.SITE: SiteAdapter(),
    PlatformSyncResourceFamily.GIT_REPOSITORY: GitRepositoryAdapter(),
    PlatformSyncResourceFamily.FLOW: FlowAdapter(),
    PlatformSyncResourceFamily.DEVICE: DeviceAdapter(),
    PlatformSyncResourceFamily.SCHEDULE: ScheduleAdapter(),
    PlatformSyncResourceFamily.NOTIFICATION_DESTINATION: NotificationDestinationAdapter(),
    PlatformSyncResourceFamily.WEBHOOK_ENDPOINT: WebhookEndpointAdapter(),
    PlatformSyncResourceFamily.FLOW_NOTIFICATION_SUBSCRIPTION: FlowNotificationSubscriptionAdapter(),
    PlatformSyncResourceFamily.SECRET: SecretAdapter(),
    PlatformSyncResourceFamily.SECRET_BACKEND: SecretBackendAdapter(),
    PlatformSyncResourceFamily.FILE_REPOSITORY: FileRepositoryAdapter(),
    PlatformSyncResourceFamily.REGISTRY_CREDENTIAL: RegistryCredentialAdapter(),
    PlatformSyncResourceFamily.PERMISSION_OVERRIDE: PermissionOverrideAdapter(),
    PlatformSyncResourceFamily.PERMISSION_ACTION_OVERRIDE: PermissionActionOverrideAdapter(),
    PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE: PermissionStepUpOverrideAdapter(),
    PlatformSyncResourceFamily.PLATFORM_SETTING: PlatformSettingAdapter(),
    PlatformSyncResourceFamily.INVENTORY_PROVIDER_CONFIG: InventoryProviderConfigAdapter(),
    PlatformSyncResourceFamily.PLATFORM_SYNC_PROFILE: PlatformSyncProfileAdapter(),
}


def get_adapter(family: PlatformSyncResourceFamily) -> PlatformSyncAdapter:
    """Return the adapter for ``family``, raising ``ValueError`` for an unmapped family."""
    try:
        return ADAPTER_REGISTRY[family]
    except KeyError as exc:
        raise ValueError(f"No platform sync adapter registered for family {family!r}") from exc


def get_supported_families() -> set[PlatformSyncResourceFamily]:
    """Return the families whose registered adapter reports itself as supported."""
    return {family for family, adapter in ADAPTER_REGISTRY.items() if adapter.supported}
