# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""In-process TTL caches for organization and membership lookups.

The RBAC middleware resolves the active organization on every request that
carries a principal. To keep that from becoming a per-request DB hit storm,
org rows and membership roles are cached in-process with a short TTL,
mirroring the permission-overrides cache pattern (see ``permissions.py``).

Cache invalidation:
- ``invalidate_org_caches()`` must be called by every code path that mutates
  ``organizations`` or ``org_memberships`` (see routers/orgs.py).
- Multi-replica deployments converge within ``ORG_CACHE_TTL_SECONDS`` —
  the same documented tradeoff as permission overrides.

All lookups take an explicit ``session_factory`` (async_sessionmaker) so the
middleware can pass its module-level factory, which tests monkeypatch.
"""

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

if TYPE_CHECKING:
    from .principal import Principal

logger = logging.getLogger(__name__)

ORG_CACHE_TTL_SECONDS = 30
USER_PROVISION_THROTTLE_SECONDS = 60

# Bounds so the in-process caches can't grow without limit over the process
# lifetime (distinct bad X-Org-Id values, distinct subs). Entries are short
# lived; a periodic sweep drops expired ones and a hard cap is the backstop.
_CACHE_SWEEP_INTERVAL_SECONDS = 60
_CACHE_MAX_ENTRIES = 50_000


@dataclass(frozen=True)
class CachedOrg:
    """Minimal immutable projection of an Organization row."""

    id: UUID
    slug: str
    name: str
    is_active: bool


# ref (lowercased uuid-str or slug) -> (expires_at_monotonic, CachedOrg | None)
_org_cache: dict[str, tuple[float, CachedOrg | None]] = {}
# (principal sub, org_id) -> (expires_at_monotonic, role | None)
_membership_cache: dict[tuple[str, UUID], tuple[float, str | None]] = {}
# principal sub -> monotonic time of last provisioning attempt
_provision_throttle: dict[str, float] = {}
# Single-slot cache for the designated shared org (organizations.is_shared):
# (expires_at_monotonic, CachedOrg | None). None = no active shared org.
_shared_org_cache: tuple[float, CachedOrg | None] | None = None

# monotonic time of the last expiry sweep (gates how often we walk the dicts)
_last_sweep: float = 0.0


def _sweep_expired(now: float) -> None:
    """Drop expired entries; hard-clear any dict still over the cap.

    Interval-gated so it runs at most once per ``_CACHE_SWEEP_INTERVAL_SECONDS``.
    Called from the cache *write* paths, so it never adds latency to a hit.
    """
    global _last_sweep
    if now - _last_sweep < _CACHE_SWEEP_INTERVAL_SECONDS:
        return
    _last_sweep = now

    for key in [k for k, (expires, _) in _org_cache.items() if expires <= now]:
        _org_cache.pop(key, None)
    for mkey in [k for k, (expires, _) in _membership_cache.items() if expires <= now]:
        _membership_cache.pop(mkey, None)
    throttle_cutoff = now - USER_PROVISION_THROTTLE_SECONDS
    for skey in [k for k, ts in _provision_throttle.items() if ts <= throttle_cutoff]:
        _provision_throttle.pop(skey, None)

    # Backstop against pathological churn within a single window: a full
    # clear is safe given the short TTL (entries simply repopulate).
    if len(_org_cache) > _CACHE_MAX_ENTRIES:
        _org_cache.clear()
    if len(_membership_cache) > _CACHE_MAX_ENTRIES:
        _membership_cache.clear()
    if len(_provision_throttle) > _CACHE_MAX_ENTRIES:
        _provision_throttle.clear()


def invalidate_org_caches() -> None:
    """Drop all cached org/membership entries.

    Call after any mutation of organizations or org_memberships.
    """
    global _shared_org_cache
    _org_cache.clear()
    _membership_cache.clear()
    _shared_org_cache = None


def reset_org_caches_for_tests() -> None:
    """Full reset including the provisioning throttle (test isolation)."""
    global _last_sweep
    invalidate_org_caches()
    _provision_throttle.clear()
    _last_sweep = 0.0


def _normalize_ref(ref: str) -> str:
    return ref.strip().lower()


async def get_org_by_ref(ref: str, session_factory) -> CachedOrg | None:
    """Look up an organization by UUID string or slug, with TTL caching.

    Both hits and misses are cached (negative caching keeps repeated bad
    headers from hammering the DB). Returns None when no org matches.
    """
    key = _normalize_ref(ref)
    if not key:
        return None

    now = time.monotonic()
    cached = _org_cache.get(key)
    if cached is not None and cached[0] > now:
        return cached[1]

    from ..models import Organization

    try:
        org_uuid = UUID(key)
    except ValueError:
        org_uuid = None

    stmt = select(Organization)
    if org_uuid is not None:
        stmt = stmt.where(Organization.id == org_uuid)
    else:
        stmt = stmt.where(Organization.slug == key)

    async with session_factory() as session:
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()

    entry: CachedOrg | None = None
    if row is not None:
        entry = CachedOrg(id=row.id, slug=row.slug, name=row.name, is_active=row.is_active)

    expires = now + ORG_CACHE_TTL_SECONDS
    _org_cache[key] = (expires, entry)
    if entry is not None:
        # A row is reachable both by id and slug; prime both keys.
        _org_cache[str(entry.id).lower()] = (expires, entry)
        _org_cache[entry.slug.lower()] = (expires, entry)
    _sweep_expired(now)
    return entry


async def get_shared_org(session_factory) -> CachedOrg | None:
    """Return the ACTIVE designated shared org (is_shared flag), TTL-cached.

    None when no org carries the flag or the flagged org is deactivated —
    the read fallback is off in both cases. Single-slot cache; invalidated
    with the other org caches on every org mutation.
    """
    global _shared_org_cache
    now = time.monotonic()
    cached = _shared_org_cache
    if cached is not None and cached[0] > now:
        return cached[1]

    from ..models import Organization

    stmt = select(Organization).where(
        Organization.is_shared.is_(True),
        Organization.is_active.is_(True),
    )
    async with session_factory() as session:
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()

    entry: CachedOrg | None = None
    if row is not None:
        entry = CachedOrg(id=row.id, slug=row.slug, name=row.name, is_active=row.is_active)
    _shared_org_cache = (now + ORG_CACHE_TTL_SECONDS, entry)
    return entry


async def get_membership_role(sub: str, org_id: UUID, session_factory) -> str | None:
    """Return the caller's membership role in the org (or None), TTL-cached.

    ``sub`` is the principal subject; membership is joined through the local
    users table (users.sub -> org_memberships.user_id).
    """
    cache_key = (sub, org_id)
    now = time.monotonic()
    cached = _membership_cache.get(cache_key)
    if cached is not None and cached[0] > now:
        return cached[1]

    from ..models import OrgMembership, User

    stmt = (
        select(OrgMembership.role)
        .join(User, User.id == OrgMembership.user_id)
        .where(User.sub == sub, OrgMembership.org_id == org_id)
    )
    async with session_factory() as session:
        result = await session.execute(stmt)
        role = result.scalar_one_or_none()

    _membership_cache[cache_key] = (now + ORG_CACHE_TTL_SECONDS, role)
    _sweep_expired(now)
    return role


async def list_membership_org_ids(sub: str, session_factory) -> list[UUID]:
    """Return all org ids the principal is a member of (uncached).

    Only used on the no-header fallback path (sole-membership detection),
    which short-circuits through the org cache on subsequent requests.
    """
    from ..models import OrgMembership, User

    stmt = (
        select(OrgMembership.org_id)
        .join(User, User.id == OrgMembership.user_id)
        .where(User.sub == sub)
    )
    async with session_factory() as session:
        result = await session.execute(stmt)
        return list(result.scalars().all())


def should_attempt_provisioning(sub: str) -> bool:
    """Throttle login-time user upserts to once per sub per window."""
    now = time.monotonic()
    last = _provision_throttle.get(sub)
    if last is not None and (now - last) < USER_PROVISION_THROTTLE_SECONDS:
        return False
    _provision_throttle[sub] = now
    _sweep_expired(now)
    return True


async def authorize_org_resource_stream(
    principal: "Principal",
    resource_org_id: UUID,
    session_factory,
    *,
    resource_label: str = "Run",
) -> None:
    """Authorize a ticket-authenticated SSE stream for an org-scoped resource.

    The SSE routes carry custom ticket auth and run outside the middleware org
    net, so this reproduces the interactive read fallback (``org_read_filter``)
    by hand:

    - platform admins stream anything;
    - a viewer-or-higher member of the resource's own org streams it;
    - when the resource belongs to the designated shared org, any member of any
      org streams it too — the shared org's rows surface to every consumer org
      on the REST read surfaces, so live streaming must match.

    Raises 404 for no access (a resource in another tenant is never disclosed)
    and 403 when the caller is a member of the resource's org but lacks the
    viewer role.
    """
    from fastapi import HTTPException

    from .org_resolution import ORG_ROLE_EXPANSION, is_platform_admin

    if is_platform_admin(principal):
        return

    role = await get_membership_role(principal.sub, resource_org_id, session_factory)
    if role is not None:
        if "viewer" not in ORG_ROLE_EXPANSION.get(role, frozenset({role})):
            raise HTTPException(
                status_code=403,
                detail="Insufficient permissions. Required organization viewer role",
            )
        return

    # Not a member of the resource's own org. Admit the shared-org read
    # fallback: any org membership is enough, since every membership role
    # expands to at least ``viewer`` and the shared org's rows are readable
    # from every consumer org.
    shared = await get_shared_org(session_factory)
    if (
        shared is not None
        and shared.id == resource_org_id
        and await list_membership_org_ids(principal.sub, session_factory)
    ):
        return

    raise HTTPException(status_code=404, detail=f"{resource_label} not found")
