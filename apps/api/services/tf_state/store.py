# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Managed Terraform/OpenTofu state: read, write, lock, unlock, history.

Implements the server side of the tools' ``http`` backend:

- a read returns the latest state, or nothing when none is stored yet;
- a write stores a new version. When the state is locked, the write must
  carry the lock's ID; writes under one lock (an apply persists the state
  every few seconds) update one version instead of adding one each, until
  the lock is released: a lock taken again later, even with the same ID,
  starts a new version;
- a lock records the tool's lock document. A second holder gets the current
  holder's document back, its ``Info`` naming the run step or user that holds
  it (the tools print it and retry with ``-lock-timeout``);
  the same ID locking again succeeds, because the tools retry on 5xx;
- an unlock with the full lock document releases it. An empty or ID-only body
  is a *force* unlock (``tofu force-unlock`` / ``terraform force-unlock``) and
  needs the unlock permission.

A lock held by a run is also released when the run ends, and a lock whose run
already ended is taken over on the next lock attempt, so a container that died
mid-apply never leaves a state stuck.

A run can also *hold* a state from its plan until its apply (a ``tf.plan``
step's "Hold the state until apply", see ``lock_state``). Meanwhile only that
run's steps may lock or write the state: everyone else is answered as by a
lock, with a lock document naming the run. The hold ends when the run's apply
releases its lock, when its plan fails or has nothing to apply
(``release_run_hold``), when the run ends, or on a force unlock.

Every query filters on the caller's organization explicitly: state holds
secrets, so the shared-organization read fallback must never apply here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from packages.core.settings import get_settings

from ...models import Run, TfState, TfStateVersion
from ..run_tokens import live_token_ids, parse_run_step_ref, run_step_ref
from ..statuses import TERMINAL_RUN_STATUSES
from . import events
from .crypto import KeyWrapper, StateCryptoError, associated_data, open_sealed, seal, sha256_hex

logger = logging.getLogger(__name__)

STATE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_LOCK_ID = 255
_LOCK_INFO_KEYS = ("ID", "Operation", "Info", "Who", "Version", "Created", "Path")
#: The largest lock document accepted (the tools send a few hundred bytes).
MAX_LOCK_INFO_BYTES = 16 * 1024
# What the tools read ``Created`` back as (Go's time.Time, RFC 3339).
_RFC3339_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
#: The ``Operation`` of the lock both tools take for an apply (plan: ``OperationTypePlan``).
APPLY_OPERATION = "OperationTypeApply"
#: The ``Operation`` of the lock document that stands for a run's hold.
HOLD_OPERATION = "HegemonyHold"


class TfStateError(Exception):
    """A state operation the caller must be told about, with its HTTP status."""

    def __init__(self, status_code: int, detail: str, *, lock_info: dict[str, Any] | None = None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.lock_info = lock_info


class KeyResolver:
    """Finds key wrappers: the one new versions use, and the one an old version names."""

    async def for_new_version(self, org_id: UUID) -> KeyWrapper:  # pragma: no cover - interface
        """The wrapper new versions of ``org_id``'s states are sealed with."""
        raise NotImplementedError

    async def for_key_ref(self, org_id: UUID, key_ref: str) -> KeyWrapper:  # pragma: no cover
        """The wrapper that can open a version sealed under ``key_ref``."""
        raise NotImplementedError


@dataclass(frozen=True)
class StateActor:
    """Who is acting: ``ref`` is recorded on rows (``run:<id>/<step>``, ``pat:<id>``, a username).

    A run step also carries the run token it acts with (``token_id``): a lock is
    that token's, not the step's, so another attempt of the same step does not
    hold it. ``hold_until_apply``: a lock the token takes also holds the state
    for its run until the run applies.
    """

    ref: str
    run_id: UUID | None = None
    step_id: str | None = None
    token_id: UUID | None = None
    hold_until_apply: bool = False


def holds_lock(state: TfState, actor: StateActor) -> bool:
    """Whether ``actor`` holds the state's current lock (the same user, or the same run token).

    A lock ID proves nothing on its own: lock conflicts and the state list show it.
    """
    return (
        state.lock_id is not None
        and state.locked_by == actor.ref
        and state.locked_by_token_id == actor.token_id
    )


@dataclass(frozen=True)
class StateDocumentMeta:
    """What a state document says about itself."""

    serial: int | None
    lineage: str | None
    client_encrypted: bool


@dataclass(frozen=True)
class StateLimits:
    """Size and history limits from the settings."""

    max_bytes: int
    keep_versions: int


def validate_name(name: str) -> str:
    """Return ``name``, or raise 400 when it is not a valid state name."""
    if not STATE_NAME_RE.match(name):
        raise TfStateError(
            400,
            "State names are 1-128 letters, digits, '.', '_' or '-', starting with a letter "
            "or digit",
        )
    return name


def state_scope(name: str) -> str:
    """The run token scope for one managed state (``tf_state:<name>``)."""
    return f"tf_state:{name}"


#: The keys a state document is recognised by.
_DOCUMENT_KEYS = frozenset({"version", "serial", "lineage", "encrypted_data", "encryption_version"})


def _document_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Keep only the keys the checks read, in every object of the document.

    A nested object (a resource, an output) is dropped as soon as it is parsed,
    so a parse needs about the body's size in memory instead of several times it.
    """
    return {key: value for key, value in pairs if key in _DOCUMENT_KEYS}


def parse_state_document(body: bytes) -> StateDocumentMeta:
    """What a stored state says about itself, or 400 when it is not a state.

    OpenTofu's client-side encryption sends an envelope (``encrypted_data``,
    ``encryption_version``) with no readable serial or lineage; it is stored
    as-is and marked client-encrypted.
    """
    try:
        document = json.loads(body, object_pairs_hook=_document_keys)
    except (UnicodeDecodeError, ValueError) as exc:
        raise TfStateError(400, "The body is not a JSON state document") from exc
    if not isinstance(document, dict):
        raise TfStateError(400, "The body is not a JSON state document")
    if "encrypted_data" in document and "encryption_version" in document:
        return StateDocumentMeta(serial=None, lineage=None, client_encrypted=True)
    serial = document.get("serial")
    lineage = document.get("lineage")
    if (
        not isinstance(document.get("version"), int)
        or not isinstance(serial, int)
        or isinstance(serial, bool)
        or serial < 0
        or not isinstance(lineage, str)
        or not lineage
        or len(lineage) > 64
    ):
        raise TfStateError(400, "The body is not a Terraform/OpenTofu state document")
    return StateDocumentMeta(serial=serial, lineage=lineage, client_encrypted=False)


def parse_lock_info(body: bytes, *, required: bool) -> dict[str, Any] | None:
    """The tool's lock document; None for an empty body when not ``required``.

    Every field is a string, as the tools send it: the document is answered
    to other lockers, who read ``Created`` as a time, and shown in the state
    list. A ``Created`` that is not an RFC 3339 time is left out.
    """
    if len(body) > MAX_LOCK_INFO_BYTES:
        raise TfStateError(413, f"The lock info is larger than {MAX_LOCK_INFO_BYTES} bytes")
    if not body.strip():
        if required:
            raise TfStateError(400, "A lock request needs the lock info document")
        return None
    try:
        info = json.loads(body)
    except (UnicodeDecodeError, ValueError) as exc:
        raise TfStateError(400, "The lock info is not JSON") from exc
    if not isinstance(info, dict):
        raise TfStateError(400, "The lock info is not a JSON object")
    lock_id = info.get("ID")
    if not isinstance(lock_id, str) or not lock_id or len(lock_id) > _MAX_LOCK_ID:
        raise TfStateError(400, "The lock info needs an ID of 1-255 characters")
    kept = {key: info[key] for key in _LOCK_INFO_KEYS if key in info}
    for key, value in kept.items():
        if not isinstance(value, str):
            raise TfStateError(400, f"The lock info's {key} is not a string")
    created = kept.get("Created")
    if created is not None and not _is_rfc3339(created):
        del kept["Created"]
    return kept


def _is_rfc3339(value: str) -> bool:
    if not _RFC3339_RE.match(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def holder_lock_info(state: TfState) -> dict[str, Any]:
    """The lock document a conflict answers with: the holder's, naming who holds it.

    The tools print this document when they cannot lock or write. The holder's
    own ``Who`` is a user and host (``root@<container id>`` for a run step), so
    ``Info`` gets the platform's holder (the run and step, or the user) and
    since when, ahead of any ``Info`` of its own. The stored document is not
    changed.
    """
    info = dict(state.lock_info or {})
    if state.lock_id is not None:
        info["ID"] = state.lock_id
    run_step = parse_run_step_ref(state.locked_by)
    if run_step is not None:
        holder = f"run {run_step[0]} step {run_step[1]}"
    else:
        holder = state.locked_by or "an unknown holder"
    held = f"Locked in Hegemony by {holder}"
    if state.locked_at is not None:
        locked_at = state.locked_at
        locked_at = locked_at.replace(tzinfo=UTC) if locked_at.tzinfo is None else locked_at
        held += f" since {locked_at.astimezone(UTC):%Y-%m-%d %H:%M:%S} UTC"
    own = info.get("Info")
    info["Info"] = f"{held}; {own}" if isinstance(own, str) and own else held
    return info


def hold_id(state: TfState) -> str | None:
    """The lock ID a run's hold is shown and force-unlocked by; None when not held."""
    return f"hold-{state.held_by_run_id}" if state.held_by_run_id is not None else None


def held_for_another(state: TfState, actor: StateActor) -> bool:
    """Whether a run holds the state and ``actor`` is not one of that run's steps."""
    return state.held_by_run_id is not None and state.held_by_run_id != actor.run_id


def hold_lock_info(state: TfState) -> dict[str, Any]:
    """The lock document a run's hold is answered with, like a lock's.

    The tools print it when they cannot lock or write, and retry with
    ``-lock-timeout`` as for any lock: ``ID`` is not empty, and ``Created`` is
    an RFC 3339 time.
    """
    held = f"Held in Hegemony for run {state.held_by_run_id}"
    if state.held_by_step_id:
        held += f" (plan step {state.held_by_step_id})"
    info: dict[str, Any] = {
        "ID": hold_id(state),
        "Operation": HOLD_OPERATION,
        "Who": "hegemony",
        "Version": "",
        "Path": "",
    }
    if state.held_at is not None:
        held_at = _as_utc(state.held_at).astimezone(UTC)
        held += f" since {held_at:%Y-%m-%d %H:%M:%S} UTC"
        info["Created"] = held_at.isoformat().replace("+00:00", "Z")
    info["Info"] = held + ", until that run applies or ends"
    return info


def _is_apply(info: dict[str, Any] | None) -> bool:
    return isinstance(info, dict) and info.get("Operation") == APPLY_OPERATION


def _take_hold(state: TfState, actor: StateActor) -> None:
    state.held_by_run_id = actor.run_id
    state.held_by_step_id = actor.step_id
    state.held_at = datetime.now(UTC)
    logger.info(
        "Managed state %r: held for run %s (step %s) until it applies",
        state.name,
        actor.run_id,
        actor.step_id,
        extra={"tf_state": state.name, "run_id": str(actor.run_id), "step_id": actor.step_id},
    )


def _clear_hold(state: TfState, reason: str) -> None:
    if state.held_by_run_id is not None or state.held_at is not None:
        logger.info(
            "Managed state %r: hold of run %s released (%s)",
            state.name,
            state.held_by_run_id,
            reason,
            extra={
                "tf_state": state.name,
                "run_id": str(state.held_by_run_id) if state.held_by_run_id else None,
                "reason": reason,
            },
        )
    state.held_by_run_id = None
    state.held_by_step_id = None
    state.held_at = None


def is_force_unlock(info: dict[str, Any] | None) -> bool:
    """An unlock with no body, or with only an ID, comes from ``force-unlock``."""
    return info is None or set(info) <= {"ID"}


async def get_state(db: AsyncSession, org_id: UUID, name: str) -> TfState | None:
    """The organization's state called ``name``, if any."""
    result = await db.execute(select(TfState).where(TfState.org_id == org_id, TfState.name == name))
    return result.scalar_one_or_none()


async def get_version(
    db: AsyncSession, state: TfState, version: int, *, with_content: bool = True
) -> TfStateVersion | None:
    """One stored version of ``state``, if kept.

    Without ``with_content`` the encrypted blob and its wrapped key are not
    loaded (they can be tens of MiB); the row can still be given new ones.
    """
    stmt = select(TfStateVersion).where(
        TfStateVersion.state_id == state.id, TfStateVersion.version == version
    )
    if not with_content:
        stmt = stmt.options(defer(TfStateVersion.content), defer(TfStateVersion.wrapped_key))
    return (await db.execute(stmt)).scalar_one_or_none()


async def read_version_content(
    state: TfState, version: TfStateVersion, keys: KeyResolver, limits: StateLimits
) -> bytes:
    """Decrypt one stored version; 500 when it cannot be opened."""
    wrapper = await keys.for_key_ref(state.org_id, version.key_ref)
    try:
        return await open_sealed(
            version.content,
            version.wrapped_key,
            wrapper,
            aad=associated_data(state.org_id, state.id),
            max_bytes=limits.max_bytes,
        )
    except StateCryptoError as exc:
        raise TfStateError(
            500, f"Stored state version {version.version} cannot be read: {exc}"
        ) from exc


async def read_latest(
    db: AsyncSession, org_id: UUID, name: str, keys: KeyResolver, limits: StateLimits
) -> bytes | None:
    """The latest state document, or None when none is stored."""
    state = await get_state(db, org_id, name)
    if state is None or state.latest_version == 0:
        return None
    version = await get_version(db, state, state.latest_version)
    if version is None:
        return None
    return await read_version_content(state, version, keys, limits)


async def _load_for_update(db: AsyncSession, org_id: UUID, name: str, actor: StateActor) -> TfState:
    """The state row, locked for this transaction; created when it does not exist yet."""
    stmt = select(TfState).where(TfState.org_id == org_id, TfState.name == name).with_for_update()
    state = (await db.execute(stmt)).scalar_one_or_none()
    if state is not None:
        return state
    try:
        async with db.begin_nested():
            state = TfState(org_id=org_id, name=name, created_by=actor.ref)
            db.add(state)
    except IntegrityError:
        # A concurrent first write or lock created it; use theirs.
        state = (await db.execute(stmt)).scalar_one()
    return state


async def write_state(
    db: AsyncSession,
    org_id: UUID,
    name: str,
    body: bytes,
    *,
    lock_id: str | None,
    actor: StateActor,
    keys: KeyResolver,
    limits: StateLimits,
    source: str = "run",
    new_state: bool = False,
) -> TfStateVersion | None:
    """Store ``body`` as the state's newest version; None when it equals the latest.

    ``new_state``: only as a state's first version (an import), 409 when the
    state already has one. Checked under the row lock, so two imports of one
    name never both succeed. The caller commits.
    """
    validate_name(name)
    if len(body) > limits.max_bytes:
        raise TfStateError(413, f"The state is larger than the {limits.max_bytes}-byte limit")
    # Parsing a large state takes long enough to stall every other request.
    meta = await asyncio.to_thread(parse_state_document, body)
    state = await _load_for_update(db, org_id, name, actor)
    await _release_if_holder_ended(db, state)

    if new_state and state.latest_version:
        raise TfStateError(409, f"A state called {name!r} already exists")
    if held_for_another(state, actor):
        raise TfStateError(
            423,
            "The state is held for another run until it applies",
            lock_info=hold_lock_info(state),
        )
    if state.lock_id is not None:
        if lock_id is not None and lock_id != state.lock_id:
            raise TfStateError(
                409,
                "The lock ID does not match the current lock",
                lock_info=holder_lock_info(state),
            )
        # Only the holder writes. The holder may leave the ID out: that is a save
        # outside the locked operation, such as the tf.apply step pushing a state
        # the tool failed to save (`state push -lock=false`) while its own
        # unlock failed as well. It becomes a version of its own.
        if not holds_lock(state, actor):
            raise TfStateError(
                423, "The state is locked by someone else", lock_info=holder_lock_info(state)
            )
    if state.lock_id is None and lock_id is not None:
        raise TfStateError(409, "The state is not locked; the lock was released or taken over")
    if not meta.client_encrypted and not state.client_encrypted:
        if state.lineage and meta.lineage != state.lineage:
            raise TfStateError(
                409, "The state has a different lineage; it belongs to another configuration"
            )
        if state.serial is not None and meta.serial is not None and meta.serial < state.serial:
            raise TfStateError(
                409, f"Stale state: serial {meta.serial} is older than the stored {state.serial}"
            )

    latest = (
        await get_version(db, state, state.latest_version, with_content=False)
        if state.latest_version
        else None
    )
    digest = await asyncio.to_thread(sha256_hex, body)
    coalesce = latest is not None and _written_under_current_lock(latest, state, lock_id)
    if latest is not None and not coalesce and latest.sha256 == digest:
        return None

    sealed = await seal(
        body, await keys.for_new_version(org_id), aad=associated_data(org_id, state.id)
    )
    now = datetime.now(UTC)
    if coalesce and latest is not None:
        version = latest
        version.updated_at = now
    else:
        version = TfStateVersion(
            state_id=state.id,
            version=state.latest_version + 1,
            lock_id=lock_id,
            source=source,
            created_by=actor.ref,
            run_id=actor.run_id,
            step_id=actor.step_id,
            created_at=now,
        )
        db.add(version)
        state.latest_version = version.version
    version.serial = meta.serial
    version.lineage = meta.lineage
    version.sha256 = sealed.sha256
    version.size_bytes = sealed.size_bytes
    version.content = sealed.content
    version.wrapped_key = sealed.wrapped_key
    version.key_ref = sealed.key_ref

    state.serial = meta.serial
    state.lineage = meta.lineage or (None if meta.client_encrypted else state.lineage)
    state.client_encrypted = meta.client_encrypted
    state.updated_by = actor.ref
    state.updated_at = now
    await db.flush()
    await _prune_versions(db, state, limits.keep_versions)
    return version


def _written_under_current_lock(
    latest: TfStateVersion, state: TfState, lock_id: str | None
) -> bool:
    """Whether ``latest`` was written under the lock ``lock_id`` names, in its current session.

    The ID alone is not enough: it is no secret, and a lock taken again later
    with an earlier ID must not rewrite the version that earlier lock produced.
    """
    return (
        lock_id is not None
        and latest.lock_id == lock_id == state.lock_id
        and state.locked_at is not None
        and _as_utc(latest.created_at) >= _as_utc(state.locked_at)
    )


def _as_utc(value: datetime) -> datetime:
    """``value`` as an aware UTC datetime (SQLite returns naive ones)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Locked:
    """What a lock request did: ``taken`` is a new lock (a holder's retry is not one).

    ``hold_taken``: the run's hold started with it. ``refused_before``: how
    many refusals of this caller were counted since its last recorded one.
    """

    state: TfState
    taken: bool = False
    hold_taken: bool = False
    refused_before: int = 0


async def lock_state(
    db: AsyncSession, org_id: UUID, name: str, info: dict[str, Any], *, actor: StateActor
) -> Locked:
    """Take the lock, or raise 423 with the holder's lock document. The caller commits.

    A run token asking for a hold (``hold_until_apply``) also holds the state
    for its run, with the lock in the same transaction, so nothing can come in
    between its plan and the hold. A lock taken is recorded in the state's
    activity; the caller audits it.
    """
    validate_name(name)
    state = await _load_for_update(db, org_id, name, actor)
    await _release_if_holder_ended(db, state)
    if held_for_another(state, actor):
        raise TfStateError(
            423,
            "The state is held for another run until it applies",
            lock_info=hold_lock_info(state),
        )
    # Taking a lock again with its own ID is a client retry: answered as taken,
    # but only for the holder.
    if state.lock_id is not None and (state.lock_id != info["ID"] or not holds_lock(state, actor)):
        raise TfStateError(423, "The state is locked", lock_info=holder_lock_info(state))
    taken = state.lock_id is None
    if taken:
        state.lock_id = info["ID"]
        state.lock_info = info
        state.locked_at = datetime.now(UTC)
        state.locked_by = actor.ref
        state.locked_by_run_id = actor.run_id
        state.locked_by_token_id = actor.token_id
    hold_taken = False
    if actor.hold_until_apply and actor.run_id is not None and state.held_by_run_id is None:
        _take_hold(state, actor)
        hold_taken = True
    refused_before = 0
    if taken or hold_taken:
        refused_before = events.take_refusals(
            events.refusal_key(org_id, name, actor.ref, events.LOCK)
        )
        await events.record(
            db,
            state,
            kind=events.LOCKED,
            operation=events.LOCK if taken else events.HOLD,
            actor=actor.ref,
            run_id=actor.run_id,
            step_id=actor.step_id,
            tool_operation=_text(info.get("Operation")),
            lock_id=info["ID"],
            details={"hold_taken": hold_taken, "refused_before": refused_before},
            notify_runs=[actor.run_id],
        )
    return Locked(state, taken, hold_taken, refused_before)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


@dataclass(frozen=True)
class Unlocked:
    """What an unlock did: the state, the released lock document, and whether it was forced.

    ``released_hold``: the lock document of a run's hold this unlock ended.
    """

    state: TfState | None
    released: dict[str, Any] | None = None
    forced: bool = False
    released_hold: dict[str, Any] | None = None


async def unlock_state(
    db: AsyncSession,
    org_id: UUID,
    name: str,
    info: dict[str, Any] | None,
    *,
    actor: StateActor,
    may_force: bool,
) -> Unlocked:
    """Release the lock. The caller commits and audits a forced unlock.

    An unlock is forced when it comes from ``force-unlock`` (no body, or only
    an ID) or from anyone but the holder: a lock ID is no secret (lock
    conflicts and the state list show it), so knowing it proves nothing. A
    supplied ID must still name the current lock, force or not, so an unlock
    meant for a stale lock never frees the lock that replaced it; only no body
    at all (the management force-unlock) releases whatever is held.

    A run's hold ends with the unlock of that run's apply. Otherwise only a
    force unlock ends it: one naming the hold's ID (``hold-<run id>``), or one
    with no body, which releases the lock and the hold.
    """
    validate_name(name)
    state = (
        await db.execute(
            select(TfState)
            .where(TfState.org_id == org_id, TfState.name == name)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if state is not None:
        # A dead run step's lock is gone already: releasing it forces nothing.
        await _release_if_holder_ended(db, state)
    if state is None:
        return Unlocked(state)
    hold = hold_lock_info(state) if state.held_by_run_id is not None else None
    names_hold = hold is not None and info is not None and info.get("ID") == hold["ID"]
    if names_hold or (hold is not None and info is None and state.lock_id is None):
        if not may_force:
            raise TfStateError(
                403, "Releasing a run's hold needs the permission to unlock states", lock_info=hold
            )
        held_by_run_id = state.held_by_run_id
        _clear_hold(state, "force unlock")
        await events.record(
            db,
            state,
            kind=events.UNLOCKED,
            operation=events.HOLD,
            actor=actor.ref,
            run_id=actor.run_id,
            step_id=actor.step_id,
            lock_id=hold["ID"] if hold is not None else hold_id(state),
            forced=True,
            holder=f"run:{held_by_run_id}",
            holder_run_id=held_by_run_id,
            notify_runs=[held_by_run_id, actor.run_id],
        )
        return Unlocked(state, forced=True, released_hold=hold)
    if state.lock_id is None:
        return Unlocked(state)
    if info is not None and info.get("ID") != state.lock_id:
        raise TfStateError(
            409, "The lock ID does not match the current lock", lock_info=holder_lock_info(state)
        )
    forced = is_force_unlock(info) or not holds_lock(state, actor)
    if forced and not may_force:
        raise TfStateError(
            403,
            "Releasing another holder's lock needs the permission to unlock states",
            lock_info=holder_lock_info(state),
        )
    released = state.lock_info
    applied = hold is not None and _is_apply(released) and state.held_by_run_id == actor.run_id
    holder, holder_run_id, held_by_run_id = (
        state.locked_by,
        state.locked_by_run_id,
        state.held_by_run_id,
    )
    _clear_lock(state)
    ends_hold = hold is not None and (applied or (forced and info is None))
    # The plan's own lock ends here, but its run keeps the state held until
    # it applies: the run's events say so, so a reader does not take the
    # unlock for the end of the hold.
    keeps_hold = (
        hold is not None
        and not ends_hold
        and actor.run_id is not None
        and held_by_run_id == actor.run_id
    )
    await events.record(
        db,
        state,
        kind=events.UNLOCKED,
        operation=events.LOCK,
        actor=actor.ref,
        run_id=actor.run_id,
        step_id=actor.step_id,
        tool_operation=_text((released or {}).get("Operation")),
        lock_id=(released or {}).get("ID"),
        forced=forced,
        holder=holder if forced else None,
        holder_run_id=holder_run_id if forced else None,
        details={"ends_hold": ends_hold, "applied": applied, "keeps_hold": keeps_hold},
        notify_runs=[actor.run_id, holder_run_id],
    )
    if ends_hold:
        _clear_hold(state, "the run applied" if applied else "force unlock")
        if forced and not applied:
            await events.record(
                db,
                state,
                kind=events.UNLOCKED,
                operation=events.HOLD,
                actor=actor.ref,
                run_id=actor.run_id,
                step_id=actor.step_id,
                lock_id=hold["ID"] if hold else None,
                forced=True,
                holder_run_id=held_by_run_id,
                notify_runs=[held_by_run_id, actor.run_id],
            )
        return Unlocked(state, released, forced, released_hold=hold)
    return Unlocked(state, released, forced)


def _clear_lock(state: TfState) -> None:
    state.lock_id = None
    state.lock_info = None
    state.locked_at = None
    state.locked_by = None
    state.locked_by_run_id = None
    state.locked_by_token_id = None


async def ended_run_step_locks(db: AsyncSession, states: Iterable[TfState]) -> set[UUID]:
    """The ids of those ``states`` locked by a run step whose token is no longer live.

    Such a lock no longer holds anything back: the next lock or write takes it
    over (see ``run_tokens.run_token_refusal`` and ``run_tokens.grace``). A
    person's lock always holds, until they or an admin release it.
    """
    held = {
        state.id: state.locked_by_token_id
        for state in states
        if state.lock_id is not None and parse_run_step_ref(state.locked_by) is not None
    }
    if not held:
        return set()
    live = await live_token_ids(
        db,
        {token_id for token_id in held.values() if token_id is not None},
        grace_seconds=get_settings().run_token_end_grace_seconds,
    )
    return {state_id for state_id, token_id in held.items() if token_id not in live}


async def ended_holds(db: AsyncSession, states: Iterable[TfState]) -> set[UUID]:
    """The ids of those ``states`` held for a run that has ended (or is gone).

    Such a hold holds nothing back any more: the next lock, write or unlock
    drops it. A run's end also releases its holds right away
    (``release_run_holds``); this covers an end that was never recorded.
    """
    held: dict[UUID, UUID] = {}
    ended: set[UUID] = set()
    for state in states:
        if state.held_by_run_id is not None:
            held[state.id] = state.held_by_run_id
        elif state.held_at is not None:
            # Its run was deleted, which cleared the run id.
            ended.add(state.id)
    if held:
        rows = await db.execute(select(Run.id, Run.status).where(Run.id.in_(set(held.values()))))
        statuses = dict(rows.tuples().all())
        ended |= {
            state_id
            for state_id, run_id in held.items()
            if run_id not in statuses or statuses[run_id] in TERMINAL_RUN_STATUSES
        }
    return ended


async def _release_if_holder_ended(db: AsyncSession, state: TfState) -> None:
    """Drop a run step's lock once the token that took it is no longer live.

    The step's own end releases its locks; this covers a worker that died
    before it could report that, a run whose end was never recorded, and a
    run that was deleted. A hold whose run has ended goes too.
    """
    if state.id in await ended_holds(db, [state]):
        held_by_run_id, held_by_step_id = state.held_by_run_id, state.held_by_step_id
        _clear_hold(state, "the run ended")
        await events.record(
            db,
            state,
            kind=events.RELEASED,
            operation=events.HOLD,
            lock_id=f"hold-{held_by_run_id}",
            reason="the run ended",
            holder=f"run:{held_by_run_id}/{held_by_step_id}"
            if held_by_step_id
            else f"run:{held_by_run_id}",
            holder_run_id=held_by_run_id,
            notify_runs=[held_by_run_id],
        )
    if state.id in await ended_run_step_locks(db, [state]):
        logger.info(
            "Managed state %r: dropping the lock %s of %s, whose token is no longer live",
            state.name,
            state.lock_id,
            state.locked_by,
            extra={
                "tf_state": state.name,
                "lock_id": state.lock_id,
                "locked_by": state.locked_by,
                "locked_at": state.locked_at.isoformat() if state.locked_at else None,
                "token_id": str(state.locked_by_token_id) if state.locked_by_token_id else None,
            },
        )
        lock_id, holder, holder_run_id = state.lock_id, state.locked_by, state.locked_by_run_id
        tool_operation = _text((state.lock_info or {}).get("Operation"))
        _clear_lock(state)
        await events.record(
            db,
            state,
            kind=events.RELEASED,
            operation=events.LOCK,
            tool_operation=tool_operation,
            lock_id=lock_id,
            reason="its step's token is no longer live",
            holder=holder,
            holder_run_id=holder_run_id,
            notify_runs=[holder_run_id],
        )


async def lock_row(db: AsyncSession, org_id: UUID, name: str) -> TfState | None:
    """The state row, re-read and locked for this transaction, or None.

    For management actions (rollback, delete) that check the lock and then
    change the state: the row lock makes them wait for, and hold off, the
    backend's own lock and write, which lock the same row. A lock held by a
    run step that has ended is dropped first, as a backend lock would.
    """
    stmt = (
        select(TfState)
        .where(TfState.org_id == org_id, TfState.name == name)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    state = (await db.execute(stmt)).scalar_one_or_none()
    if state is not None:
        await _release_if_holder_ended(db, state)
    return state


async def lock_run_row(db: AsyncSession, run_id: UUID) -> bool:
    """Lock the run's row for this transaction; False when the run no longer exists.

    Taken before a run's end releases its states, so that path locks the run
    first and the states second, as every other path that needs both does.
    """
    locked = await db.execute(select(Run.id).where(Run.id == run_id).with_for_update())
    return locked.scalar_one_or_none() is not None


async def release_token_locks(db: AsyncSession, run_id: UUID, token_id: UUID) -> list[str]:
    """Release the state locks one run token took; returns those states' names.

    The caller commits.

    Called once the attempt that held the token has its container gone, so
    nothing can still be writing under these locks. Only that token's locks go:
    a later attempt of the same step, with a token of its own, keeps its lock
    however late or often the earlier attempt's cleanup arrives. An apply's
    lock released here (its own unlock failed) ends its run's hold too.
    """
    states = (
        await db.execute(
            select(TfState)
            .where(TfState.locked_by_run_id == run_id, TfState.locked_by_token_id == token_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars()
    names = []
    for state in states:
        applied = _is_apply(state.lock_info) and state.held_by_run_id == run_id
        lock_id, holder = state.lock_id, state.locked_by
        tool_operation = _text((state.lock_info or {}).get("Operation"))
        step_id = (parse_run_step_ref(holder) or (None, None))[1]
        if applied:
            _clear_hold(state, "the run applied")
        _clear_lock(state)
        await events.record(
            db,
            state,
            kind=events.RELEASED,
            operation=events.LOCK,
            run_id=run_id,
            step_id=step_id,
            tool_operation=tool_operation,
            lock_id=lock_id,
            reason="the step's container is gone",
            holder=holder,
            holder_run_id=run_id,
            details={"ends_hold": applied},
            notify_runs=[run_id],
        )
        names.append(state.name)
    await db.flush()
    return sorted(names)


async def release_run_holds(db: AsyncSession, run_id: UUID) -> list[str]:
    """Release the holds of a run that ended; returns those states' names. The caller commits.

    Unlike its locks, which stay until its steps' containers are gone, a run's
    hold has nothing left to protect once the run is over: no apply of it can
    follow.
    """
    states = (
        await db.execute(
            select(TfState)
            .where(TfState.held_by_run_id == run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars()
    names = []
    for state in states:
        step_id = state.held_by_step_id
        _clear_hold(state, "the run ended")
        await events.record(
            db,
            state,
            kind=events.RELEASED,
            operation=events.HOLD,
            run_id=run_id,
            step_id=step_id,
            lock_id=f"hold-{run_id}",
            reason="the run ended",
            holder=f"run:{run_id}/{step_id}" if step_id else f"run:{run_id}",
            holder_run_id=run_id,
            notify_runs=[run_id],
        )
        names.append(state.name)
    await db.flush()
    return sorted(names)


#: Why a run ended its hold before applying (``release_run_hold``).
NOTHING_TO_APPLY = "nothing to apply"


async def release_run_hold(
    db: AsyncSession, run_id: UUID, state: TfState, step_id: str, *, taken_by: str | None = None
) -> bool:
    """End ``run_id``'s hold on ``state`` before it applies; False when the run does not hold it.

    For a plan that failed or has no changes: no apply lock will be taken and
    released, which would otherwise end the hold, so the hold would last
    until the run ends. Another run's hold is left alone, and so, with
    ``taken_by``, is a hold a step other than ``taken_by`` took: a run holds a
    state once, for the plan whose lock took the hold, and that plan's apply
    still needs it. ``state`` must come from ``lock_row``. The caller commits.
    """
    if state.held_by_run_id != run_id:
        return False
    if taken_by is not None and state.held_by_step_id != taken_by:
        return False
    lock_id = hold_id(state)
    _clear_hold(state, NOTHING_TO_APPLY)
    await events.record(
        db,
        state,
        kind=events.UNLOCKED,
        operation=events.HOLD,
        actor=run_step_ref(run_id, step_id),
        run_id=run_id,
        step_id=step_id,
        lock_id=lock_id,
        reason=NOTHING_TO_APPLY,
        notify_runs=[run_id],
    )
    await db.flush()
    return True


async def _prune_versions(db: AsyncSession, state: TfState, keep: int) -> None:
    """Keep the newest ``keep`` versions of a state (0 keeps all)."""
    if keep <= 0 or state.latest_version <= keep:
        return
    await db.execute(
        delete(TfStateVersion)
        .where(
            TfStateVersion.state_id == state.id,
            TfStateVersion.version <= state.latest_version - keep,
        )
        .execution_options(synchronize_session=False)
    )


async def rollback_state(
    db: AsyncSession,
    state: TfState,
    version_number: int,
    *,
    actor: StateActor,
    keys: KeyResolver,
    limits: StateLimits,
) -> TfStateVersion:
    """Make an older version current again, as a new version. The caller commits.

    ``state`` must come from ``lock_row``, so no lock or write can come between
    the lock check and the new version.
    """
    if state.lock_id is not None:
        raise TfStateError(423, "The state is locked", lock_info=holder_lock_info(state))
    if state.held_by_run_id is not None:
        raise TfStateError(
            423, "The state is held for a run until it applies", lock_info=hold_lock_info(state)
        )
    old = await get_version(db, state, version_number)
    if old is None:
        raise TfStateError(404, f"Version {version_number} does not exist")
    if version_number == state.latest_version:
        raise TfStateError(409, f"Version {version_number} is already the current version")
    content = await read_version_content(state, old, keys, limits)
    sealed = await seal(
        content,
        await keys.for_new_version(state.org_id),
        aad=associated_data(state.org_id, state.id),
    )
    now = datetime.now(UTC)
    version = TfStateVersion(
        state_id=state.id,
        version=state.latest_version + 1,
        serial=old.serial,
        lineage=old.lineage,
        sha256=sealed.sha256,
        size_bytes=sealed.size_bytes,
        content=sealed.content,
        wrapped_key=sealed.wrapped_key,
        key_ref=sealed.key_ref,
        source="rollback",
        created_by=actor.ref,
        created_at=now,
    )
    db.add(version)
    state.latest_version = version.version
    state.serial = old.serial
    state.lineage = old.lineage or state.lineage
    state.client_encrypted = old.serial is None
    state.updated_by = actor.ref
    state.updated_at = now
    await db.flush()
    await _prune_versions(db, state, limits.keep_versions)
    return version
