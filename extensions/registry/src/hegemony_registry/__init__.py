# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform container registry, as a Hegemony extension.

A registry (zot) that keeps copies of the images container steps pull,
stores the images build steps make, and lets people browse, delete, import
and download images: Artifacts → Container Images. A daily cleanup deletes
the cached copies and build tags its retention rules remove. A platform admin
turns it on in Settings → Extensions; the ``registry`` compose overlay runs
zot.

This module is the entry point (``hegemony.extensions``: ``registry``). The
platform imports it while it builds its permission registry, so it imports
nothing of ``apps.api``: the routes and hooks load when the platform calls
them.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from packages.core.extensions import (
    Extension,
    ExtensionContext,
    ExtensionRegistry,
    StepAccess,
    StepAccessRequest,
)

from .jobs import JOBS
from .pages import MENU, PAGES
from .permissions import (
    ACTIONS,
    AUDIT_COVERAGE,
    AUDIT_NAMESPACES,
    AUDIT_RESOURCE_TYPES,
    ORG_PREFIXES,
    ROUTES,
)
from .settings import EXTENSION_ID, RegistrySettings

__all__ = ["EXTENSION_ID", "extension", "register"]


def _routers() -> Sequence[Any]:
    from .routers import image_transfers, images, registry, retention

    return (
        registry.router,
        images.router,
        images.platform_router,
        image_transfers.router,
        image_transfers.platform_router,
        retention.router,
        retention.platform_router,
    )


async def _on_enable(context: ExtensionContext) -> None:
    from . import lifecycle

    await lifecycle.on_enable(context)


async def _startup(context: ExtensionContext) -> None:
    from . import lifecycle

    await lifecycle.startup(context)


async def _shutdown(context: ExtensionContext) -> None:
    from . import lifecycle

    await lifecycle.shutdown(context)


async def _step_access(
    context: ExtensionContext, db: Any, request: StepAccessRequest
) -> StepAccess | None:
    from .routers import registry

    return await registry.registry_step_access(context, db, request)


async def _revoke_step_access(context: ExtensionContext, db: Any, run_id: str, handle: str) -> None:
    from .routers import registry

    await registry.registry_revoke_step_access(context, db, run_id, handle)


def extension() -> Extension:
    """The registry extension's declaration."""
    return Extension(
        id=EXTENSION_ID,
        name="Container registry",
        description=(
            "The platform's own container registry: container steps keep copies of the "
            "images they pull and push the images they build, and Artifacts → Container "
            "Images browses, deletes, imports and downloads them. Needs the registry "
            "compose overlay (zot) and HEGEMONY_REGISTRY_TOKEN_KEY."
        ),
        routers=_routers,
        actions=ACTIONS,
        routes=ROUTES,
        audit_coverage=AUDIT_COVERAGE,
        audit_resource_types=AUDIT_RESOURCE_TYPES,
        audit_namespaces=AUDIT_NAMESPACES,
        org_prefixes=ORG_PREFIXES,
        settings=RegistrySettings,
        on_enable=_on_enable,
        startup=_startup,
        shutdown=_shutdown,
        step_access=_step_access,
        revoke_step_access=_revoke_step_access,
        pages=PAGES,
        menu=MENU,
        # Its tables: image imports and the cleanup's retention rules.
        migrations=str(Path(__file__).parent / "migrations"),
        # The daily image cleanup the Retention page sets.
        jobs=JOBS,
    )


def register(registry: ExtensionRegistry) -> None:
    """Entry point: hand the platform the extension."""
    registry.register_extension(extension())
