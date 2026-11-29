# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Installed extensions in the API: their switch, their gate, their lifecycle.

Discovery and the contract live in :mod:`packages.core.extensions`. This
module adds what needs the API: the platform admin's switch (one row per
extension in ``platform_extensions``; no row means disabled), the dependency
that answers 404 on an extension's routes while it is disabled, and the
lifecycle hooks this process runs.

The switch is read from the database on every gated request, so enabling or
disabling an extension takes effect in every API replica at once, with no
restart. Hooks are per process: ``startup`` runs at this process's start for
every enabled extension, and right after an admin enables one here.
``shutdown`` mirrors it. Every replica also runs :func:`reconcile_loop`, which
brings it in line with a switch another replica made: within
``HEGEMONY_EXTENSION_RECONCILE_SECONDS``, or at once on PostgreSQL, where a
switch notifies every replica (:data:`SWITCH_CHANNEL`) when it commits.

``HEGEMONY_EXTENSIONS_ENABLE`` switches extensions on at API start, for a
deployment that wants one on from its first start
(:func:`enable_listed_extensions`); only one never switched before.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Literal

from fastapi import Depends, HTTPException
from sqlalchemy import pool, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine

from packages.core.enums import AuditResourceType
from packages.core.extensions import (
    ExtensionContext,
    InstalledExtension,
    get_extension,
    installed_extensions,
    refused_extensions,
)

from ..audit import emit_audit_log
from ..audit_context import bind_audit_context, system_audit_context
from ..db import async_session_factory, get_db
from ..models import PlatformExtension

logger = logging.getLogger(__name__)

HookName = Literal["on_enable", "on_disable", "startup", "shutdown"]

#: The PostgreSQL channel a committed switch notifies, with the extension's id.
SWITCH_CHANNEL = "hegemony_extension_switch"

#: The ``updated_by`` of a switch :func:`enable_listed_extensions` makes.
EXTENSIONS_ENABLE_ACTOR = "HEGEMONY_EXTENSIONS_ENABLE"

# Extensions whose startup hook ran in this process (or that have none) and
# that are enabled here; their shutdown hook runs when the process stops.
_started: set[str] = set()
# The stored switch (enabled, updated_at) this process last acted on, per
# extension: a pass that finds the same one does nothing, so a failing
# startup is tried again only once the switch changes.
_applied: dict[str, tuple[bool, datetime | None]] = {}
# One lock per extension, so its startup and shutdown never interleave.
_locks: dict[str, asyncio.Lock] = {}


class ExtensionHookError(Exception):
    """A lifecycle hook raised; the message is safe to show a platform admin."""


@dataclass(frozen=True)
class ExtensionState:
    """The stored switch of one extension (defaults when it was never switched)."""

    enabled: bool
    updated_at: datetime | None
    updated_by: str | None


def extension_context(installed: InstalledExtension, settings: Any) -> ExtensionContext:
    """What the extension's hooks get: its id, the platform's and its own settings, a logger."""
    return ExtensionContext(
        extension_id=installed.id,
        settings=settings,
        logger=logging.getLogger(f"hegemony.extensions.{installed.id}"),
        extension_settings=installed.settings,
    )


async def run_hook(installed: InstalledExtension, hook: HookName, settings: Any) -> None:
    """Run one lifecycle hook of an extension, if it declares it.

    Raises :class:`ExtensionHookError` with the hook's error; the full
    traceback goes to the log.
    """
    fn: Callable[[ExtensionContext], Awaitable[None]] | None = getattr(installed.extension, hook)
    if fn is None:
        return
    try:
        await fn(extension_context(installed, settings))
    except Exception as exc:
        logger.exception("Extension %s: %s hook failed", installed.id, hook)
        raise ExtensionHookError(
            f"The {installed.extension.name} extension's {hook} hook failed: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


async def stored_states(db: AsyncSession) -> dict[str, ExtensionState]:
    """Every stored switch, by extension id (installed or not)."""
    rows = (await db.execute(select(PlatformExtension))).scalars().all()
    return {
        row.id: ExtensionState(
            enabled=row.enabled, updated_at=row.updated_at, updated_by=row.updated_by
        )
        for row in rows
    }


async def _current_state(db: AsyncSession, extension_id: str) -> ExtensionState:
    """The extension's stored switch as committed now (no row: disabled)."""
    row = (
        await db.execute(
            select(
                PlatformExtension.enabled,
                PlatformExtension.updated_at,
                PlatformExtension.updated_by,
            ).where(PlatformExtension.id == extension_id)
        )
    ).one_or_none()
    if row is None:
        return ExtensionState(enabled=False, updated_at=None, updated_by=None)
    return ExtensionState(enabled=row.enabled, updated_at=row.updated_at, updated_by=row.updated_by)


async def is_enabled(db: AsyncSession, extension_id: str) -> bool:
    """Whether a platform admin has the extension enabled (installed or not)."""
    enabled = (
        await db.execute(
            select(PlatformExtension.enabled).where(PlatformExtension.id == extension_id)
        )
    ).scalar_one_or_none()
    return bool(enabled)


async def enabled_extensions(db: AsyncSession) -> list[InstalledExtension]:
    """The installed, not refused extensions that are enabled, sorted by id."""
    states = await stored_states(db)
    return [
        installed
        for installed in installed_extensions()
        if (state := states.get(installed.id)) is not None and state.enabled
    ]


def require_extension_enabled(extension_id: str) -> Callable[..., Awaitable[None]]:
    """A route dependency that answers 404 while the extension is disabled.

    The platform adds it to every route an extension mounts, so a disabled
    extension's routes look like routes that do not exist.
    """

    async def _require_enabled(db: AsyncSession = Depends(get_db)) -> None:
        installed = get_extension(extension_id)
        enabled = installed is not None and await is_enabled(db, extension_id)
        # End this read before the handler runs: a handler may read a large request
        # body (an image archive, say) before it needs the database, and the session's
        # connection goes back to the pool meanwhile. Nothing is loaded or written
        # yet, so this only ends the read; the handler's first query starts afresh.
        await db.commit()
        if not enabled:
            name = installed.extension.name if installed is not None else extension_id
            raise HTTPException(status_code=404, detail=f"The {name} extension is not enabled")

    return _require_enabled


async def _locked_row(db: AsyncSession, extension_id: str) -> PlatformExtension | None:
    """The extension's switch row, locked until the transaction ends."""
    return (
        await db.execute(
            select(PlatformExtension).where(PlatformExtension.id == extension_id).with_for_update()
        )
    ).scalar_one_or_none()


async def _ensure_row(db: AsyncSession, extension_id: str) -> bool:
    """Insert a disabled switch row unless one exists, without failing on a race.

    A row that exists can be locked, so first-time enables serialize on it
    like later switches do. On PostgreSQL a concurrent inserter of the same
    id waits here until the first one's transaction ends. Returns whether
    this call inserted the row: then no other transaction can switch the
    extension until this one ends.
    """
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover - the platform runs on PostgreSQL, the tests on SQLite
        raise RuntimeError(f"unsupported database dialect {dialect!r}")
    inserted = await db.execute(
        insert(PlatformExtension)
        .values(id=extension_id, enabled=False)
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(PlatformExtension.id)
    )
    return inserted.scalar_one_or_none() is not None


async def set_enabled(
    db: AsyncSession,
    installed: InstalledExtension,
    enabled: bool,
    *,
    updated_by: str | None,
    settings: Any,
) -> tuple[ExtensionState, PlatformExtension] | None:
    """Switch an extension, running its ``on_enable`` or ``on_disable`` hook first.

    The extension's switch row is locked (created first, disabled, if the
    extension was never switched) before the hook runs and until the caller's
    transaction ends, so switches of one extension never overlap, in any API
    replica: a second request waits, then finds the switch already where it
    wanted it, or switches it back with its own hook. Returns the previous
    state and the flushed row, or None when the extension already is in the
    requested state (no hook runs; the caller rolls back, which also drops a
    row this call created). The caller audits and commits, then calls
    :func:`apply_in_process`. A hook that raises leaves the switch untouched
    (:class:`ExtensionHookError`; the caller rolls back); a hook that succeeds
    may run again if the commit fails, so hooks must be safe to repeat.
    """
    row = await _locked_row(db, installed.id)
    if row is None:
        await _ensure_row(db, installed.id)
        row = await _locked_row(db, installed.id)
        if row is None:  # pragma: no cover - the insert above guarantees a row
            raise RuntimeError(f"no switch row for extension {installed.id}")
    previous = ExtensionState(
        enabled=row.enabled, updated_at=row.updated_at, updated_by=row.updated_by
    )
    if previous.enabled == enabled:
        return None

    await run_hook(installed, "on_enable" if enabled else "on_disable", settings)

    row.enabled = enabled
    row.updated_by = updated_by
    await db.flush()
    await _notify_switch(db, installed.id)
    return previous, row


async def _notify_switch(db: AsyncSession, extension_id: str) -> None:
    """Wake every replica's :func:`reconcile_loop` once the switch commits (PostgreSQL).

    PostgreSQL delivers the notification on commit and drops it on rollback.
    """
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(
            text("SELECT pg_notify(:channel, :extension_id)"),
            {"channel": SWITCH_CHANNEL, "extension_id": extension_id},
        )


def _lock_for(extension_id: str) -> asyncio.Lock:
    """The lock that serializes one extension's startup and shutdown in this process."""
    return _locks.setdefault(extension_id, asyncio.Lock())


async def _start(installed: InstalledExtension, settings: Any) -> None:
    """Run ``startup`` unless already started; the caller holds the extension's lock."""
    if installed.id in _started:
        return
    try:
        await run_hook(installed, "startup", settings)
    except ExtensionHookError:
        return
    _started.add(installed.id)


async def _stop(installed: InstalledExtension, settings: Any) -> bool:
    """Run ``shutdown`` if started; whether it is stopped. The caller holds the lock.

    A ``shutdown`` that raises leaves the extension started: whatever it was
    to stop may still run, so the next pass tries again.
    """
    if installed.id not in _started:
        return True
    try:
        await run_hook(installed, "shutdown", settings)
    except ExtensionHookError:
        return False
    _started.discard(installed.id)
    return True


async def _bring_in_line(
    installed: InstalledExtension,
    read_state: Callable[[], Awaitable[ExtensionState]],
    settings: Any,
) -> None:
    """Run ``startup`` or ``shutdown`` so this process matches the stored switch.

    Reads the switch (``read_state``) under the extension's lock, so it acts
    on the switch as committed when it gets its turn. Does nothing when the
    switch is the one this process last acted on. An extension found enabled
    under a newer switch than the one it was started under (another replica
    disabled and enabled it again in between) is stopped and started again,
    as if this process had seen both. A ``shutdown`` that raises leaves the
    switch unapplied, so the next pass tries again; a ``startup`` that raises
    is tried again only once the switch changes. Raises when the switch cannot
    be read.
    """
    async with _lock_for(installed.id):
        state = await read_state()
        seen = (state.enabled, state.updated_at)
        if _applied.get(installed.id) == seen:
            return
        if not await _stop(installed, settings):
            return
        _applied[installed.id] = seen
        if state.enabled:
            await _start(installed, settings)


async def apply_in_process(installed: InstalledExtension, db: AsyncSession, settings: Any) -> None:
    """After a committed switch, bring this process in line with the stored switch.

    Transitions of one extension are serialized, and each reads the switch
    as committed when it gets its turn, not the value its request asked
    for: a disable that lands while the enable's ``startup`` still runs
    waits, then sees the switch off and runs ``shutdown``. A failing
    ``startup`` leaves the extension enabled (the switch is committed) and
    is logged; the admin sees the extension's own errors on its routes.
    Raises nothing.
    """
    try:
        await _bring_in_line(installed, lambda: _current_state(db, installed.id), settings)
    except Exception:
        logger.exception("Extension %s: could not read its switch", installed.id)


async def reconcile_extensions(settings: Any) -> None:
    """Bring this process in line with every installed extension's stored switch.

    What another replica switched since this one last looked gets its
    ``startup`` or ``shutdown`` here; a switch this process already acted
    on runs nothing. Never raises: a database it cannot read is tried again
    on the next pass.
    """

    async def _read(extension_id: str) -> ExtensionState:
        # A session of its own, closed before the hook runs: a startup may
        # take a while, and holds no connection meanwhile.
        async with async_session_factory() as session:
            return await _current_state(session, extension_id)

    try:
        for item in installed_extensions():
            await _bring_in_line(item, partial(_read, item.id), settings)
    except Exception:
        logger.exception("Could not read the extensions' switches; trying again later")


def listed_extension_ids(value: str) -> list[str]:
    """The extension ids a comma-separated setting names, in order, without repeats."""
    ids: list[str] = []
    for item in value.split(","):
        extension_id = item.strip()
        if extension_id and extension_id not in ids:
            ids.append(extension_id)
    return ids


async def _enable_if_never_switched(
    db: AsyncSession, installed: InstalledExtension, settings: Any
) -> None:
    """Switch ``installed`` on unless it has a switch row; the caller's session.

    Claims the switch row by inserting it, rather than checking that none
    exists first: a check cannot lock a row that is not there, so another
    replica and an admin could switch the extension on and off between the
    check and the switch, and this would switch it back on. An insert that
    finds a row (committed, or committed while it waited) means it was
    switched before.
    """
    if not await _ensure_row(db, installed.id):
        await db.rollback()
        logger.info(
            "Extension %s was switched before; HEGEMONY_EXTENSIONS_ENABLE leaves it as it is",
            installed.id,
        )
        return
    try:
        switched = await set_enabled(
            db, installed, True, updated_by=EXTENSIONS_ENABLE_ACTOR, settings=settings
        )
    except ExtensionHookError as exc:
        # Drops the switch row this first enable created, so the next start
        # tries again.
        await db.rollback()
        logger.error("HEGEMONY_EXTENSIONS_ENABLE: extension %s stays off: %s", installed.id, exc)
        return
    if switched is None:  # pragma: no cover - the row this call inserted is off
        await db.rollback()
        return
    previous, row = switched
    actor = system_audit_context("extensions-enable")
    async with bind_audit_context(actor):
        await emit_audit_log(
            db=db,
            event_type="entity.updated",
            action="update",
            outcome="success",
            resource_type=AuditResourceType.PLATFORM_EXTENSION,
            resource_id=installed.id,
            resource_name=installed.extension.name,
            actor_sub=actor.actor_sub,
            actor_username=actor.actor_username,
            before_state={"enabled": previous.enabled},
            after_state={"enabled": row.enabled},
            extra_details={
                "distribution": installed.distribution,
                "version": installed.version,
                "setting": EXTENSIONS_ENABLE_ACTOR,
            },
        )
    await db.commit()
    logger.info("Extension %s switched on by HEGEMONY_EXTENSIONS_ENABLE", installed.id)


async def enable_listed_extensions(settings: Any) -> None:
    """At API start, switch on the extensions ``HEGEMONY_EXTENSIONS_ENABLE`` names.

    Only one never switched before: once a platform admin (or an earlier
    start) has switched it, its stored switch wins, so one an admin turned
    off stays off across restarts. Each is switched on as the Settings switch
    does it (:func:`set_enabled`: its ``on_enable`` hook first, then an audit
    entry), with the setting as the actor. One whose hook fails stays off and
    is logged; the next start tries again. Run before :func:`start_extensions`,
    which then runs its ``startup``. Never raises.
    """
    for extension_id in listed_extension_ids(settings.extensions_enable):
        installed = get_extension(extension_id)
        if installed is None:
            refused = next((r for r in refused_extensions() if r.id == extension_id), None)
            if refused is not None:
                logger.warning(
                    "HEGEMONY_EXTENSIONS_ENABLE names the extension %s, which is refused: %s",
                    extension_id,
                    refused.reason,
                )
            else:
                logger.warning(
                    "HEGEMONY_EXTENSIONS_ENABLE names %s, which is not an installed extension",
                    extension_id,
                )
            continue
        try:
            async with async_session_factory() as db:
                await _enable_if_never_switched(db, installed, settings)
        except Exception:
            logger.exception(
                "HEGEMONY_EXTENSIONS_ENABLE: could not switch on extension %s", extension_id
            )


async def start_extensions(settings: Any) -> None:
    """At API start, run ``startup`` for every enabled extension; never raises.

    A database that cannot be read yet (a migration not applied) starts
    nothing, so the platform still starts; :func:`reconcile_loop` starts the
    enabled ones once it can read their switches.
    """
    await reconcile_extensions(settings)
    if _started:
        logger.info("Extensions started: %s", ", ".join(sorted(_started)))


async def stop_extensions(settings: Any) -> None:
    """At API shutdown, run ``shutdown`` for every started extension; never raises."""
    for extension_id in sorted(_started):
        installed = get_extension(extension_id)
        if installed is None:
            _started.discard(extension_id)
            continue
        async with _lock_for(extension_id):
            await _stop(installed, settings)
    _applied.clear()


class _SwitchListener:
    """A PostgreSQL connection LISTENing on :data:`SWITCH_CHANNEL`, kept open.

    Each notification sets ``wake``. Not on PostgreSQL, or while the
    connection cannot be opened, there is none, and the loop's polling
    stands in for it.
    """

    def __init__(self, database_url: str, wake: asyncio.Event) -> None:
        self._database_url = database_url
        self._wake = wake
        self._engine: AsyncEngine | None = None
        self._connection: AsyncConnection | None = None
        self._driver: Any = None
        self._failing = False

    def _notified(self, *_args: Any) -> None:
        self._wake.set()

    async def ensure(self) -> None:
        """Open the connection when there is none or it was lost; never raises."""
        if make_url(self._database_url).get_backend_name() != "postgresql":
            return
        if self._driver is not None and not self._driver.is_closed():
            return
        await self.close()
        try:
            self._engine = create_async_engine(self._database_url, poolclass=pool.NullPool)
            self._connection = await self._engine.connect()
            raw = await self._connection.get_raw_connection()
            driver = raw.driver_connection
            if driver is None:  # pragma: no cover - asyncpg always has one
                raise RuntimeError("the connection has no asyncpg connection")
            await driver.add_listener(SWITCH_CHANNEL, self._notified)
            self._driver = driver
        except Exception:
            if not self._failing:
                logger.warning(
                    "Could not listen for extension switches; polling only", exc_info=True
                )
            self._failing = True
            await self.close()
            return
        if self._failing:
            logger.info("Listening for extension switches again")
        self._failing = False
        # Whatever was notified while there was no connection.
        self._wake.set()

    async def close(self) -> None:
        """Close the connection, if open; never raises."""
        connection, engine = self._connection, self._engine
        self._connection = self._engine = self._driver = None
        try:
            if connection is not None:
                await connection.close()
        except Exception:
            logger.debug("Closing the switch listener failed", exc_info=True)
        if engine is not None:
            await engine.dispose()


async def reconcile_loop(settings: Any) -> None:
    """Keep this process in line with the stored switches until cancelled.

    Runs :func:`reconcile_extensions` every
    ``settings.extension_reconcile_seconds``, and at once when a switch
    notifies :data:`SWITCH_CHANNEL` (PostgreSQL).
    """
    wake = asyncio.Event()
    listener = _SwitchListener(settings.database_url, wake)
    try:
        while True:
            await listener.ensure()
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=settings.extension_reconcile_seconds)
            # Cleared first: a switch committed during the pass wakes the next.
            wake.clear()
            await reconcile_extensions(settings)
    finally:
        await listener.close()


def started_extension_ids() -> set[str]:
    """Ids of the extensions started in this process (for tests and diagnostics)."""
    return set(_started)


def reset_started_for_tests() -> None:
    """Forget which extensions this process started and which switches it saw."""
    _started.clear()
    _applied.clear()
    _locks.clear()


def _lifespan_is_empty(lifespan: Any, default_type: type, depth: int = 0) -> bool:
    """Whether a router lifespan runs no code of its own.

    ``include_router()`` wraps the parent's and the child's lifespans in a
    ``merged_lifespan`` closure even when both are FastAPI's empty default,
    so a router composed of plain routers carries a wrapper. The wrapper is
    empty when every lifespan it closes over is; anything this cannot see
    through counts as a real one.
    """
    if isinstance(lifespan, default_type):
        return True
    wrapped = getattr(lifespan, "__wrapped__", None)
    if depth > 64 or not getattr(wrapped, "__qualname__", "").endswith(
        "_merge_lifespan_context.<locals>.merged_lifespan"
    ):
        return False
    inner = [cell.cell_contents for cell in (getattr(wrapped, "__closure__", None) or ())]
    return bool(inner) and all(
        _lifespan_is_empty(context, default_type, depth + 1) for context in inner
    )


def _route_problem(extension: Any, routers: list[Any]) -> str | None:
    """Why an extension's routes cannot be mounted, or None.

    ``routers()`` must return FastAPI ``APIRouter`` objects holding HTTP
    routes only, with no lifespan of their own, no path converter that spans
    segments, and no path outside the extension's own organization prefixes
    that can resolve under an organization-scoped prefix. Every route must be governed by one of the extension's own
    permission actions (never a platform rule that happens to match its
    path), and every mutating route needs an audit decision, as the
    platform's own do.
    """
    from fastapi import APIRouter
    from fastapi.routing import APIRoute
    from starlette.convertors import (
        FloatConvertor,
        IntegerConvertor,
        StringConvertor,
        UUIDConvertor,
    )

    from ..audit_coverage import MUTATING_METHODS, get_route_policy
    from ..auth.permissions import lookup_permission, may_be_org_scoped

    segment_convertors = (StringConvertor, IntegerConvertor, FloatConvertor, UUIDConvertor)
    # What a router without a lifespan of its own carries.
    default_lifespan = type(APIRouter().lifespan_context)
    for router in routers:
        if not isinstance(router, APIRouter):
            return f"its routers() returned {type(router).__name__}, not an APIRouter"
        # include_router() merges these into the application's own lifespan,
        # where they would run whether or not the extension is enabled.
        if (
            not _lifespan_is_empty(router.lifespan_context, default_lifespan)
            or router.on_startup
            or router.on_shutdown
        ):
            return (
                "a router of it has its own lifespan or startup/shutdown handlers; "
                "use the extension's startup and shutdown hooks"
            )
        for route in router.routes:
            if not isinstance(route, APIRoute):
                return f"its route {getattr(route, 'path', '?')} is not an HTTP route"
            if not all(isinstance(c, segment_convertors) for c in route.param_convertors.values()):
                return (
                    f"its route {route.path} uses a path converter the permission check "
                    "cannot follow"
                )
            own_prefix = any(
                route.path == prefix or route.path.startswith(prefix + "/")
                for prefix in extension.org_prefixes
            )
            if not own_prefix and may_be_org_scoped(route.path):
                return f"its route {route.path} can resolve under an organization-scoped prefix"
            for method in sorted(route.methods):
                rule = lookup_permission(method, route.path)
                if rule is None or rule.action not in extension.actions:
                    return f"its route {method} {route.path} has no permission action of its own"
                if method in MUTATING_METHODS and get_route_policy(method, route.path) is None:
                    return f"its route {method} {route.path} has no audit decision"
    return None


def mount_extensions(app: Any) -> list[str]:
    """Include every installed extension's routers, each behind its switch.

    Called once, after the platform's own routers. Building the permission
    and audit registries first is what refuses an extension whose
    declarations do not fit, so nothing of a refused extension is mounted.
    An extension whose routes fail the checks of :func:`_route_problem` is
    refused here. Returns the ids of the extensions mounted.
    """
    from packages.core.extensions import refuse_extension

    from ..audit_coverage import get_all_route_policies
    from ..auth import permissions  # noqa: F401  (the RBAC registry merges at import)

    get_all_route_policies()
    mounted: list[str] = []
    for installed in installed_extensions():
        extension = installed.extension
        routers: list[Any] = []
        if extension.routers is not None:
            try:
                routers = list(extension.routers())
            except Exception as exc:
                logger.exception("Extension %s: routers() failed", extension.id)
                refuse_extension(extension.id, f"its routers() failed: {type(exc).__name__}: {exc}")
                continue
        problem = _route_problem(extension, routers)
        if problem is not None:
            refuse_extension(extension.id, problem)
            continue
        gate = Depends(require_extension_enabled(extension.id))
        try:
            for router in routers:
                app.include_router(router, dependencies=[gate])
        except Exception as exc:
            # Routes included before the failure stay mounted behind the
            # gate, which answers 404 for a refused extension.
            logger.exception("Extension %s: mounting its routers failed", extension.id)
            refuse_extension(
                extension.id, f"mounting its routers failed: {type(exc).__name__}: {exc}"
            )
            continue
        mounted.append(extension.id)
    if mounted:
        logger.info("Extensions mounted: %s", ", ".join(mounted))
    return mounted
