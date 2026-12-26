# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""API Routers package."""

from .access_review import router as access_review_router
from .api_tokens import router as api_tokens_router
from .audit_sinks import router as audit_sinks_router
from .auth import router as auth_router
from .bff import router as bff_router
from .bff_runs import router as bff_runs_router
from .binary_artifacts import router as binary_artifacts_router
from .config_exchange import router as config_exchange_router
from .dashboard import platform_router as platform_health_router, router as dashboard_router
from .devices import router as devices_router
from .docs import router as docs_router
from .extensions import router as extensions_router
from .file_links import (
    download_router as file_links_download_router,
    internal_router as file_links_internal_router,
)
from .file_uploads import router as file_uploads_router
from .flow_interface import router as flow_interface_router
from .flow_subscriptions import router as flow_subscriptions_router
from .flow_versions import router as flow_versions_router
from .flows import router as flows_router
from .git_repositories import router as git_repositories_router
from .hooks import router as hooks_router
from .internal import router as internal_router
from .inventory import router as inventory_router
from .monitors import router as monitors_router
from .monitors_internal import router as monitors_internal_router
from .notifications import router as notifications_router
from .orgs import router as orgs_router
from .permissions import router as permissions_router
from .platform_sync import router as platform_sync_router
from .registry_credentials import router as registry_credentials_router
from .repositories import files_router, router as file_repositories_router
from .runs import router as runs_router
from .runtime import router as runtime_router
from .schedules import router as schedules_router
from .secrets import router as secrets_router
from .settings import router as settings_router
from .sites import router as sites_router
from .ssh_host_keys import (
    internal_router as ssh_host_keys_internal_router,
    router as ssh_host_keys_router,
)
from .step_access import router as step_access_internal_router
from .step_inventory import internal_router as step_inventory_internal_router
from .step_secrets import (
    internal_router as step_secrets_internal_router,
    router as step_secrets_router,
)
from .system import router as system_router
from .tf_states import internal_router as tf_states_internal_router, router as tf_states_router
from .trusted_cas import (
    internal_router as trusted_cas_internal_router,
    router as trusted_cas_router,
)
from .variable_contexts import router as variable_contexts_router
from .variables import router as variables_router
from .webhooks import router as webhooks_router
from .workers import router as workers_router

__all__ = [
    "access_review_router",
    "api_tokens_router",
    "auth_router",
    "bff_router",
    "flow_interface_router",
    "sites_router",
    "devices_router",
    "docs_router",
    "flows_router",
    "flow_versions_router",
    "runs_router",
    "schedules_router",
    "internal_router",
    "inventory_router",
    "monitors_router",
    "monitors_internal_router",
    "file_repositories_router",
    "file_uploads_router",
    "git_repositories_router",
    "files_router",
    "runtime_router",
    "notifications_router",
    "orgs_router",
    "flow_subscriptions_router",
    "hooks_router",
    "secrets_router",
    "system_router",
    "tf_states_router",
    "tf_states_internal_router",
    "trusted_cas_internal_router",
    "trusted_cas_router",
    "webhooks_router",
    "audit_sinks_router",
    "settings_router",
    "permissions_router",
    "platform_sync_router",
    "registry_credentials_router",
    "ssh_host_keys_internal_router",
    "ssh_host_keys_router",
    "file_links_download_router",
    "file_links_internal_router",
    "step_access_internal_router",
    "step_inventory_internal_router",
    "step_secrets_internal_router",
    "step_secrets_router",
    "variable_contexts_router",
    "variables_router",
    "workers_router",
    "bff_runs_router",
    "config_exchange_router",
    "binary_artifacts_router",
    "dashboard_router",
    "platform_health_router",
    "extensions_router",
]
