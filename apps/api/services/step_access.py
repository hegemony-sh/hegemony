# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Access for container steps: what the platform and its extensions grant one step.

Before a container step runs, the worker asks once (``POST
/internal/runs/{run_id}/step-access``) and gets, from every provider that
answers, logins for container registries, a registry that keeps copies of
the images the step pulls, and where an image the step builds goes. The
providers are the enabled extensions that declare ``step_access`` (see
:mod:`packages.core.extensions.contract`), in id order. When the step ends the
worker hands each grant's handle back and its provider revokes it.

A provider that raises is reported to the worker as a problem and the others
still answer; each provider's work is committed on its own, so a failure
rolls back only its own. Each provider is asked with the run's row locked, so
the run cannot end while it grants, and with the session scoped to the run's
organization. Each has a few seconds, and all of them together answer well
within the worker's wait: a provider that runs out of time is cancelled and
rolled back, and those the time no longer covers are not asked, both reported
as problems. The worker treats any problem as "some access is missing": a
step that builds an image then gets no build target rather than building
somewhere unplanned.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.extensions import (
    ImageBuildAccess,
    ImageCacheAccess,
    RegistryLogin,
    StepAccess,
    StepAccessRefused,
    StepAccessRequest,
    get_extension,
)
from packages.core.settings import get_settings

from ..models import Run
from ..tenancy import current_org_id
from .run_tokens import lock_run_for_token
from .statuses import TERMINAL_RUN_STATUSES

logger = logging.getLogger(__name__)

#: A grant's handle: what the worker hands back to revoke it, one path segment.
_HANDLE_RE = re.compile(r"^[^/]{1,200}$")

#: How long what is granted may last, whatever the step asks for.
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 24 * 3600

#: How long one provider may take to grant, the run's lock included.
PROVIDER_TIMEOUT_SECONDS = 10.0
#: How long all providers may take together: the worker waits 30 seconds for
#: the answer (``docker_config.open_step_access``), and gives up on all of it
#: then, healthy providers' access included.
TOTAL_TIMEOUT_SECONDS = 20.0

GrantFn = Callable[[AsyncSession, StepAccessRequest], Awaitable[StepAccess | None]]
RevokeFn = Callable[[AsyncSession, str, str], Awaitable[None]]


@dataclass(frozen=True)
class Provider:
    """One source of step access: an enabled extension that declares it."""

    id: str
    # Names it in what the step's log says, "The Container registry extension".
    label: str
    grant: GrantFn
    revoke: RevokeFn


@dataclass(frozen=True)
class Granted:
    """One provider's grant, checked."""

    provider: str
    access: StepAccess


@dataclass(frozen=True)
class Problem:
    """A provider that could not grant access, and the message for the step's log."""

    provider: str
    message: str


def clamp_ttl(ttl_seconds: int) -> int:
    """The lifetime the platform grants for what a step asks."""
    return max(MIN_TTL_SECONDS, min(int(ttl_seconds), MAX_TTL_SECONDS))


class _ShapeError(Exception):
    """A provider's answer that cannot reach the worker; the message says why."""


class _TimedOut(Exception):
    """A provider that did not answer in the time it had; the message says how long."""


def _extension_provider(installed: Any) -> Provider | None:
    """An installed extension as a provider, or None when it grants no step access."""
    extension = installed.extension
    if extension.step_access is None or extension.revoke_step_access is None:
        return None
    from .extensions import extension_context

    context = extension_context(installed, get_settings())
    step_access = extension.step_access
    revoke_step_access = extension.revoke_step_access

    async def grant(db: AsyncSession, request: StepAccessRequest) -> StepAccess | None:
        return await step_access(context, db, request)

    async def revoke(db: AsyncSession, run_id: str, handle: str) -> None:
        await revoke_step_access(context, db, run_id, handle)

    return Provider(
        id=extension.id, label=f"The {extension.name} extension", grant=grant, revoke=revoke
    )


async def providers(db: AsyncSession) -> list[Provider]:
    """The providers that answer a step now: enabled extensions, in id order."""
    from .extensions import enabled_extensions

    found: list[Provider] = []
    for installed in await enabled_extensions(db):
        provider = _extension_provider(installed)
        if provider is not None:
            found.append(provider)
    return found


def provider_for_revoke(provider_id: str) -> Provider | None:
    """The provider that granted ``provider_id``'s grants, enabled or not.

    An extension disabled while a step ran still revokes what it granted.
    """
    installed = get_extension(provider_id)
    return _extension_provider(installed) if installed is not None else None


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _texts(value: Any) -> bool:
    """A list or tuple of non-blank texts; a text itself is not one."""
    return isinstance(value, list | tuple) and all(_text(item) for item in value)


@contextmanager
def _org_scope(org_id: UUID | None) -> Iterator[None]:
    """Scope the session to the run's organization while a provider works.

    The worker's routes have no user, so the session is otherwise unscoped: a
    provider that forgets to filter by organization would see every tenant.
    """
    if org_id is None:
        yield
        return
    token = current_org_id.set(org_id)
    try:
        yield
    finally:
        current_org_id.reset(token)


async def _roll_back(db: AsyncSession) -> None:
    """Roll the session back; drop its connection when that fails.

    A provider cancelled in the middle of a query can leave the connection
    unusable; dropping it ends the transaction (and the run's lock) on the
    server, and the next provider gets a fresh connection.
    """
    try:
        await db.rollback()
    except Exception:
        logger.warning("Could not roll back after a step-access provider; dropping its connection")
        await db.invalidate()


async def _lock_live_run(db: AsyncSession, run_id: str) -> None:
    """Lock the run's row for this provider's transaction; refuse once it has ended.

    The run's end takes the same lock, so it waits until what this provider
    grants is committed (and is then revoked with the step), or ends first and
    the provider is not asked.
    """
    run = await lock_run_for_token(db, UUID(run_id))
    if run is None or run.status in TERMINAL_RUN_STATUSES:
        raise StepAccessRefused("the run has ended")


def _shape_problem(access: Any, request: StepAccessRequest) -> str | None:
    """Why a provider's answer cannot reach the worker, or None."""
    if not isinstance(access, StepAccess):
        return f"it answered {type(access).__name__}, not a StepAccess"
    if not isinstance(access.handle, str) or not _HANDLE_RE.match(access.handle):
        return "its handle is not 1 to 200 characters without a slash"
    for login in access.logins:
        if not isinstance(login, RegistryLogin) or not (
            _text(login.registry) and _text(login.username) and _text(login.password)
        ):
            return "it answered a login without a registry, user name or password"
    cache = access.image_cache
    if cache is not None and not (
        isinstance(cache, ImageCacheAccess)
        and _text(cache.registry)
        and _text(cache.api_url)
        and _text(cache.namespace)
        and _texts(cache.read_namespaces)
    ):
        return "its image cache lacks a registry, an API URL or a namespace"
    build = access.image_build
    if build is not None:
        if not (
            isinstance(build, ImageBuildAccess)
            and _text(build.registry)
            and _text(build.namespace)
            and isinstance(build.push, bool)
        ):
            return "its image build target lacks a registry or a namespace"
        if not request.builds_images:
            return "it answered an image build target for a step that builds no image"
    return None


async def grant_step_access(
    db: AsyncSession, request: StepAccessRequest
) -> tuple[list[Granted], list[Problem]]:
    """Ask every provider for the step's access; commits each provider's work.

    Returns the grants and the providers that failed. A provider that answers
    None grants nothing and is not a problem. Each provider is asked in its
    own transaction, with the run's row locked and the session scoped to the
    run's organization, and within :data:`PROVIDER_TIMEOUT_SECONDS` and what
    is left of :data:`TOTAL_TIMEOUT_SECONDS`.
    """
    granted: list[Granted] = []
    problems: list[Problem] = []
    org_id = UUID(request.org_id)
    deadline = time.monotonic() + TOTAL_TIMEOUT_SECONDS
    for provider in await providers(db):
        budget = min(PROVIDER_TIMEOUT_SECONDS, deadline - time.monotonic())
        if budget <= 0:
            logger.warning(
                "%s was not asked for a container step's access: no time was left",
                provider.label,
                extra={
                    "provider": provider.id,
                    "run_id": request.run_id,
                    "step_id": request.step_id,
                },
            )
            problems.append(
                Problem(
                    provider.id,
                    f"{provider.label} was not asked: the providers before it used up the time",
                )
            )
            continue
        try:
            with _org_scope(org_id):
                scope = asyncio.timeout(budget)
                try:
                    async with scope:
                        await _lock_live_run(db, request.run_id)
                        access = await provider.grant(db, request)
                except TimeoutError as exc:
                    if not scope.expired():
                        raise
                    raise _TimedOut(f"it did not answer within {budget:.1f} seconds") from exc
                if access is not None:
                    problem = _shape_problem(access, request)
                    if problem is not None:
                        raise _ShapeError(problem)
                await db.commit()
        except Exception as exc:
            await _roll_back(db)
            logger.warning(
                "%s could not grant a container step access",
                provider.label,
                exc_info=not isinstance(exc, _ShapeError | _TimedOut | StepAccessRefused),
                extra={
                    "provider": provider.id,
                    "run_id": request.run_id,
                    "step_id": request.step_id,
                    "error": type(exc).__name__,
                },
            )
            # Any other message may carry what the provider was given; only a
            # refusal on purpose and the platform's own checks are quoted.
            quoted = isinstance(exc, _ShapeError | _TimedOut | StepAccessRefused) and str(exc)
            detail = str(exc) if quoted else type(exc).__name__
            problems.append(
                Problem(provider.id, f"{provider.label} could not grant access ({detail})")
            )
            continue
        if access is not None:
            granted.append(Granted(provider.id, access))
    return granted, problems


async def revoke_step_access(db: AsyncSession, provider_id: str, run_id: str, handle: str) -> bool:
    """Revoke one grant; False when no installed provider has that id. Commits.

    The session is scoped to the run's organization while the provider
    revokes, as while it granted (unscoped only once the run is gone).
    """
    provider = provider_for_revoke(provider_id)
    if provider is None:
        return False
    run = await db.get(Run, UUID(run_id))
    with _org_scope(run.org_id if run is not None else None):
        await provider.revoke(db, run_id, handle)
        await db.commit()
    return True
