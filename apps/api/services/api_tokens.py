# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Personal Access Token (PAT) service.

Encapsulates token generation, hashing, and verification for admin-issued PATs.

Token format
------------
    hgm_pat_<base64url-32-bytes>

The plaintext token is shown to the creator exactly once. Only an HMAC-SHA-256
digest of the token (keyed by ``settings.pat_pepper`` if configured) is
persisted.  ``display_prefix`` stores the first 12 characters so admins can
visually identify tokens in lists without seeing the secret.

The pepper can be rotated: while ``settings.pat_pepper_previous`` holds the
old one, a token stored under it still matches (:func:`token_hash_candidates`),
and a PAT's stored digest moves to the current pepper when it is next used.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "hgm_pat_"
_DISPLAY_PREFIX_LEN = 12
_TOKEN_ENTROPY_BYTES = 32

# Allowed scope/role names for PATs. Mirrors the Keycloak realm roles used by
# the API's RBAC policy.
ALLOWED_SCOPES: frozenset[str] = frozenset(
    {"admin", "editor", "operator", "approver", "auditor", "viewer"}
)

# Throttle window for ``last_used_at`` updates to avoid a DB write per request.
_LAST_USED_THROTTLE_SECONDS = 60.0
_LAST_USED_CACHE_MAX = 1024
_last_used_cache: OrderedDict[str, float] = OrderedDict()


def generate_token() -> tuple[str, bytes, str]:
    """Generate a new PAT.

    Returns a tuple of ``(plaintext, token_hash, display_prefix)``.
    """
    body = secrets.token_urlsafe(_TOKEN_ENTROPY_BYTES)
    plaintext = f"{TOKEN_PREFIX}{body}"
    return plaintext, hash_token(plaintext), plaintext[:_DISPLAY_PREFIX_LEN]


def hash_token(plaintext: str) -> bytes:
    """Hash a PAT plaintext for storage / lookup.

    Uses HMAC-SHA-256 with ``settings.pat_pepper`` when configured. Falls back
    to plain SHA-256 if no pepper is set (non-production only — production
    enforces a pepper in :mod:`packages.core.settings`).
    """
    return _digest(get_settings().pat_pepper, plaintext)


def token_hash_candidates(plaintext: str) -> tuple[bytes, ...]:
    """The digests a stored token may carry, the current pepper's first.

    While a pepper is being rotated out (``settings.pat_pepper_previous``), a
    token stored before the rotation still carries the old pepper's digest.
    """
    settings = get_settings()
    current = _digest(settings.pat_pepper, plaintext)
    previous = settings.pat_pepper_previous
    if previous and previous != settings.pat_pepper:
        return current, _digest(previous, plaintext)
    return (current,)


def _digest(pepper: str, plaintext: str) -> bytes:
    """HMAC-SHA-256 of ``plaintext`` keyed by ``pepper``, or plain SHA-256 without one."""
    if pepper:
        return hmac.new(pepper.encode("utf-8"), plaintext.encode("utf-8"), hashlib.sha256).digest()
    return hashlib.sha256(plaintext.encode("utf-8")).digest()


async def move_to_current_pepper(db: AsyncSession, pat_id: object, token_hash: bytes) -> None:
    """Store PAT ``pat_id`` under ``token_hash``, its current pepper's digest.

    Best-effort, like :func:`touch_last_used`: the token stays usable under the
    previous pepper until this succeeds.
    """
    from sqlalchemy import update

    from ..models import PersonalAccessToken

    try:
        await db.execute(
            update(PersonalAccessToken)
            .where(PersonalAccessToken.id == pat_id)
            .values(token_hash=token_hash)
        )
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("Failed to move PAT %s to the current pepper", pat_id)


def compute_expiry(expires_in_days: int | None) -> datetime | None:
    """Validate and resolve an expiry timestamp.

    Raises ``ValueError`` if ``expires_in_days`` exceeds
    ``settings.pat_max_lifetime_days`` (when that cap is non-zero).
    """
    cap = get_settings().pat_max_lifetime_days
    if expires_in_days is None:
        if cap > 0:
            # Default to the cap when the caller did not specify a lifetime.
            return datetime.now(UTC) + timedelta(days=cap)
        return None

    if expires_in_days <= 0:
        if cap > 0:
            raise ValueError(
                "expires_in_days must be positive when a maximum PAT lifetime is configured"
            )
        return None

    if cap > 0 and expires_in_days > cap:
        raise ValueError(
            f"expires_in_days={expires_in_days} exceeds maximum allowed lifetime of {cap} days"
        )
    return datetime.now(UTC) + timedelta(days=expires_in_days)


def validate_scopes(scopes: list[str]) -> list[str]:
    """Normalize and validate the requested scope list."""
    if not scopes:
        raise ValueError("At least one scope is required")
    normalized = sorted({s.strip().lower() for s in scopes if s and s.strip()})
    invalid = [s for s in normalized if s not in ALLOWED_SCOPES]
    if invalid:
        raise ValueError(f"Unknown scope(s): {', '.join(invalid)}")
    return normalized


async def touch_last_used(db: AsyncSession, token_hash: bytes) -> None:
    """Update ``last_used_at`` for the given token, throttled in-process.

    Best-effort: failures are logged and swallowed. The token_hash key is held
    in an LRU map keyed by the hex digest so we cap memory growth.
    """
    from sqlalchemy import update

    from ..models import PersonalAccessToken

    key = token_hash.hex()
    now = time.monotonic()
    last = _last_used_cache.get(key)
    if last is not None and (now - last) < _LAST_USED_THROTTLE_SECONDS:
        _last_used_cache.move_to_end(key)
        return

    _last_used_cache[key] = now
    _last_used_cache.move_to_end(key)
    while len(_last_used_cache) > _LAST_USED_CACHE_MAX:
        _last_used_cache.popitem(last=False)

    try:
        await db.execute(
            update(PersonalAccessToken)
            .where(PersonalAccessToken.token_hash == token_hash)
            .values(last_used_at=datetime.now(UTC))
        )
        await db.commit()
    except Exception:  # pragma: no cover - best-effort write
        logger.exception("Failed to update PAT last_used_at")
