# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Persisted plan store for two-step CX SINGLE_YAML preview/apply.

See techspec §9.3 — plans hold the raw uploaded/inline bytes plus the dry-run
summary so that ``operation=APPLY`` can replay the exact import deterministically.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import (
    ConfigExchangeActorKind,
    ConfigExchangeLayout,
    ConfigExchangeScope,
    ConfigExchangeTransport,
)

from ....models import ConfigExchangeImportPlan
from .errors import (
    PlanContentMismatchError,
    PlanExpiredError,
    PlanNotFoundError,
    PlanReplayError,
)


def compute_content_sha256(content: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of ``content``."""
    return hashlib.sha256(content).hexdigest()


async def create_plan(
    db: AsyncSession,
    *,
    actor_user_id: UUID | None,
    actor_kind: ConfigExchangeActorKind,
    scope: ConfigExchangeScope,
    layout: ConfigExchangeLayout,
    transport: ConfigExchangeTransport,
    content: bytes,
    summary: dict[str, Any],
    diffs: dict[str, Any],
    correlation_id: str,
    ttl_seconds: int,
    org_id: UUID | None = None,
) -> ConfigExchangeImportPlan:
    """Persist a new plan row and return it."""
    now = datetime.now(UTC)
    plan = ConfigExchangeImportPlan(
        id=uuid4(),
        org_id=org_id,
        actor_user_id=actor_user_id,
        actor_kind=actor_kind.value,
        scope=scope.value,
        layout=layout.value,
        transport=transport.value,
        content_sha256=compute_content_sha256(content),
        content_bytes=content,
        content_object_key=None,
        summary_json=summary,
        diffs_json=diffs,
        correlation_id=correlation_id,
        expires_at=now + timedelta(seconds=ttl_seconds),
        consumed=False,
        invalidated=False,
        created_at=now,
    )
    db.add(plan)
    await db.flush()
    return plan


async def get_latest_plan_by_correlation(
    db: AsyncSession,
    *,
    correlation_id: str,
) -> ConfigExchangeImportPlan | None:
    """Return the newest plan row for a correlation id, if any."""
    return (
        await db.execute(
            select(ConfigExchangeImportPlan)
            .where(ConfigExchangeImportPlan.correlation_id == correlation_id)
            .order_by(ConfigExchangeImportPlan.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _normalize_expires_at(expires_at: datetime) -> datetime:
    if expires_at.tzinfo is None:
        # Some dialects (e.g. SQLite in tests) drop tzinfo on read.
        return expires_at.replace(tzinfo=UTC)
    return expires_at


def _validate_plan_for_apply(
    row: ConfigExchangeImportPlan,
    *,
    expected_sha256: str | None,
) -> None:
    if row.consumed:
        raise PlanReplayError(f"Plan {row.id} already consumed")
    if row.invalidated:
        raise PlanReplayError(f"Plan {row.id} has been invalidated")
    expires_at = _normalize_expires_at(row.expires_at)
    if expires_at < datetime.now(UTC):
        raise PlanExpiredError(f"Plan {row.id} expired at {expires_at.isoformat()}")
    if expected_sha256 is not None and expected_sha256.lower() != row.content_sha256.lower():
        raise PlanContentMismatchError(
            "content_sha256 does not match stored plan",
            detail={
                "expected": row.content_sha256,
                "received": expected_sha256,
            },
        )


def _supports_for_update(db: AsyncSession) -> bool:
    bind = db.get_bind()
    if bind is None:
        return False
    return bind.dialect.name not in {"sqlite"}


async def load_plan_for_apply(
    db: AsyncSession,
    *,
    plan_id: UUID,
    expected_sha256: str | None,
) -> ConfigExchangeImportPlan:
    """Load a plan and validate it is consumable. Raises CX errors otherwise."""
    row = (
        await db.execute(
            select(ConfigExchangeImportPlan).where(ConfigExchangeImportPlan.id == plan_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise PlanNotFoundError(f"Plan {plan_id} not found")
    _validate_plan_for_apply(row, expected_sha256=expected_sha256)
    return row


async def claim_plan_for_apply(
    db: AsyncSession,
    *,
    plan_id: UUID,
    expected_sha256: str | None,
) -> ConfigExchangeImportPlan:
    """Atomically claim a plan for APPLY by marking it consumed before mutation."""
    stmt = select(ConfigExchangeImportPlan).where(ConfigExchangeImportPlan.id == plan_id)
    if _supports_for_update(db):
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise PlanNotFoundError(f"Plan {plan_id} not found")
    _validate_plan_for_apply(row, expected_sha256=expected_sha256)
    row.consumed = True
    await db.flush()
    return row


async def mark_consumed(db: AsyncSession, plan: ConfigExchangeImportPlan) -> None:
    """Mark ``plan`` as consumed and flush."""
    plan.consumed = True
    await db.flush()


async def mark_invalidated(db: AsyncSession, plan: ConfigExchangeImportPlan, reason: str) -> None:
    """Mark ``plan`` as invalidated, recording ``reason``, and flush."""
    plan.invalidated = True
    plan.invalidated_reason = reason
    await db.flush()
