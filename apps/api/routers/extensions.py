# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Extensions: what is enabled, and the platform admin's switch.

``GET /extensions`` tells every signed-in user which extensions are on (the
web app builds its navigation from it). ``/settings/extensions`` is the
platform admin's view: every installed extension, the refused ones with the
reason, and the switch that enables or disables one platform-wide.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import get_settings
from packages.core.enums import AuditResourceType
from packages.core.extensions import (
    InstalledExtension,
    get_extension,
    installed_extensions,
    refused_extensions,
)

from ..audit import emit_audit_log, get_actor_info
from ..auth import CurrentPrincipal
from ..db import get_db
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ConflictDetail,
    ErrorDetail,
    ExtensionAdminListResponse,
    ExtensionAdminRead,
    ExtensionListResponse,
    ExtensionMenuItemRead,
    ExtensionPageRead,
    ExtensionRead,
    ExtensionUpdate,
)
from ..services import extensions as extension_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["extensions"])


def _admin_read(
    installed: InstalledExtension, state: extension_service.ExtensionState | None
) -> ExtensionAdminRead:
    enabled = bool(state and state.enabled)
    return ExtensionAdminRead(
        id=installed.id,
        name=installed.extension.name,
        description=installed.extension.description,
        distribution=installed.distribution,
        version=installed.version,
        state="enabled" if enabled else "disabled",
        enabled=enabled,
        updated_at=state.updated_at if state else None,
        updated_by=state.updated_by if state else None,
    )


@router.get(
    "/extensions",
    response_model=ExtensionListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_enabled_extensions(db: AsyncSession = Depends(get_db)) -> ExtensionListResponse:
    """List the extensions enabled on this platform, with their pages and menu entries."""
    return ExtensionListResponse(
        items=[
            ExtensionRead(
                id=installed.id,
                name=installed.extension.name,
                description=installed.extension.description,
                version=installed.version,
                pages=[
                    ExtensionPageRead.model_validate(page) for page in installed.extension.pages
                ],
                menu=[
                    ExtensionMenuItemRead.model_validate(item) for item in installed.extension.menu
                ],
            )
            for installed in await extension_service.enabled_extensions(db)
        ]
    )


@router.get(
    "/settings/extensions",
    response_model=ExtensionAdminListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_installed_extensions(
    db: AsyncSession = Depends(get_db),
) -> ExtensionAdminListResponse:
    """List every installed extension with its switch; refused ones say why."""
    states = await extension_service.stored_states(db)
    items = [
        _admin_read(installed, states.get(installed.id)) for installed in installed_extensions()
    ]
    for refused in refused_extensions():
        state = states.get(refused.id)
        items.append(
            ExtensionAdminRead(
                id=refused.id,
                name=refused.id,
                description="",
                distribution=refused.distribution,
                version=refused.version,
                state="refused",
                enabled=bool(state and state.enabled),
                reason=refused.reason,
                updated_at=state.updated_at if state else None,
                updated_by=state.updated_by if state else None,
            )
        )
    items.sort(key=lambda item: item.id)
    return ExtensionAdminListResponse(items=items)


@router.put(
    "/settings/extensions/{extension_id}",
    response_model=ExtensionAdminRead,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "No such extension is installed", "model": ErrorDetail},
        409: {
            "description": "The extension is refused, or its enable or disable hook failed",
            "model": ConflictDetail,
        },
    },
)
async def update_extension(
    extension_id: str,
    body: ExtensionUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> ExtensionAdminRead:
    """Enable or disable an installed extension, platform-wide, without a restart.

    Enabling runs the extension's one-time setup first; if that fails the
    extension stays disabled and the error is returned. Its routes answer at
    once in every API replica.
    """
    installed = get_extension(extension_id)
    if installed is None:
        refused = next((r for r in refused_extensions() if r.id == extension_id), None)
        if refused is not None:
            raise HTTPException(
                status_code=409,
                detail=f"The extension {extension_id} is refused: {refused.reason}",
            )
        raise HTTPException(status_code=404, detail="No such extension is installed")

    settings = get_settings()
    actor_sub, actor_username = get_actor_info(principal)
    try:
        switched = await extension_service.set_enabled(
            db, installed, body.enabled, updated_by=actor_username, settings=settings
        )
    except extension_service.ExtensionHookError as exc:
        # Drops the switch row a first enable created, and its lock.
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if switched is None:
        # Already in the requested state: release the lock, and drop the
        # disabled row a never-switched extension got for it.
        await db.rollback()
    else:
        previous, row = switched
        await emit_audit_log(
            db=db,
            event_type="entity.updated",
            action="update",
            outcome="success",
            resource_type=AuditResourceType.PLATFORM_EXTENSION,
            resource_id=installed.id,
            resource_name=installed.extension.name,
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state={"enabled": previous.enabled},
            after_state={"enabled": row.enabled},
            extra_details={"distribution": installed.distribution, "version": installed.version},
        )
        await db.commit()
        await db.refresh(row)
        await extension_service.apply_in_process(installed, db, settings)

    return _admin_read(installed, (await extension_service.stored_states(db)).get(installed.id))
