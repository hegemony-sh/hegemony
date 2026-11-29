# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Personal Access Token (PAT) admin endpoints.

All routes are admin-only and enforced centrally by the RBAC middleware
(the ``api_token:manage`` action in ``apps/api/auth/actions.yaml``). To
prevent token-laundering, a request authenticated *with* a PAT cannot mint
or revoke PATs — only JWT sessions can.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..audit import emit_audit_log, get_actor_info
from ..auth import CurrentPrincipal, is_platform_admin
from ..db import get_db
from ..models import Organization, PersonalAccessToken
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    PersonalAccessTokenCreateRequest,
    PersonalAccessTokenCreateResponse,
    PersonalAccessTokenItem,
    PersonalAccessTokenListResponse,
    PersonalAccessTokenRevokeResponse,
)
from ..services.api_tokens import compute_expiry, generate_token, validate_scopes

router = APIRouter(prefix="/api-tokens", tags=["api-tokens"])


def _reject_pat_authenticated(request: Request) -> None:
    """Forbid PAT-authenticated callers from managing PATs (defense in depth)."""
    method = getattr(request.state, "auth_method", None)
    if method == "pat":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Personal Access Tokens cannot be used to manage other tokens",
        )


def _require_active_org_id(request: Request) -> UUID:
    """Return the caller's active org id, or 400 when none resolved."""
    org_ctx = getattr(request.state, "org", None)
    if org_ctx is None or org_ctx.org_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An organization context is required (provide X-Org-Id)",
        )
    return org_ctx.org_id


def _pat_org_scope(request: Request, principal) -> list:
    """WHERE terms confining PAT management to the caller's authority.

    ``personal_access_tokens`` is a plain (non-``OrgScopedMixin``) table, so the
    session SELECT net does not auto-scope it and the revoke UPDATEs bypass it
    entirely. Platform admins manage every org's tokens (and the platform-level
    ``org_id IS NULL`` tokens); an org admin is confined to their active org so
    they can neither list nor revoke another tenant's tokens.
    """
    if is_platform_admin(principal):
        return []
    return [PersonalAccessToken.org_id == _require_active_org_id(request)]


def _to_item(row: PersonalAccessToken) -> PersonalAccessTokenItem:
    return PersonalAccessTokenItem.model_validate(
        {
            "id": row.id,
            "org_id": row.org_id,
            "user_username": row.user_username,
            "name": row.name,
            "display_prefix": row.display_prefix,
            "scopes": list(row.scopes or []),
            "expires_at": row.expires_at,
            "last_used_at": row.last_used_at,
            "created_at": row.created_at,
            "revoked_at": row.revoked_at,
            "issued_by_username": row.issued_by_username,
        }
    )


@router.post(
    "",
    response_model=PersonalAccessTokenCreateResponse,
    status_code=status.HTTP_201_CREATED,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_personal_access_token(
    request: Request,
    body: PersonalAccessTokenCreateRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PersonalAccessTokenCreateResponse:
    """Create a new PAT. Returns the plaintext token exactly once."""
    _reject_pat_authenticated(request)

    owner_username = principal.username
    if not owner_username:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Caller has no username; cannot issue a Personal Access Token",
        )

    try:
        scopes = validate_scopes(list(body.scopes))
        expires_at = compute_expiry(body.expires_in_days)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # Org binding: platform admins may mint platform tokens (org_id=None) or
    # bind to any org; everyone else gets tokens bound to their active org.
    org_ctx = getattr(request.state, "org", None)
    if is_platform_admin(principal):
        token_org_id = body.org_id
        # A platform admin can name any org, so validate it exists and is
        # active before hitting the FK — otherwise a bad UUID becomes a 500.
        if token_org_id is not None:
            org_active = await db.scalar(
                select(Organization.is_active).where(Organization.id == token_org_id)
            )
            if org_active is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Organization not found",
                )
            if not org_active:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Organization is deactivated",
                )
    else:
        token_org_id = body.org_id or (org_ctx.org_id if org_ctx else None)
        if token_org_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An organization binding is required (provide org_id or X-Org-Id)",
            )
        if org_ctx is None or token_org_id != org_ctx.org_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tokens can only be bound to your active organization",
            )

    plaintext, token_hash, display_prefix = generate_token()

    row = PersonalAccessToken(
        id=uuid4(),
        org_id=token_org_id,
        user_username=owner_username,
        name=body.name,
        token_hash=token_hash,
        display_prefix=display_prefix,
        scopes=scopes,
        expires_at=expires_at,
        issued_by_username=principal.username,
    )
    db.add(row)
    await db.flush()

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="api_token.created",
        action="create",
        outcome="success",
        resource_type="personal_access_token",
        resource_id=str(row.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={
            "user_username": row.user_username,
            "name": row.name,
            "scopes": scopes,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "display_prefix": display_prefix,
        },
        org_id=row.org_id,
    )
    await db.commit()
    await db.refresh(row)

    item = _to_item(row)
    return PersonalAccessTokenCreateResponse(**item.model_dump(), token=plaintext)


@router.get(
    "",
    response_model=PersonalAccessTokenListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_personal_access_tokens(
    request: Request,
    principal: CurrentPrincipal,
    include_revoked: bool = False,
    user_username: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> PersonalAccessTokenListResponse:
    """List PATs. Excludes revoked tokens by default.

    Org admins see only their active org's tokens; platform admins see all.
    """
    stmt = (
        select(PersonalAccessToken)
        .where(*_pat_org_scope(request, principal))
        .order_by(PersonalAccessToken.created_at.desc())
    )
    if not include_revoked:
        stmt = stmt.where(PersonalAccessToken.revoked_at.is_(None))
    if user_username:
        stmt = stmt.where(PersonalAccessToken.user_username == user_username)
    result = await db.execute(stmt)
    rows = result.scalars().all()
    return PersonalAccessTokenListResponse(
        items=[_to_item(r) for r in rows],
        total=len(rows),
    )


@router.delete(
    "/{token_id}",
    response_model=PersonalAccessTokenRevokeResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def revoke_personal_access_token(
    request: Request,
    token_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PersonalAccessTokenRevokeResponse:
    """Revoke a single PAT by ID."""
    _reject_pat_authenticated(request)

    org_scope = _pat_org_scope(request, principal)
    now = datetime.now(UTC)
    result = await db.execute(
        update(PersonalAccessToken)
        .where(
            PersonalAccessToken.id == token_id,
            PersonalAccessToken.revoked_at.is_(None),
            *org_scope,
        )
        .values(revoked_at=now)
        .returning(
            PersonalAccessToken.id, PersonalAccessToken.user_username, PersonalAccessToken.org_id
        )
    )
    revoked = result.first()
    if revoked is None:
        # Either does not exist (in the caller's org), or already revoked. The
        # existence probe carries the same org scope so a token in another org
        # reads as 404 rather than disclosing its existence.
        exists = await db.scalar(
            select(func.count())
            .select_from(PersonalAccessToken)
            .where(PersonalAccessToken.id == token_id, *org_scope)
        )
        if not exists:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found")
        await db.commit()
        return PersonalAccessTokenRevokeResponse(revoked=0)

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="api_token.revoked",
        action="revoke",
        outcome="success",
        resource_type="personal_access_token",
        resource_id=str(token_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        extra_details={"target_username": revoked[1]},
        org_id=revoked[2],
    )
    await db.commit()
    return PersonalAccessTokenRevokeResponse(revoked=1)


@router.delete(
    "/by-user/{username}",
    response_model=PersonalAccessTokenRevokeResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def revoke_personal_access_tokens_by_user(
    request: Request,
    username: str,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PersonalAccessTokenRevokeResponse:
    """Revoke ALL active PATs owned by the given username."""
    _reject_pat_authenticated(request)

    now = datetime.now(UTC)
    result = await db.execute(
        update(PersonalAccessToken)
        .where(
            PersonalAccessToken.user_username == username,
            PersonalAccessToken.revoked_at.is_(None),
            *_pat_org_scope(request, principal),
        )
        .values(revoked_at=now)
        .returning(PersonalAccessToken.id)
    )
    revoked_ids = [r[0] for r in result.all()]

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="api_token.bulk_revoked",
        action="revoke",
        outcome="success",
        resource_type="personal_access_token",
        resource_id=username,
        resource_name=username,
        actor_sub=actor_sub,
        actor_username=actor_username,
        extra_details={
            "target_username": username,
            "revoked_count": len(revoked_ids),
            "affected_ids": [str(token_id) for token_id in revoked_ids],
        },
        # A platform admin's revocation spans every organization; anyone
        # else's is confined to their active one.
        org_id=None if is_platform_admin(principal) else _require_active_org_id(request),
    )
    await db.commit()
    return PersonalAccessTokenRevokeResponse(revoked=len(revoked_ids))
