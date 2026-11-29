# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The SSH host keys each organization trusts, and how steps learn them.

Before the worker logs in to a device or a jump host over SSH, it checks the
key the host presents against the keys the run's organization trusts for that
host and port (:class:`~apps.api.models.SshHostKey`). This module keeps those
keys and decides what a step may do:

- The organization's mode (:class:`HostKeyPolicy`, kept in
  ``organizations.settings_json``): ``accept_new`` (the default) trusts the
  key a host presents the first time a step connects to it, stores it and
  refuses any other key later; ``strict`` connects only to hosts with a key
  an admin pinned; ``off`` checks nothing. Changing the mode is audited.
- A step learns a key only for a host and port with no trusted key yet. A
  host that presents another key is refused and the refusal is audited, so an
  admin sees the host, the trusted keys and the key that was presented. The
  presented key is kept (:class:`~apps.api.models.SshHostKeyRefusal`).
- A member who knows the host's key changed on purpose accepts the kept key
  (:func:`accept`): it replaces the host's trusted keys. The key is the one
  the host presented, so a member cannot bring in a key of their own.
- An admin can exempt a host (:class:`~apps.api.models.SshHostKeyExemption`),
  such as one in a lab that is rebuilt often: a step then accepts whatever
  key it presents and stores it in place of the earlier ones.
- Admins list, pin and forget keys. Forgetting a host's keys lets the next
  connection learn its new key.

Keys are parsed and fingerprinted here (SHA-256, as OpenSSH prints it), so the
API never needs an SSH library.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import logging
import re
import struct
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from cryptography.hazmat.primitives.serialization import load_ssh_public_key
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType, StepStatus

from ..audit import emit_audit_log, entity_to_dict
from ..models import (
    Organization,
    Run,
    SshHostKey,
    SshHostKeyExemption,
    SshHostKeyRefusal,
    StepRun,
)
from .run_tokens import run_step_ref
from .statuses import TERMINAL_RUN_STATUSES

logger = logging.getLogger(__name__)

#: Where the policy lives in ``organizations.settings_json``.
SETTINGS_KEY = "ssh_host_keys"

MODE_ACCEPT_NEW = "accept_new"
MODE_STRICT = "strict"
MODE_OFF = "off"
MODES = (MODE_ACCEPT_NEW, MODE_STRICT, MODE_OFF)

SOURCE_LEARNED = "learned"
SOURCE_PINNED = "pinned"
#: A key a host presented after a change, which a member accepted.
SOURCE_ACCEPTED = "accepted"

#: Host key types a host may present. DSA is gone from OpenSSH; certificates
#: are not trusted keys in themselves.
KEY_TYPES = frozenset(
    {
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "ssh-rsa",
    }
)

MAX_HOST_LENGTH = 253
MAX_KEY_LENGTH = 16 * 1024
MAX_COMMENT_LENGTH = 500

#: A DNS name or an IPv4 address; IPv6 is checked by :mod:`ipaddress`.
_HOST_RE = re.compile(r"^[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?$")

_ROW_AUDIT_FIELDS = ["host", "port", "key_type", "fingerprint", "source", "comment"]
_EXEMPTION_AUDIT_FIELDS = ["host", "port", "comment"]


class HostKeyError(Exception):
    """A refused call, with the HTTP status the API answers.

    403 the step may not do this, 404 unknown run, step run or key, 409 the
    run or step has ended, the key conflicts with a trusted one or the mode
    forbids learning, 422 a malformed host or key.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# ---------------------------------------------------------------------------
# The organization's mode
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HostKeyPolicy:
    """How the organization's steps check the SSH host keys they meet."""

    mode: str = MODE_ACCEPT_NEW

    def as_settings(self) -> dict[str, Any]:
        """The form kept in ``organizations.settings_json``."""
        return {"mode": self.mode}


def policy_of(org: Organization) -> HostKeyPolicy:
    """The organization's policy; ``accept_new`` when none was ever set.

    A stored mode this release does not know fails closed (``strict``):
    only a hand edit of the database writes one.
    """
    raw = (org.settings_json or {}).get(SETTINGS_KEY)
    if not isinstance(raw, dict) or "mode" not in raw:
        return HostKeyPolicy()
    mode = raw.get("mode")
    return HostKeyPolicy(mode=mode if mode in MODES else MODE_STRICT)


def build_policy(mode: str) -> HostKeyPolicy:
    """An admin's new policy, checked."""
    if mode not in MODES:
        raise HostKeyError(422, f"mode must be one of {', '.join(MODES)}")
    return HostKeyPolicy(mode=mode)


def store_policy(org: Organization, policy: HostKeyPolicy) -> None:
    """Keep ``policy`` in the organization's settings (the caller commits)."""
    org.settings_json = {**(org.settings_json or {}), SETTINGS_KEY: policy.as_settings()}


# ---------------------------------------------------------------------------
# Hosts and keys
# ---------------------------------------------------------------------------


def normalize_host(host: str) -> str:
    """The host as keys are stored under it: trimmed, lower case, no brackets.

    The worker passes the host exactly as it dials it (a device's
    ``mgmt_host``, a jump host's ``host``), so this is the one place the two
    spellings of one name meet.
    """
    value = (host or "").strip().lower()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    value = value.rstrip(".")
    if not value or len(value) > MAX_HOST_LENGTH:
        raise HostKeyError(422, "host must be a DNS name or an IP address")
    if ":" in value:
        try:
            return str(ipaddress.IPv6Address(value))
        except ValueError as exc:
            raise HostKeyError(422, "host must be a DNS name or an IP address") from exc
    if not _HOST_RE.match(value):
        raise HostKeyError(422, "host must be a DNS name or an IP address")
    return value


@dataclass(frozen=True)
class ParsedKey:
    """A host public key: its type, OpenSSH form without comment, and fingerprint."""

    key_type: str
    public_key: str
    fingerprint: str


def fingerprint_of(blob: bytes) -> str:
    """The SHA-256 fingerprint of a key blob, as ``ssh-keygen -l`` prints it."""
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii")
    return f"SHA256:{digest.rstrip('=')}"


def parse_public_key(value: str) -> ParsedKey:
    """Check an OpenSSH public key line (``<type> <base64> [comment]``).

    The line of a host's ``/etc/ssh/ssh_host_*_key.pub`` or the last two
    fields of an ``ssh-keyscan`` line. The comment is dropped.
    """
    if not isinstance(value, str) or not value.strip():
        raise HostKeyError(422, "public_key is empty")
    if len(value) > MAX_KEY_LENGTH:
        raise HostKeyError(422, "public_key is too long")
    fields = value.split()
    if len(fields) < 2:
        raise HostKeyError(422, "public_key must be '<type> <base64>' as in a .pub file")
    key_type, encoded = fields[0], fields[1]
    if key_type not in KEY_TYPES:
        raise HostKeyError(
            422, f"public_key type {key_type[:64]!r} is not one of {', '.join(sorted(KEY_TYPES))}"
        )
    try:
        blob = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HostKeyError(422, "public_key is not valid base64") from exc
    # The blob names its own type first; a line whose two disagree is not a key.
    if len(blob) < 4:
        raise HostKeyError(422, "public_key is not a valid key")
    (name_length,) = struct.unpack(">I", blob[:4])
    if blob[4 : 4 + name_length] != key_type.encode("ascii"):
        raise HostKeyError(422, f"public_key data is not a {key_type} key")
    try:
        load_ssh_public_key(f"{key_type} {encoded}".encode("ascii"))
    except (ValueError, TypeError) as exc:
        raise HostKeyError(422, f"public_key is not a valid {key_type} key") from exc
    except Exception as exc:  # noqa: BLE001 - UnsupportedAlgorithm and kin
        raise HostKeyError(422, f"public_key is not a usable {key_type} key") from exc
    return ParsedKey(
        key_type=key_type, public_key=f"{key_type} {encoded}", fingerprint=fingerprint_of(blob)
    )


async def keys_for(db: AsyncSession, org_id: UUID, host: str, port: int) -> list[SshHostKey]:
    """The keys ``org_id`` trusts for ``host`` (already normalized) and ``port``."""
    return list(
        (
            await db.execute(
                select(SshHostKey)
                .where(
                    SshHostKey.org_id == org_id,
                    SshHostKey.host == host,
                    SshHostKey.port == port,
                )
                .order_by(SshHostKey.created_at.asc())
            )
        )
        .scalars()
        .all()
    )


async def refusal_for(
    db: AsyncSession, org_id: UUID, host: str, port: int
) -> SshHostKeyRefusal | None:
    """The last key ``host`` (already normalized) and ``port`` was refused for."""
    return (
        await db.execute(
            select(SshHostKeyRefusal).where(
                SshHostKeyRefusal.org_id == org_id,
                SshHostKeyRefusal.host == host,
                SshHostKeyRefusal.port == port,
            )
        )
    ).scalar_one_or_none()


async def _drop_refusal(db: AsyncSession, org_id: UUID, host: str, port: int) -> None:
    """Forget the refused key of ``host:port``: the host's keys were settled."""
    await db.execute(
        delete(SshHostKeyRefusal).where(
            SshHostKeyRefusal.org_id == org_id,
            SshHostKeyRefusal.host == host,
            SshHostKeyRefusal.port == port,
        )
    )


async def is_exempt(db: AsyncSession, org_id: UUID, host: str, port: int) -> bool:
    """Whether ``host`` (already normalized) and ``port`` may change their key."""
    found = (
        await db.execute(
            select(SshHostKeyExemption.id).where(
                SshHostKeyExemption.org_id == org_id,
                SshHostKeyExemption.host == host,
                SshHostKeyExemption.port == port,
            )
        )
    ).first()
    return found is not None


async def _lock_host(db: AsyncSession, org_id: UUID, host: str, port: int) -> None:
    """Hold ``host:port`` of ``org_id`` until the transaction ends.

    Two steps meeting a new host at once would otherwise each see no key and
    store a different one. Nothing to hold off PostgreSQL (the tests' SQLite).
    """
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"ssh-host-key:{org_id}:{host}:{port}"},
    )


def _target(host: str, port: int) -> str:
    return f"{host}:{port}"


# ---------------------------------------------------------------------------
# Internal: a running step's connection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Caller:
    run: Run
    step_run: StepRun
    org: Organization

    @property
    def actor_sub(self) -> str:
        return f"run:{self.run.id}"

    @property
    def actor_username(self) -> str:
        return run_step_ref(self.run.id, self.step_run.step_id)


async def _caller(db: AsyncSession, run_id: UUID, step_run_id: UUID) -> _Caller:
    """The running step that calls, and its organization; refuses anything else."""
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if run is None:
        raise HostKeyError(404, "Run not found")
    if run.status in TERMINAL_RUN_STATUSES:
        raise HostKeyError(409, "The run has ended")
    step_run = (
        await db.execute(select(StepRun).where(StepRun.id == step_run_id, StepRun.run_id == run_id))
    ).scalar_one_or_none()
    if step_run is None:
        raise HostKeyError(404, "Step run not found in this run")
    if step_run.status != StepStatus.RUNNING:
        raise HostKeyError(409, "The step is not running")
    org = (
        await db.execute(select(Organization).where(Organization.id == run.org_id))
    ).scalar_one_or_none()
    if org is None:
        raise HostKeyError(404, "The run's organization no longer exists")
    return _Caller(run=run, step_run=step_run, org=org)


@dataclass(frozen=True)
class Trust:
    """What a step checks a host's key against."""

    mode: str
    host: str
    port: int
    keys: list[SshHostKey]
    #: The host may change its key: the step accepts and stores whatever it presents.
    exempt: bool = False


async def trust_for(
    db: AsyncSession, run_id: UUID, step_run_id: UUID, host: str, port: int
) -> Trust:
    """The run organization's mode and the keys it trusts for ``host:port``."""
    caller = await _caller(db, run_id, step_run_id)
    normalized = normalize_host(host)
    policy = policy_of(caller.org)
    if policy.mode == MODE_OFF:
        return Trust(mode=policy.mode, host=normalized, port=port, keys=[])
    return Trust(
        mode=policy.mode,
        host=normalized,
        port=port,
        keys=await keys_for(db, caller.org.id, normalized, port),
        exempt=await is_exempt(db, caller.org.id, normalized, port),
    )


def _mismatch_detail(org: Organization, host: str, port: int, trusted: list[SshHostKey]) -> str:
    fingerprints = ", ".join(key.fingerprint for key in trusted) or "none"
    return (
        f"The SSH host key of {_target(host, port)} does not match the key organization "
        f"{org.slug} trusts ({fingerprints}). If the host's key was changed on purpose, an "
        "organization admin checks the new key on the host, then forgets the old key or pins "
        "the new one (/ssh-host-keys)."
    )


async def _audit_mismatch(
    db: AsyncSession,
    caller: _Caller,
    host: str,
    port: int,
    trusted: list[SshHostKey],
    presented: ParsedKey | None,
) -> None:
    await emit_audit_log(
        db,
        event_type="run.host_key_rejected",
        action=AuditAction.ACCESS,
        outcome=AuditOutcome.DENIED,
        resource_type=AuditResourceType.SSH_HOST_KEY,
        resource_id=str(trusted[0].id) if len(trusted) == 1 else None,
        resource_name=_target(host, port),
        actor_sub=caller.actor_sub,
        actor_username=caller.actor_username,
        org_id=caller.org.id,
        extra_details={
            "run_id": str(caller.run.id),
            "step_id": caller.step_run.step_id,
            "host": host,
            "port": port,
            "trusted_fingerprints": [key.fingerprint for key in trusted],
            "presented_key_type": presented.key_type if presented else None,
            "presented_fingerprint": presented.fingerprint if presented else None,
        },
    )


@dataclass(frozen=True)
class LearnOutcome:
    """Whether the key was stored now (``learned``), was already trusted (``known``),
    or replaced the keys of an exempt host (``changed``)."""

    status: str
    key: SshHostKey
    #: The fingerprints a ``changed`` key replaced.
    replaced: tuple[str, ...] = ()


async def learn(
    db: AsyncSession,
    run_id: UUID,
    step_run_id: UUID,
    host: str,
    port: int,
    public_key: str,
) -> LearnOutcome:
    """Trust the key a host presented on first contact (``accept_new``), or any
    key an exempt host presents (any mode but ``off``).

    Stored only while the host and port have no trusted key. A host that
    already has one and presented another is refused (409) and audited,
    unless it is exempt: then the key replaces the host's keys, and that is
    audited instead.
    """
    caller = await _caller(db, run_id, step_run_id)
    org_id = caller.org.id
    normalized = normalize_host(host)
    parsed = parse_public_key(public_key)
    policy = policy_of(caller.org)
    # Under the host's lock, which adding and removing an exemption take too:
    # a step that waited for it must not act on an exemption removed meanwhile.
    await _lock_host(db, org_id, normalized, port)
    exempt = policy.mode != MODE_OFF and await is_exempt(db, org_id, normalized, port)
    if policy.mode != MODE_ACCEPT_NEW and not exempt:
        raise HostKeyError(
            409,
            f"Organization {caller.org.slug} does not learn SSH host keys (mode {policy.mode})",
        )
    trusted = await keys_for(db, org_id, normalized, port)
    for key in trusted:
        if key.fingerprint == parsed.fingerprint:
            return LearnOutcome(status="known", key=key)
    if trusted and exempt:
        return await _replace_for_exempt_host(db, caller, normalized, port, trusted, parsed)
    if trusted:
        # Another step learned a different key for this host since this one
        # looked: the host presented two keys, so trust neither change. The
        # refused key is kept like any other, so a member can still accept it.
        await _keep_refusal(db, caller, normalized, port, parsed)
        await _audit_mismatch(db, caller, normalized, port, trusted, parsed)
        await db.commit()
        raise HostKeyError(409, _mismatch_detail(caller.org, normalized, port, trusted))
    row = SshHostKey(
        org_id=org_id,
        host=normalized,
        port=port,
        key_type=parsed.key_type,
        public_key=parsed.public_key,
        fingerprint=parsed.fingerprint,
        source=SOURCE_LEARNED,
        learned_run_id=caller.run.id,
        created_by=caller.actor_username,
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError:
        # The same key, stored by a step that won the race (SQLite holds no lock).
        await db.rollback()
        stored = await keys_for(db, org_id, normalized, port)
        for key in stored:
            if key.fingerprint == parsed.fingerprint:
                return LearnOutcome(status="known", key=key)
        raise
    await _drop_refusal(db, org_id, normalized, port)
    await emit_audit_log(
        db,
        event_type="entity.created",
        action=AuditAction.CREATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.SSH_HOST_KEY,
        resource_id=str(row.id),
        resource_name=_target(normalized, port),
        actor_sub=caller.actor_sub,
        actor_username=caller.actor_username,
        org_id=caller.org.id,
        after_state=entity_to_dict(row, _ROW_AUDIT_FIELDS),
        extra_details={"run_id": str(caller.run.id), "step_id": caller.step_run.step_id},
    )
    await db.commit()
    logger.info(
        "Run %s learned the SSH host key of %s for organization %s (%s)",
        caller.run.id,
        _target(normalized, port),
        caller.org.slug,
        parsed.fingerprint,
    )
    return LearnOutcome(status="learned", key=row)


async def _replace_for_exempt_host(
    db: AsyncSession,
    caller: _Caller,
    host: str,
    port: int,
    trusted: list[SshHostKey],
    parsed: ParsedKey,
) -> LearnOutcome:
    """Store the key an exempt host presented in place of its earlier keys."""
    before = [entity_to_dict(key, _ROW_AUDIT_FIELDS) for key in trusted]
    replaced = tuple(key.fingerprint for key in trusted)
    for key in trusted:
        await db.delete(key)
    await db.flush()
    row = SshHostKey(
        org_id=caller.org.id,
        host=host,
        port=port,
        key_type=parsed.key_type,
        public_key=parsed.public_key,
        fingerprint=parsed.fingerprint,
        source=SOURCE_LEARNED,
        learned_run_id=caller.run.id,
        created_by=caller.actor_username,
    )
    db.add(row)
    await db.flush()
    await _drop_refusal(db, caller.org.id, host, port)
    await emit_audit_log(
        db,
        event_type="run.host_key_replaced",
        action=AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.SSH_HOST_KEY,
        resource_id=str(row.id),
        resource_name=_target(host, port),
        actor_sub=caller.actor_sub,
        actor_username=caller.actor_username,
        org_id=caller.org.id,
        before_state={"keys": before},
        after_state=entity_to_dict(row, _ROW_AUDIT_FIELDS),
        extra_details={
            "run_id": str(caller.run.id),
            "step_id": caller.step_run.step_id,
            "exempt": True,
        },
    )
    await db.commit()
    logger.warning(
        "Run %s replaced the SSH host key of exempt host %s for organization %s (%s, was %s)",
        caller.run.id,
        _target(host, port),
        caller.org.slug,
        parsed.fingerprint,
        ", ".join(replaced),
    )
    return LearnOutcome(status="changed", key=row, replaced=replaced)


async def _keep_refusal(
    db: AsyncSession, caller: _Caller, host: str, port: int, presented: ParsedKey
) -> None:
    """Keep the key ``host:port`` was refused for, in place of an earlier one."""
    fields = {
        "key_type": presented.key_type,
        "public_key": presented.public_key,
        "fingerprint": presented.fingerprint,
        "run_id": caller.run.id,
        "step_id": caller.step_run.step_id,
        "refused_at": datetime.now(UTC),
    }
    row = await refusal_for(db, caller.org.id, host, port)
    if row is not None:
        for name, value in fields.items():
            setattr(row, name, value)
        return
    try:
        async with db.begin_nested():
            db.add(SshHostKeyRefusal(org_id=caller.org.id, host=host, port=port, **fields))
    except IntegrityError:
        # Another step kept a refusal for the host at the same moment (SQLite
        # holds no lock); theirs stands.
        logger.debug("a refusal of %s was kept concurrently", _target(host, port))


async def report_mismatch(
    db: AsyncSession,
    run_id: UUID,
    step_run_id: UUID,
    host: str,
    port: int,
    presented_key: str | None,
) -> str:
    """Audit a connection the worker refused because the host's key did not match.

    ``presented_key`` is what the host offered, when the worker could fetch
    it; a malformed one is left out rather than refused, so the refusal is
    always recorded. Returns the message the step fails with.
    """
    caller = await _caller(db, run_id, step_run_id)
    normalized = normalize_host(host)
    presented: ParsedKey | None = None
    if presented_key:
        try:
            presented = parse_public_key(presented_key)
        except HostKeyError:
            presented = None
    trusted = await keys_for(db, caller.org.id, normalized, port)
    if presented is not None and trusted:
        await _lock_host(db, caller.org.id, normalized, port)
        await _keep_refusal(db, caller, normalized, port, presented)
    await _audit_mismatch(db, caller, normalized, port, trusted, presented)
    await db.commit()
    logger.warning(
        "Run %s refused %s: its SSH host key %s is not trusted by organization %s",
        caller.run.id,
        _target(normalized, port),
        presented.fingerprint if presented else "(not fetched)",
        caller.org.slug,
    )
    detail = _mismatch_detail(caller.org, normalized, port, trusted)
    if presented is not None:
        detail += f" The host presented {presented.key_type} {presented.fingerprint}."
    return detail


# ---------------------------------------------------------------------------
# Admin: list, pin, forget; members: accept a changed key
# ---------------------------------------------------------------------------


async def list_keys(db: AsyncSession, org_id: UUID, host: str | None = None) -> list[SshHostKey]:
    """Every key the organization trusts, by host and port; one host's with ``host``."""
    query = select(SshHostKey).where(SshHostKey.org_id == org_id)
    if host:
        query = query.where(SshHostKey.host == normalize_host(host))
    query = query.order_by(SshHostKey.host.asc(), SshHostKey.port.asc(), SshHostKey.created_at)
    return list((await db.execute(query)).scalars().all())


async def pin(
    db: AsyncSession,
    org_id: UUID,
    host: str,
    port: int,
    public_key: str,
    comment: str | None,
    *,
    actor: Any,
) -> SshHostKey:
    """Trust ``public_key`` for ``host:port`` (an admin checked it out of band)."""
    normalized = normalize_host(host)
    parsed = parse_public_key(public_key)
    if comment is not None and len(comment) > MAX_COMMENT_LENGTH:
        raise HostKeyError(422, f"comment is longer than {MAX_COMMENT_LENGTH} characters")
    await _lock_host(db, org_id, normalized, port)
    for key in await keys_for(db, org_id, normalized, port):
        if key.fingerprint == parsed.fingerprint:
            raise HostKeyError(
                409, f"{_target(normalized, port)} already trusts {parsed.fingerprint}"
            )
    row = SshHostKey(
        org_id=org_id,
        host=normalized,
        port=port,
        key_type=parsed.key_type,
        public_key=parsed.public_key,
        fingerprint=parsed.fingerprint,
        source=SOURCE_PINNED,
        comment=comment or None,
        created_by=getattr(actor, "username", None) or getattr(actor, "sub", None),
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HostKeyError(
            409, f"{_target(normalized, port)} already trusts {parsed.fingerprint}"
        ) from exc
    refusal = await refusal_for(db, org_id, normalized, port)
    if refusal is not None and refusal.fingerprint == parsed.fingerprint:
        await db.delete(refusal)
    await emit_audit_log(
        db,
        event_type="entity.created",
        action=AuditAction.CREATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.SSH_HOST_KEY,
        resource_id=str(row.id),
        resource_name=_target(normalized, port),
        actor=actor,
        org_id=org_id,
        after_state=entity_to_dict(row, _ROW_AUDIT_FIELDS),
    )
    await db.commit()
    await db.refresh(row)
    return row


async def forget(db: AsyncSession, org_id: UUID, key_id: UUID, *, actor: Any) -> None:
    """Stop trusting one key; the host's next connection may learn a new one."""
    row = (
        await db.execute(
            select(SshHostKey).where(SshHostKey.id == key_id, SshHostKey.org_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HostKeyError(404, "SSH host key not found")
    before = entity_to_dict(row, _ROW_AUDIT_FIELDS)
    await db.delete(row)
    await emit_audit_log(
        db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.SSH_HOST_KEY,
        resource_id=str(key_id),
        resource_name=_target(row.host, row.port),
        actor=actor,
        org_id=org_id,
        before_state=before,
    )
    await db.commit()


def _actor_name(actor: Any) -> str | None:
    return getattr(actor, "username", None) or getattr(actor, "sub", None)


async def list_refusals(
    db: AsyncSession, org_id: UUID, host: str | None = None
) -> list[SshHostKeyRefusal]:
    """The last key each host was refused for, most recent first; one host's with ``host``."""
    query = select(SshHostKeyRefusal).where(SshHostKeyRefusal.org_id == org_id)
    if host:
        query = query.where(SshHostKeyRefusal.host == normalize_host(host))
    query = query.order_by(SshHostKeyRefusal.refused_at.desc())
    return list((await db.execute(query)).scalars().all())


async def accept(
    db: AsyncSession,
    org: Organization,
    host: str,
    port: int,
    fingerprint: str,
    *,
    actor: Any,
    may_pin: bool,
) -> SshHostKey:
    """Trust the key ``host:port`` was last refused for, in place of its keys.

    ``fingerprint`` is the key the member saw (in the run's event or the
    list of refused keys): if the host was refused for another key since,
    nothing is accepted. In ``strict`` mode only a member who may pin keys
    accepts one, since there only checked keys are trusted.
    """
    normalized = normalize_host(host)
    if policy_of(org).mode == MODE_STRICT and not may_pin:
        raise HostKeyError(
            403,
            f"Organization {org.slug} trusts only keys an admin pinned (strict), so an admin "
            "accepts the new key",
        )
    await _lock_host(db, org.id, normalized, port)
    refusal = await refusal_for(db, org.id, normalized, port)
    if refusal is None or refusal.fingerprint != fingerprint:
        raise HostKeyError(
            409,
            f"{_target(normalized, port)} was not last refused for {fingerprint}: it was "
            "accepted already, or the host presented another key since. Run the step again "
            "to see the key it presents now.",
        )
    trusted = await keys_for(db, org.id, normalized, port)
    before = [entity_to_dict(key, _ROW_AUDIT_FIELDS) for key in trusted]
    for key in trusted:
        await db.delete(key)
    await db.flush()
    row = SshHostKey(
        org_id=org.id,
        host=normalized,
        port=port,
        key_type=refusal.key_type,
        public_key=refusal.public_key,
        fingerprint=refusal.fingerprint,
        source=SOURCE_ACCEPTED,
        learned_run_id=refusal.run_id,
        created_by=_actor_name(actor),
    )
    db.add(row)
    run_id, step_id = refusal.run_id, refusal.step_id
    await db.delete(refusal)
    await db.flush()
    await emit_audit_log(
        db,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.SSH_HOST_KEY,
        resource_id=str(row.id),
        resource_name=_target(normalized, port),
        actor=actor,
        org_id=org.id,
        before_state={"keys": before},
        after_state=entity_to_dict(row, _ROW_AUDIT_FIELDS),
        extra_details={"run_id": str(run_id) if run_id else None, "step_id": step_id},
    )
    await db.commit()
    await db.refresh(row)
    return row


async def list_exemptions(
    db: AsyncSession, org_id: UUID, host: str | None = None
) -> list[SshHostKeyExemption]:
    """The hosts whose key may change, by host and port; one host's with ``host``."""
    query = select(SshHostKeyExemption).where(SshHostKeyExemption.org_id == org_id)
    if host:
        query = query.where(SshHostKeyExemption.host == normalize_host(host))
    query = query.order_by(SshHostKeyExemption.host.asc(), SshHostKeyExemption.port.asc())
    return list((await db.execute(query)).scalars().all())


async def exempt(
    db: AsyncSession, org_id: UUID, host: str, port: int, comment: str | None, *, actor: Any
) -> SshHostKeyExemption:
    """Let ``host:port`` change its key: steps accept and store whatever it presents."""
    normalized = normalize_host(host)
    if comment is not None and len(comment) > MAX_COMMENT_LENGTH:
        raise HostKeyError(422, f"comment is longer than {MAX_COMMENT_LENGTH} characters")
    await _lock_host(db, org_id, normalized, port)
    if await is_exempt(db, org_id, normalized, port):
        raise HostKeyError(409, f"{_target(normalized, port)} is exempt already")
    row = SshHostKeyExemption(
        org_id=org_id,
        host=normalized,
        port=port,
        comment=comment or None,
        created_by=_actor_name(actor),
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HostKeyError(409, f"{_target(normalized, port)} is exempt already") from exc
    # The next connection stores the key the host presents; nothing is left to accept.
    await _drop_refusal(db, org_id, normalized, port)
    await emit_audit_log(
        db,
        event_type="entity.created",
        action=AuditAction.CREATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.SSH_HOST_KEY_EXEMPTION,
        resource_id=str(row.id),
        resource_name=_target(normalized, port),
        actor=actor,
        org_id=org_id,
        after_state=entity_to_dict(row, _EXEMPTION_AUDIT_FIELDS),
    )
    await db.commit()
    await db.refresh(row)
    return row


async def unexempt(db: AsyncSession, org_id: UUID, exemption_id: UUID, *, actor: Any) -> None:
    """Check the host again, against the key stored last."""
    row = (
        await db.execute(
            select(SshHostKeyExemption).where(
                SshHostKeyExemption.id == exemption_id, SshHostKeyExemption.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HostKeyError(404, "SSH host key exemption not found")
    # The host's lock: a step that read the exemption before this commits
    # replaces no key after it.
    await _lock_host(db, org_id, row.host, row.port)
    before = entity_to_dict(row, _EXEMPTION_AUDIT_FIELDS)
    await db.delete(row)
    await emit_audit_log(
        db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.SSH_HOST_KEY_EXEMPTION,
        resource_id=str(exemption_id),
        resource_name=_target(row.host, row.port),
        actor=actor,
        org_id=org_id,
        before_state=before,
    )
    await db.commit()
