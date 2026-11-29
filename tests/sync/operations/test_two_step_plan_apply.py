# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Phase G — two-step PLAN → APPLY plan store tests.

Covers techspec §9.3 plan lifecycle: creation, validation, mismatch,
expiration, double-apply, and invalidation. The façade-level apply happy path
is exercised by the broader API tests; here we focus on the plan-store
guarantees that gate ``operation=APPLY``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from apps.api.routers.config_exchange import DispatchContext, _dispatch_operation
from apps.api.schemas_config_exchange import ConfigExchangeOperationRequest
from apps.api.services.sync.operations import plans as plan_store
from apps.api.services.sync.operations.errors import (
    DestructiveConfirmationRequiredError,
    PlanContentMismatchError,
    PlanExpiredError,
    PlanHasConflictsError,
    PlanNotFoundError,
    PlanReplayError,
)
from packages.core.enums import (
    ConfigExchangeActorKind,
    ConfigExchangeLayout,
    ConfigExchangeOperation,
    ConfigExchangeScope,
    ConfigExchangeTransport,
)

SAMPLE_YAML = b"version: 1\nflows: []\n"
SUMMARY = {"flows": {"created": 0, "updated": 0, "skipped": 0, "errors": 0}}
DIFFS: dict = {}


async def _make_plan(db_session, *, content: bytes = SAMPLE_YAML, ttl: int = 1800):
    return await plan_store.create_plan(
        db_session,
        actor_user_id=None,
        actor_kind=ConfigExchangeActorKind.USER,
        scope=ConfigExchangeScope.PLATFORM,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.UPLOAD,
        content=content,
        summary=SUMMARY,
        diffs=DIFFS,
        correlation_id="cx-test-corr",
        ttl_seconds=ttl,
    )


def _ctx() -> DispatchContext:
    return DispatchContext(
        correlation_id="cx-test-apply",
        actor="tester",
        actor_kind=ConfigExchangeActorKind.USER,
    )


@pytest.mark.asyncio
async def test_create_plan_persists_sha256_and_bytes(db_session):
    plan = await _make_plan(db_session)
    assert plan.content_sha256 == plan_store.compute_content_sha256(SAMPLE_YAML)
    assert plan.content_bytes == SAMPLE_YAML
    assert plan.consumed is False
    assert plan.invalidated is False


@pytest.mark.asyncio
async def test_load_plan_happy_path(db_session):
    plan = await _make_plan(db_session)
    loaded = await plan_store.load_plan_for_apply(
        db_session,
        plan_id=plan.id,
        expected_sha256=plan.content_sha256,
    )
    assert loaded.id == plan.id


@pytest.mark.asyncio
async def test_claim_plan_consumes_and_returns(db_session):
    plan = await _make_plan(db_session)
    claimed = await plan_store.claim_plan_for_apply(
        db_session,
        plan_id=plan.id,
        expected_sha256=plan.content_sha256,
    )
    assert claimed.id == plan.id
    assert plan.consumed is True


@pytest.mark.asyncio
async def test_claim_plan_replay_raises(db_session):
    plan = await _make_plan(db_session)
    await plan_store.claim_plan_for_apply(
        db_session,
        plan_id=plan.id,
        expected_sha256=plan.content_sha256,
    )
    with pytest.raises(PlanReplayError):
        await plan_store.claim_plan_for_apply(
            db_session,
            plan_id=plan.id,
            expected_sha256=plan.content_sha256,
        )


@pytest.mark.asyncio
async def test_load_plan_not_found(db_session):
    from uuid import uuid4

    with pytest.raises(PlanNotFoundError):
        await plan_store.load_plan_for_apply(db_session, plan_id=uuid4(), expected_sha256=None)


@pytest.mark.asyncio
async def test_load_plan_content_mismatch(db_session):
    plan = await _make_plan(db_session)
    with pytest.raises(PlanContentMismatchError):
        await plan_store.load_plan_for_apply(
            db_session,
            plan_id=plan.id,
            expected_sha256="0" * 64,
        )


@pytest.mark.asyncio
async def test_load_plan_expired(db_session):
    plan = await _make_plan(db_session)
    # Backdate expiration to past — note SQLite stores naive datetimes,
    # so we write a naive past datetime to match what load_plan reads back.
    plan.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=10)
    await db_session.flush()
    with pytest.raises(PlanExpiredError):
        await plan_store.load_plan_for_apply(db_session, plan_id=plan.id, expected_sha256=None)


@pytest.mark.asyncio
async def test_load_plan_consumed_raises_replay(db_session):
    plan = await _make_plan(db_session)
    await plan_store.mark_consumed(db_session, plan)
    with pytest.raises(PlanReplayError):
        await plan_store.load_plan_for_apply(db_session, plan_id=plan.id, expected_sha256=None)


@pytest.mark.asyncio
async def test_load_plan_invalidated_raises_replay(db_session):
    plan = await _make_plan(db_session)
    await plan_store.mark_invalidated(db_session, plan, "test reason")
    assert plan.invalidated_reason == "test reason"
    with pytest.raises(PlanReplayError):
        await plan_store.load_plan_for_apply(db_session, plan_id=plan.id, expected_sha256=None)


@pytest.mark.asyncio
async def test_compute_sha256_stable_and_hex():
    digest = plan_store.compute_content_sha256(b"hello world")
    assert digest == "b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9"
    assert len(digest) == 64


@pytest.mark.asyncio
async def test_apply_conflicts_do_not_consume_plan(db_session):
    plan = await plan_store.create_plan(
        db_session,
        actor_user_id=None,
        actor_kind=ConfigExchangeActorKind.USER,
        scope=ConfigExchangeScope.PLATFORM,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.UPLOAD,
        content=SAMPLE_YAML,
        summary={"flows": {"created": 0, "updated": 0, "skipped": 0, "errors": 1}},
        diffs=DIFFS,
        correlation_id="cx-conflict",
        ttl_seconds=1800,
    )

    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.APPLY,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.UPLOAD,
        scope=ConfigExchangeScope.PLATFORM,
        plan_id=plan.id,
        content_sha256=plan.content_sha256,
        confirm_destructive=False,
    )

    with pytest.raises(PlanHasConflictsError):
        await _dispatch_operation(db_session, req, _ctx())

    await db_session.refresh(plan)
    assert plan.consumed is False
    assert plan.invalidated is False


@pytest.mark.asyncio
async def test_apply_destructive_without_confirmation_does_not_consume(db_session):
    plan = await plan_store.create_plan(
        db_session,
        actor_user_id=None,
        actor_kind=ConfigExchangeActorKind.USER,
        scope=ConfigExchangeScope.PLATFORM,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.UPLOAD,
        content=SAMPLE_YAML,
        summary={"destructive_count": 2},
        diffs=DIFFS,
        correlation_id="cx-destructive",
        ttl_seconds=1800,
    )

    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.APPLY,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.UPLOAD,
        scope=ConfigExchangeScope.PLATFORM,
        plan_id=plan.id,
        content_sha256=plan.content_sha256,
        confirm_destructive=False,
    )

    with pytest.raises(DestructiveConfirmationRequiredError):
        await _dispatch_operation(db_session, req, _ctx())

    await db_session.refresh(plan)
    assert plan.consumed is False
    assert plan.invalidated is False
