# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow definition endpoints, split by concern.

- :mod:`.lifecycle` — flow CRUD, commit, validate, YAML preview, duplicate
- :mod:`.attachments` — single and bulk attachment file management
- :mod:`.git` — git-sync configuration, pull/push, sync history
- :mod:`._shared` — helpers used by more than one sub-router

Static paths (handler-types) register before lifecycle's ``/{flow_id}``
catch-all — Starlette matches in registration order. All endpoint functions
are re-exported here, so ``from apps.api.routers.flows import commit_flow``
keeps working.
"""

from fastapi import APIRouter

from .attachments import (
    bulk_create_flow_attachments,
    bulk_rename_flow_attachments,
    create_flow_attachment,
    delete_flow_attachment,
    delete_flow_attachment_folder,
    download_flow_attachment,
    download_flow_attachments_archive,
    get_flow_attachment,
    list_flow_attachments,
    router as _attachments_router,
    update_flow_attachment,
)
from .git import (
    detach_flow_from_git,
    get_flow_git_sync_history,
    push_flow_to_git_endpoint,
    router as _git_router,
    sync_flow_from_git_endpoint,
    update_flow_git_config,
)
from .handler_types import (
    get_step_handler_doc,
    get_step_handler_types,
    router as _handler_types_router,
)
from .lifecycle import (
    _ensure_known_step_handlers,
    _ensure_no_env_file_refs,
    _ensure_run_container_egress_authorized,
    _ensure_run_container_host_access_authorized,
    _ensure_run_container_uses_params_only,
    apply_flow_yaml,
    check_flow_yaml,
    commit_flow,
    create_flow,
    delete_flow,
    duplicate_flow,
    get_flow,
    get_flow_yaml_preview,
    list_flows,
    permanent_delete_flow,
    restore_flow,
    router as _lifecycle_router,
    set_flow_manual_runs,
    set_flow_pinned,
    update_flow,
    validate_flow,
)
from .step_tags import (
    get_step_tag_keys,
    router as _step_tags_router,
)

router = APIRouter()
# handler_types first: its static /flows/step-handler-types path must register
# before lifecycle's catch-all GET /flows/{flow_id}, or Starlette routes the
# catalog request there and FastAPI 422s on the UUID parse (empty editor picker).
router.include_router(_handler_types_router)
# Same reason: /flows/step-tag-keys is static and must beat /flows/{flow_id}.
router.include_router(_step_tags_router)
router.include_router(_lifecycle_router)
router.include_router(_attachments_router)
router.include_router(_git_router)

__all__ = [
    "router",
    # lifecycle
    "list_flows",
    "get_flow",
    "create_flow",
    "update_flow",
    "delete_flow",
    "restore_flow",
    "permanent_delete_flow",
    "apply_flow_yaml",
    "check_flow_yaml",
    "get_flow_yaml_preview",
    "commit_flow",
    "validate_flow",
    "get_step_handler_doc",
    "get_step_handler_types",
    "get_step_tag_keys",
    "duplicate_flow",
    "set_flow_manual_runs",
    "set_flow_pinned",
    "_ensure_run_container_uses_params_only",
    "_ensure_known_step_handlers",
    "_ensure_no_env_file_refs",
    "_ensure_run_container_host_access_authorized",
    "_ensure_run_container_egress_authorized",
    # attachments
    "create_flow_attachment",
    "list_flow_attachments",
    "delete_flow_attachment_folder",
    "download_flow_attachments_archive",
    "get_flow_attachment",
    "download_flow_attachment",
    "update_flow_attachment",
    "delete_flow_attachment",
    "bulk_create_flow_attachments",
    "bulk_rename_flow_attachments",
    # git
    "update_flow_git_config",
    "detach_flow_from_git",
    "sync_flow_from_git_endpoint",
    "push_flow_to_git_endpoint",
    "get_flow_git_sync_history",
]
