# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Access review export.

Platform admins only. The path is platform-classified (``/platform/…``) so an
organization admin cannot satisfy the ``admin`` policy: the export spans every
organization and carries personal data, so each download is audited.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType

from ..audit import emit_audit_log, get_actor_info
from ..auth import CurrentPrincipal
from ..db import get_db
from ..schemas import AUTH_ERROR_RESPONSES, AccessReviewExport
from ..services import access_review
from ..utils.http_content import attachment_content_disposition

router = APIRouter(prefix="/platform", tags=["access-review"])


@router.get(
    "/access-review",
    response_model=AccessReviewExport,
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {
            "description": "Every user, organization role and personal access token",
            "content": {"application/json": {}, "text/csv": {}},
        },
    },
    summary="Export users, roles and tokens for an access review",
)
async def export_access_review(
    principal: CurrentPrincipal,
    format: Literal["json", "csv"] = Query(  # noqa: A002 - the query parameter's name
        "json", description="json, or csv: one row per organization role or token"
    ),
    include_revoked: bool = Query(False, description="Also list revoked tokens"),
    db: AsyncSession = Depends(get_db),
) -> AccessReviewExport | Response:
    """Every user, the organizations and roles they hold, and their tokens.

    Platform roles are not included: review them where they are granted, in
    Keycloak or the identity provider behind it.
    """
    now = datetime.now(UTC)
    export = await access_review.build(db, include_revoked=include_revoked, now=now)

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="entity.exported",
        action=AuditAction.EXPORT,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.USER,
        resource_name="access review",
        actor_sub=actor_sub,
        actor_username=actor_username,
        org_id=None,
        extra_details={
            "format": format,
            "include_revoked": include_revoked,
            "users": len(export.users),
            "tokens": sum(len(user.tokens) for user in export.users)
            + len(export.tokens_without_user),
        },
    )
    await db.commit()

    if format == "csv":
        return Response(
            content=access_review.to_csv(export),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": attachment_content_disposition(
                    f"hegemony-access-review-{now:%Y-%m-%d}.csv"
                )
            },
        )
    return export
