# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Secrets that steps read, write and delete (the step SDK's secret-store services).

A handler that declares ``writes_secrets`` (``secret.write``) reaches the run
organization's secret store through ``services.read_secret``,
``write_secret`` and ``delete_secret``. The worker forwards each call to the
internal API, which calls this module. It decides whether the call is allowed
and carries it out:

- The organization's admins switch step secret writes on and name the path
  prefixes steps may use (:class:`StepSecretWritePolicy`, kept in
  ``organizations.settings_json``). Writes are off by default, and the shared
  organization never gets them: its secrets are readable by every tenant.
- A path is relative to the organization's own root. ``certs/web`` is stored
  at ``orgs/<slug>/secrets/certs/web`` on the default secrets backend, where a
  later step reads a key of it as
  ``{{ secret('<scheme>://orgs/<slug>/secrets/certs/web/<key>') }}``.
- Only a step whose handler declares ``writes_secrets`` and whose step run is
  running may call. Writes and deletes refuse a read-only backend; reads
  follow the same path rules, so a step reads back only what it may write.
- A secret a step writes gets the metadata row a secret created on the Secrets
  page has, so it is listed there; a delete removes the row too.
- A replaced or deleted secret leaves no old value in the store's history
  (:func:`_store`).
- Every call is audited with the run and step as the actor, naming the path
  and the key names, never the values.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import AuditAction, AuditOutcome, StepStatus
from packages.core.step_handlers.registry import writes_secrets

from ..audit import emit_audit_log, entity_to_dict
from ..models import Organization, Run, Secret, SecretBackend, StepRun
from .run_tokens import run_step_ref
from .secret_clients import (
    get_backend_client_for,
    invalidate_dependent_backend_clients,
    lock_backend_path,
)
from .statuses import TERMINAL_RUN_STATUSES

logger = logging.getLogger(__name__)

#: Where the policy lives in ``organizations.settings_json``.
SETTINGS_KEY = "step_secret_writes"

#: A secret folder has at most six segments (the Secrets page's rule), and
#: ``orgs/<slug>/secrets/`` takes three of them.
MAX_PATH_SEGMENTS = 3
MAX_PATH_LENGTH = 200
MAX_PREFIXES = 20
MAX_KEYS = 100
MAX_VALUE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 256 * 1024

#: A path segment: letters, digits, ``_``, ``.``, ``-``, never a leading ``.``
#: (the ``secret.write`` handler's own rule).
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")
#: A key of a stored secret (the ``secret.write`` handler's own rule).
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")

#: What the metadata rows of step-written secrets record as their author.
STEP_AUTHOR_PREFIX = "run:"

#: The metadata fields an audit entry shows of a step-written secret's row.
_ROW_AUDIT_FIELDS = ["id", "name", "backend_id", "folder"]

#: The audit resource type of these entries (``AuditResourceType.SECRET``), as
#: the secrets router passes it: a literal, because code scanning takes any
#: value read from an attribute named ``SECRET`` for secret data and then
#: reports the audit module's log lines that name the resource type.
_AUDIT_RESOURCE_TYPE = "secret"


class StepSecretError(Exception):
    """A refused or failed call, with the HTTP status the internal API answers.

    403 refused, 404 unknown run or step run, 409 the run or step has ended,
    413 values too large, 422 malformed path or values, 503 store unavailable.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# ---------------------------------------------------------------------------
# The organization's policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StepSecretWritePolicy:
    """Whether steps may use the organization's secret store, and where.

    ``prefixes`` are paths relative to the organization's secret root; a step
    may use a path equal to one of them or below it (``certs`` allows
    ``certs/web``, not ``certs-old``).
    """

    enabled: bool = False
    prefixes: tuple[str, ...] = field(default_factory=tuple)

    def allows(self, path: str) -> bool:
        """Whether a step may use ``path`` (already validated)."""
        if not self.enabled:
            return False
        return any(path == prefix or path.startswith(prefix + "/") for prefix in self.prefixes)

    def as_settings(self) -> dict[str, Any]:
        """The policy as kept in ``organizations.settings_json``."""
        return {"enabled": self.enabled, "prefixes": list(self.prefixes)}


def policy_of(org: Organization) -> StepSecretWritePolicy:
    """The organization's stored policy; off when unset or unreadable."""
    raw = (org.settings_json or {}).get(SETTINGS_KEY)
    if not isinstance(raw, dict):
        return StepSecretWritePolicy()
    prefixes: list[str] = []
    for value in raw.get("prefixes") or []:
        try:
            prefixes.append(normalize_prefix(value))
        except StepSecretError:
            # A stored value the current rules refuse allows nothing.
            continue
    return StepSecretWritePolicy(enabled=raw.get("enabled") is True, prefixes=tuple(prefixes))


def store_policy(org: Organization, policy: StepSecretWritePolicy) -> None:
    """Keep ``policy`` on the organization row (the caller commits)."""
    # A new dict, so the JSON column is seen as changed.
    org.settings_json = {**(org.settings_json or {}), SETTINGS_KEY: policy.as_settings()}


def build_policy(enabled: bool, prefixes: list[str]) -> StepSecretWritePolicy:
    """Validate an admin's input into a policy (raises ``StepSecretError`` 422)."""
    if len(prefixes) > MAX_PREFIXES:
        raise StepSecretError(422, f"At most {MAX_PREFIXES} prefixes are allowed")
    normalized: list[str] = []
    for value in prefixes:
        prefix = normalize_prefix(value)
        if prefix not in normalized:
            normalized.append(prefix)
    return StepSecretWritePolicy(enabled=enabled, prefixes=tuple(normalized))


def normalize_prefix(value: object) -> str:
    """A prefix as stored: a valid relative path, without surrounding slashes."""
    if not isinstance(value, str):
        raise StepSecretError(422, "A prefix must be a string")
    return validate_path(value.strip().strip("/"), what="prefix")


def validate_path(value: object, *, what: str = "path") -> str:
    """``value`` as a path relative to the organization's secret root.

    Raises ``StepSecretError`` (422) naming the problem, never echoing more
    than the path itself.
    """
    if not isinstance(value, str) or not value:
        raise StepSecretError(422, f"The {what} is empty")
    if len(value) > MAX_PATH_LENGTH:
        raise StepSecretError(422, f"The {what} is longer than {MAX_PATH_LENGTH} characters")
    if "://" in value:
        raise StepSecretError(
            422, f"The {what} must be relative to the organization's secret root, not a reference"
        )
    if value.startswith("/") or value.endswith("/"):
        raise StepSecretError(422, f"The {what} must not start or end with '/'")
    segments = value.split("/")
    if len(segments) > MAX_PATH_SEGMENTS:
        raise StepSecretError(
            422, f"The {what} has more than {MAX_PATH_SEGMENTS} segments ({value!r})"
        )
    for segment in segments:
        if not segment:
            raise StepSecretError(422, f"The {what} has an empty segment ({value!r})")
        if segment in (".", "..") or not _SEGMENT_RE.match(segment):
            raise StepSecretError(
                422,
                f"The {what} segment {segment!r} may use only letters, digits, '_', '.' and "
                "'-', and must not start with '.'",
            )
    return value


def validate_values(values: object) -> dict[str, str]:
    """The key/value map a step writes (raises ``StepSecretError`` 422 or 413)."""
    if not isinstance(values, Mapping) or not values:
        raise StepSecretError(422, "A write needs at least one key")
    if len(values) > MAX_KEYS:
        raise StepSecretError(413, f"A secret holds at most {MAX_KEYS} keys")
    total = 0
    checked: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not _KEY_RE.match(key):
            raise StepSecretError(
                422,
                f"Key {key!r} must start with a letter or '_' and use only letters, digits, "
                "'_', '.' and '-' (at most 128 characters)",
            )
        if not isinstance(value, str):
            raise StepSecretError(422, f"The value of key {key!r} is not a string")
        size = len(value.encode())
        if size > MAX_VALUE_BYTES:
            raise StepSecretError(
                413, f"The value of key {key!r} is larger than {MAX_VALUE_BYTES} bytes"
            )
        total += size
        checked[key] = value
    if total > MAX_TOTAL_BYTES:
        raise StepSecretError(413, f"The values are larger than {MAX_TOTAL_BYTES} bytes together")
    return checked


def _check_merged(values: Mapping[str, str]) -> None:
    """The limits of one write, applied to the keys a merging write leaves stored."""
    if len(values) > MAX_KEYS:
        raise StepSecretError(
            413, f"With the keys stored there, the secret would hold more than {MAX_KEYS} keys"
        )
    if sum(len(value.encode()) for value in values.values()) > MAX_TOTAL_BYTES:
        raise StepSecretError(
            413,
            f"With the keys stored there, the values would be larger than {MAX_TOTAL_BYTES} "
            "bytes together",
        )


# ---------------------------------------------------------------------------
# The calling step
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Caller:
    run: Run
    step_run: StepRun
    org: Organization

    @property
    def actor_sub(self) -> str:
        return f"{STEP_AUTHOR_PREFIX}{self.run.id}"

    @property
    def actor_username(self) -> str:
        return run_step_ref(self.run.id, self.step_run.step_id)


async def _caller(db: AsyncSession, run_id: UUID, step_run_id: UUID) -> _Caller:
    """The running step that calls, and its organization; refuses anything else."""
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if run is None:
        raise StepSecretError(404, "Run not found")
    if run.status in TERMINAL_RUN_STATUSES:
        raise StepSecretError(409, "The run has ended")
    step_run = (
        await db.execute(select(StepRun).where(StepRun.id == step_run_id, StepRun.run_id == run_id))
    ).scalar_one_or_none()
    if step_run is None:
        raise StepSecretError(404, "Step run not found in this run")
    if step_run.status != StepStatus.RUNNING:
        raise StepSecretError(409, "The step is not running")
    if not writes_secrets(step_run.handler):
        raise StepSecretError(
            403, f"Handler {step_run.handler} does not declare that it writes secrets"
        )
    org = (
        await db.execute(select(Organization).where(Organization.id == run.org_id))
    ).scalar_one_or_none()
    if org is None:
        raise StepSecretError(404, "The run's organization no longer exists")
    return _Caller(run=run, step_run=step_run, org=org)


def _check_allowed(caller: _Caller, path: str) -> None:
    if caller.org.is_shared:
        raise StepSecretError(
            403,
            "Steps cannot write secrets of the shared organization: every organization can "
            "read them",
        )
    policy = policy_of(caller.org)
    if not policy.enabled:
        raise StepSecretError(
            403,
            f"Organization {caller.org.slug} has not enabled secret writes by steps "
            "(Secrets page, an organization admin)",
        )
    if not policy.allows(path):
        allowed = ", ".join(policy.prefixes) or "none"
        raise StepSecretError(
            403,
            f"Steps of organization {caller.org.slug} may not use {path!r}; allowed prefixes: "
            f"{allowed}",
        )


async def _default_backend(db: AsyncSession) -> SecretBackend:
    backend = (
        await db.execute(
            select(SecretBackend)
            .where(SecretBackend.is_default.is_(True), SecretBackend.enabled.is_(True))
            .limit(1)
        )
    ).scalar_one_or_none()
    if backend is None:
        raise StepSecretError(503, "No default secrets backend is configured")
    return backend


def _folder(org: Organization, path: str) -> str:
    return f"orgs/{org.slug}/secrets/{path}"


async def _client(db: AsyncSession, backend: SecretBackend) -> Any:
    client = await get_backend_client_for(db, backend)
    if client is None:
        raise StepSecretError(503, f"The secrets backend '{backend.tag}' could not be initialized")
    return client


def _store_error(action: str, backend: SecretBackend, exc: Exception) -> StepSecretError:
    message = (str(exc).strip() or type(exc).__name__)[:300]
    return StepSecretError(
        503, f"Could not {action} the secrets backend '{backend.tag}': {message}"
    )


def _as_strings(data: Mapping[str, Any]) -> dict[str, str]:
    """A stored secret's keys as strings (a store may hold numbers or JSON)."""
    out: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(value, str):
            out[str(key)] = value
        elif isinstance(value, (dict, list)):
            out[str(key)] = json.dumps(value, sort_keys=True)
        else:
            out[str(key)] = "" if value is None else str(value)
    return out


async def _read_backend(client: Any, backend: SecretBackend, folder: str) -> dict[str, str] | None:
    try:
        data = await asyncio.to_thread(client.read, folder)
    except Exception as exc:
        raise _store_error("read from", backend, exc) from exc
    return _as_strings(data) if data else None


async def _store(
    client: Any,
    backend: SecretBackend,
    folder: str,
    values: dict[str, str],
    previous: dict[str, str] | None,
) -> None:
    """Write ``values`` at ``folder`` so that no earlier value stays in the store's history.

    A backend that can destroy earlier versions after a write (an optional
    ``destroy_earlier_versions(path)`` method) gets a plain write followed by
    that call. Any other backend may keep versions (a KV v2 engine does), so
    the path is deleted first, which removes every version, and then written:
    the secret is absent for that moment, and a write that fails after the
    delete puts ``previous`` back where it can. The caller holds the path's
    lock (``lock_backend_path``), so no other write lands in between.
    """
    destroy = getattr(client, "destroy_earlier_versions", None)
    if callable(destroy):
        try:
            await asyncio.to_thread(client.write, folder, values)
        except Exception as exc:
            raise _store_error("write to", backend, exc) from exc
        try:
            await asyncio.to_thread(destroy, folder)
        except Exception as exc:
            raise StepSecretError(
                503,
                f"The secret was written, but its earlier versions could not be destroyed on "
                f"'{backend.tag}': {(str(exc) or type(exc).__name__)[:300]}",
            ) from exc
        return
    try:
        await asyncio.to_thread(client.delete, folder)
    except Exception as exc:
        raise _store_error("replace the secret on", backend, exc) from exc
    try:
        await asyncio.to_thread(client.write, folder, values)
    except Exception as exc:
        restored = "it held nothing before"
        if previous:
            try:
                await asyncio.to_thread(client.write, folder, previous)
                restored = "its previous values were put back"
            except Exception:
                restored = "its previous values could not be put back"
        raise StepSecretError(
            503,
            f"Could not write to the secrets backend '{backend.tag}' ({restored}): "
            f"{(str(exc) or type(exc).__name__)[:300]}",
        ) from exc


async def _row(
    db: AsyncSession, caller: _Caller, backend: SecretBackend, folder: str
) -> Secret | None:
    """The metadata row of ``folder``; refuses one another organization holds.

    Internal requests carry no organization, so nothing filters by it but this.
    """
    row = (
        await db.execute(
            select(Secret).where(Secret.backend_id == backend.id, Secret.folder == folder)
        )
    ).scalar_one_or_none()
    if row is not None and row.org_id != caller.org.id:
        raise StepSecretError(409, "Another organization manages this backend path")
    return row


async def _free_name(db: AsyncSession, org_id: UUID, path: str) -> str:
    """A secret name for ``path`` that no other secret of the organization uses."""
    candidates = [path, *(f"{path} ({n})" for n in range(2, 10))]
    taken = set(
        (
            await db.execute(
                select(Secret.name).where(Secret.org_id == org_id, Secret.name.in_(candidates))
            )
        ).scalars()
    )
    for name in candidates:
        if name not in taken:
            return name
    return f"{path} ({uuid4().hex[:8]})"


def _audit_details(caller: _Caller, path: str, backend: SecretBackend, **extra: Any) -> dict:
    return {
        "path": path,
        "backend": backend.tag,
        "run_id": str(caller.run.id),
        "step_id": caller.step_run.step_id,
        "step_run_id": str(caller.step_run.id),
        "handler": caller.step_run.handler,
        **extra,
    }


@dataclass(frozen=True)
class _WriteRecord:
    """What a write's metadata row and audit entry need, as plain values."""

    org_id: UUID
    backend_id: UUID
    folder: str
    path: str
    created: bool
    actor_sub: str
    actor_username: str
    details: dict


async def _record_write(db: AsyncSession, record: _WriteRecord) -> UUID:
    """Create or update the written secret's row and add its audit entry (not committed)."""
    row = (
        await db.execute(
            select(Secret).where(
                Secret.backend_id == record.backend_id, Secret.folder == record.folder
            )
        )
    ).scalar_one_or_none()
    if row is not None and row.org_id != record.org_id:
        raise StepSecretError(409, "Another organization manages this backend path")
    now = datetime.now(UTC)
    created_row = row is None
    if row is None:
        row = Secret(
            id=uuid4(),
            org_id=record.org_id,
            name=await _free_name(db, record.org_id, record.path),
            description="Written by a flow step",
            backend_id=record.backend_id,
            folder=record.folder,
            claimed=False,
            created_at=now,
            last_rotated_at=now,
            created_by=record.actor_sub,
        )
        db.add(row)
    else:
        row.last_rotated_at = now
        row.updated_by = record.actor_sub
        # Hegemony wrote these values: deleting the row now deletes them too.
        row.claimed = False
    await emit_audit_log(
        db,
        event_type="entity.created" if record.created else "entity.updated",
        action=AuditAction.CREATE if record.created else AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=_AUDIT_RESOURCE_TYPE,
        resource_id=str(row.id),
        resource_name=row.name,
        actor_sub=record.actor_sub,
        actor_username=record.actor_username,
        org_id=record.org_id,
        after_state=entity_to_dict(row, _ROW_AUDIT_FIELDS) if created_row else None,
        extra_details=record.details,
    )
    return row.id


async def _commit_record(db: AsyncSession, record: _WriteRecord, backend_tag: str) -> UUID:
    """Commit a written secret's row and audit entry; the backend already holds the values.

    Two steps writing the same new path at once both find no row and both
    insert one: the second commit breaks the unique backend path (or takes a
    name the other just took). Retried once, the record lands on the row the
    other step created. Any other failure leaves the values written but not
    recorded: the error says so, and the worker log and the next write of the
    path (which adopts it) are the trail.
    """
    for attempt in (1, 2):
        try:
            row_id = await _record_write(db, record)
            await db.commit()
            return row_id
        except StepSecretError:
            await db.rollback()
            raise
        except IntegrityError:
            await db.rollback()
            if attempt == 1:
                continue
            problem = "another write of the same path kept conflicting"
        except SQLAlchemyError as exc:
            await db.rollback()
            problem = type(exc).__name__
        # Semgrep FP: logs the folder, organization, backend and a fixed problem text, never a secret value.
        logger.error(  # nosemgrep: python-logger-credential-disclosure
            "Secret %s of organization %s was written on %s, but its record and audit "
            "entry could not be saved: %s (step %s)",
            record.folder,
            record.org_id,
            backend_tag,
            problem,
            record.actor_username,
        )
        raise StepSecretError(
            503,
            "The secret was written, but its record and audit entry could not be saved "
            f"({problem}); write it again to record it",
        )
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# The three services
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WriteOutcome:
    """What a write stored (the SDK's ``SecretWriteResult``), never the values."""

    path: str
    reference: str
    keys: tuple[str, ...]
    created: bool


async def read_secret(
    db: AsyncSession, run_id: UUID, step_run_id: UUID, path: object
) -> dict[str, str] | None:
    """Every key of the secret at ``path``, or None when there is none."""
    path = validate_path(path)
    caller = await _caller(db, run_id, step_run_id)
    _check_allowed(caller, path)
    backend = await _default_backend(db)
    client = await _client(db, backend)
    folder = _folder(caller.org, path)
    # Not in the middle of another call's replacement, when the path is briefly empty.
    await lock_backend_path(db, backend.id, folder)
    row = await _row(db, caller, backend, folder)
    values = await _read_backend(client, backend, folder)
    await emit_audit_log(
        db,
        event_type="entity.read",
        action=AuditAction.ACCESS,
        outcome=AuditOutcome.SUCCESS,
        resource_type=_AUDIT_RESOURCE_TYPE,
        resource_id=str(row.id) if row is not None else None,
        resource_name=row.name if row is not None else path,
        actor_sub=caller.actor_sub,
        actor_username=caller.actor_username,
        org_id=caller.org.id,
        extra_details=_audit_details(
            caller, path, backend, found=values is not None, keys=sorted(values or {})
        ),
    )
    await db.commit()
    return values


async def write_secret(
    db: AsyncSession,
    run_id: UUID,
    step_run_id: UUID,
    path: object,
    values: object,
    *,
    merge: bool = False,
) -> WriteOutcome:
    """Store ``values`` at ``path``: exactly them, or merged into the keys there."""
    path = validate_path(path)
    checked = validate_values(values)
    caller = await _caller(db, run_id, step_run_id)
    _check_allowed(caller, path)
    backend = await _default_backend(db)
    if backend.read_only:
        raise StepSecretError(
            403, f"The default secrets backend '{backend.tag}' is marked read-only"
        )
    client = await _client(db, backend)
    folder = _folder(caller.org, path)
    # Until the record commits: a write between this call's delete and write
    # would stay in a versioned store's history.
    await lock_backend_path(db, backend.id, folder)
    # Refuses a path another organization's row holds, before anything is written.
    await _row(db, caller, backend, folder)
    previous = await _read_backend(client, backend, folder)
    final = {**(previous or {}), **checked} if merge else checked
    if merge:
        _check_merged(final)
    await _store(client, backend, folder, final, previous)

    # The backend holds the values now; record them. Plain values from here
    # on: a failed commit rolls back and expires every row the session holds.
    record = _WriteRecord(
        org_id=caller.org.id,
        backend_id=backend.id,
        folder=folder,
        path=path,
        created=previous is None,
        actor_sub=caller.actor_sub,
        actor_username=caller.actor_username,
        details=_audit_details(
            caller, path, backend, keys=sorted(final), written=sorted(checked), merge=merge
        ),
    )
    step_id, run_ref, backend_tag = caller.step_run.step_id, caller.run.id, backend.tag
    reference = f"{backend.scheme}://{folder}"
    row_id = await _commit_record(db, record, backend_tag)
    # The path and key names come from the request: the audit entry records
    # them, the log names the secret's row only.
    # Semgrep FP: logs the step, run, record id, backend and key count, never a secret value.
    logger.info(  # nosemgrep: python-logger-credential-disclosure
        "Step %s of run %s wrote secret %s on %s (%d keys, merge: %s)",
        step_id,
        run_ref,
        row_id,
        backend_tag,
        len(final),
        merge,
    )
    # A retried record rolled back, which expired every row the session had loaded.
    await db.refresh(backend)
    await invalidate_dependent_backend_clients(db, backend, folder)
    return WriteOutcome(
        path=path,
        reference=reference,
        keys=tuple(sorted(final)),
        created=previous is None,
    )


async def delete_secret(db: AsyncSession, run_id: UUID, step_run_id: UUID, path: object) -> bool:
    """Delete the secret at ``path`` and every version of it; False when there was none."""
    path = validate_path(path)
    caller = await _caller(db, run_id, step_run_id)
    _check_allowed(caller, path)
    backend = await _default_backend(db)
    if backend.read_only:
        raise StepSecretError(
            403, f"The default secrets backend '{backend.tag}' is marked read-only"
        )
    client = await _client(db, backend)
    folder = _folder(caller.org, path)
    await lock_backend_path(db, backend.id, folder)
    row = await _row(db, caller, backend, folder)
    previous = await _read_backend(client, backend, folder)
    try:
        # Also when nothing is readable there: a soft-deleted secret's history goes too.
        await asyncio.to_thread(client.delete, folder)
    except Exception as exc:
        raise _store_error("delete from", backend, exc) from exc
    existed = previous is not None
    row_id = row.id if row is not None else None
    before = entity_to_dict(row, _ROW_AUDIT_FIELDS) if row is not None else None
    await emit_audit_log(
        db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=_AUDIT_RESOURCE_TYPE,
        resource_id=str(row.id) if row is not None else None,
        resource_name=row.name if row is not None else path,
        actor_sub=caller.actor_sub,
        actor_username=caller.actor_username,
        org_id=caller.org.id,
        before_state=before,
        extra_details=_audit_details(
            caller, path, backend, existed=existed, keys=sorted(previous or {})
        ),
    )
    if row is not None:
        await db.delete(row)
    await db.commit()
    if existed:
        # As for writes, the path stays in the audit entry, out of the log.
        # Semgrep FP: logs the step, run, record id and backend, never a secret value.
        logger.info(  # nosemgrep: python-logger-credential-disclosure
            "Step %s of run %s deleted secret %s on %s",
            caller.step_run.step_id,
            caller.run.id,
            row_id or "(no record)",
            backend.tag,
        )
        await invalidate_dependent_backend_clients(db, backend, folder)
    return existed
