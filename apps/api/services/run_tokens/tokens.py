# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Short-lived tokens a run step uses to reach one platform resource.

Token format: ``hgm_run_<base64url-32-bytes>``. Only the same HMAC digest as
personal access tokens is stored. A token acts for its run's organization,
only on ``scope`` (``tf_state:<name>``, ``registry:step:<org slug>``, ...),
and only while its step may still be running: it is revoked when the step
ends, lasts at most the grace period after its run ends (see ``grace``), and
expires on its own anyway. What a scope grants is up to the code that owns it.

A token minted with ``hold_until_apply`` also holds the resource for its run
when it takes the resource's lock (used by managed state, see
``tf_state.store.lock_state``).
"""

from __future__ import annotations

import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import RunStatus

from ...models import Run, RunAccessToken
from ..api_tokens import hash_token, token_hash_candidates
from .grace import DEFAULT_GRACE_SECONDS, run_end_grace_passed

RUN_TOKEN_PREFIX = "hgm_run_"
_DISPLAY_PREFIX_LEN = 12
_TOKEN_ENTROPY_BYTES = 32
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 24 * 3600
#: Expired or revoked tokens are deleted this long after they stopped working.
_CLEANUP_AFTER = timedelta(days=1)


@dataclass(frozen=True)
class RunTokenPrincipal:
    """A validated run token: whose run it is and what it may touch."""

    token_id: UUID
    run_id: UUID
    step_id: str
    org_id: UUID
    scope: str
    hold_until_apply: bool = False


@dataclass(frozen=True)
class RunTokenRefusal:
    """Why a run token was refused; a known token also says whose it is (for the audit log)."""

    reason: str
    token_id: UUID | None = None
    run_id: UUID | None = None
    step_id: str | None = None
    org_id: UUID | None = None
    scope: str | None = None


async def lock_run_for_token(db: AsyncSession, run_id: UUID) -> Run | None:
    """The run, row-locked for this transaction, before a token is minted for it.

    A run's end shortens its live tokens in the transaction that ends it,
    which locks the same row: so that end either waits for the token being
    minted and shortens it too, or commits first and this sees the run ended.
    """
    stmt = (
        select(Run)
        .where(Run.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def mint_run_token(
    db: AsyncSession,
    run: Run,
    *,
    step_id: str,
    scope: str,
    ttl_seconds: int,
    hold_until_apply: bool = False,
) -> tuple[str, RunAccessToken]:
    """Create a token for ``run``'s step; returns the plaintext (shown once) and the row."""
    ttl = max(MIN_TTL_SECONDS, min(MAX_TTL_SECONDS, ttl_seconds))
    plaintext = f"{RUN_TOKEN_PREFIX}{secrets.token_urlsafe(_TOKEN_ENTROPY_BYTES)}"
    now = datetime.now(UTC)
    await db.execute(
        delete(RunAccessToken)
        .where(RunAccessToken.expires_at < now - _CLEANUP_AFTER)
        .execution_options(synchronize_session=False)
    )
    row = RunAccessToken(
        run_id=run.id,
        step_id=step_id,
        token_hash=hash_token(plaintext),
        display_prefix=plaintext[:_DISPLAY_PREFIX_LEN],
        scope=scope,
        created_at=now,
        expires_at=now + timedelta(seconds=ttl),
        hold_until_apply=hold_until_apply,
    )
    db.add(row)
    await db.flush()
    return plaintext, row


async def revoke_run_token(db: AsyncSession, run_id: UUID, token_id: UUID) -> str | None:
    """Revoke one token of a run; returns its step id (None if unknown). The caller commits."""
    token = (
        await db.execute(
            select(RunAccessToken).where(
                RunAccessToken.id == token_id, RunAccessToken.run_id == run_id
            )
        )
    ).scalar_one_or_none()
    if token is None:
        return None
    if token.revoked_at is None:
        token.revoked_at = datetime.now(UTC)
    return token.step_id


async def limit_run_tokens(db: AsyncSession, run_id: UUID, grace_seconds: int) -> int:
    """Make a run's live tokens expire within the grace period; returns how many.

    Locks the run's row first, so a token being minted (see ``lock_run_for_token``)
    is either already committed and shortened here, or minted after the run
    is seen to have ended. The caller commits.
    """
    await db.execute(select(Run.id).where(Run.id == run_id).with_for_update())
    deadline = datetime.now(UTC) + timedelta(seconds=grace_seconds)
    result = await db.execute(
        update(RunAccessToken)
        .where(
            RunAccessToken.run_id == run_id,
            RunAccessToken.revoked_at.is_(None),
            RunAccessToken.expires_at > deadline,
        )
        .values(expires_at=deadline)
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def run_token_refusal(
    token: RunAccessToken,
    run_status: RunStatus | str,
    run_finished_at: datetime | None,
    grace_seconds: int,
    *,
    now: datetime | None = None,
) -> str | None:
    """Why a run token no longer works, or None while it is live.

    The one definition of a live token, for the authenticator and for the
    locks the token took: not revoked, not expired, and its run not ended
    longer ago than the grace period (a backstop for a run whose end did not
    shorten its tokens).
    """
    now = now or datetime.now(UTC)
    if token.revoked_at is not None:
        return "run_token_revoked"
    expires_at = token.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at <= now:
        return "run_token_expired"
    if run_end_grace_passed(run_status, run_finished_at, grace_seconds, now=now):
        return "run_token_run_ended"
    return None


async def live_token_ids(
    db: AsyncSession, token_ids: Iterable[UUID], *, grace_seconds: int
) -> set[UUID]:
    """Which of ``token_ids`` are live (see ``run_token_refusal``); unknown ones are not."""
    wanted = set(token_ids)
    if not wanted:
        return set()
    rows = await db.execute(
        select(RunAccessToken, Run.status, Run.finished_at)
        .join(Run, Run.id == RunAccessToken.run_id)
        .where(RunAccessToken.id.in_(wanted))
    )
    now = datetime.now(UTC)
    return {
        token.id
        for token, status, finished_at in rows.tuples()
        if run_token_refusal(token, status, finished_at, grace_seconds, now=now) is None
    }


async def validate_run_token(
    db: AsyncSession, plaintext: str, *, run_end_grace_seconds: int = DEFAULT_GRACE_SECONDS
) -> RunTokenPrincipal | RunTokenRefusal:
    """The token's principal, or why it is refused (for logs and audit)."""
    result = await db.execute(
        select(RunAccessToken, Run.org_id, Run.status, Run.finished_at)
        .join(Run, Run.id == RunAccessToken.run_id)
        .where(RunAccessToken.token_hash.in_(token_hash_candidates(plaintext)))
    )
    row = result.one_or_none()
    if row is None:
        return RunTokenRefusal("run_token_unknown")
    token, org_id, status, finished_at = row
    refusal = run_token_refusal(token, status, finished_at, run_end_grace_seconds)
    if refusal is not None:
        return RunTokenRefusal(
            refusal,
            token_id=token.id,
            run_id=token.run_id,
            step_id=token.step_id,
            org_id=org_id,
            scope=token.scope,
        )
    return RunTokenPrincipal(
        token_id=token.id,
        run_id=token.run_id,
        step_id=token.step_id,
        org_id=org_id,
        scope=token.scope,
        hold_until_apply=bool(token.hold_until_apply),
    )
