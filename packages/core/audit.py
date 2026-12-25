# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Framework-free audit log helpers.

Shared by the API write path (:mod:`apps.api.audit`) and the read model
(:mod:`apps.api.schemas`), so this module must not import FastAPI or
SQLAlchemy. It holds the parts of the audit contract that are pure data
rules: what an event type may look like, which snapshot keys are secrets,
how a field-level diff is computed, and how an entry's display name is
derived from its recorded state. The vocabulary itself lives in
:mod:`packages.core.enums` (``AuditAction``, ``AuditOutcome``,
``AuditResourceType``, ``AuditAuthMethod``). See
``docs/features/audit-log.md`` for the user-facing description.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection
from typing import Any

# ``<namespace>.<event>`` or ``<namespace>.<group>.<event>``; lower-case,
# digits and underscores only.
AUDIT_EVENT_TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){1,2}$")

# The first segment of every event type. A new namespace is a deliberate
# vocabulary change: add it here (and to the dev guide), not at a call site.
# Extensions declare namespaces of their own (``Extension.audit_namespaces``).
AUDIT_EVENT_NAMESPACES: frozenset[str] = frozenset(
    {
        "entity",
        "org",
        "user",
        "approval",
        "run",
        "schedule",
        "webhook",
        "notification",
        "platform_sync",
        "config_exchange",
        "permission",
        "api_token",
        "auth",
        "authz",
        "audit_log",
        "audit_stream",
    }
)

# Keys whose values never belong in an audit snapshot. Matching is by exact
# key or by suffix, never by substring: the resolver's substring rule
# (``packages.core.templates.resolver.redact_secrets_in_dict``) would erase
# ``access_config`` wholesale and hide the ``*_ref`` credential references an
# auditor needs to see change.
AUDIT_REDACTED_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passphrase",
        "secret",
        "secret_value",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "apikey",
        "private_key",
        "client_secret",
        "authorization",
        "credential",
        "credentials",
        "auth_header",
        "bearer",
    }
)
AUDIT_REDACTED_SUFFIXES: tuple[str, ...] = (
    "_password",
    "_passphrase",
    "_secret",
    "_token",
    "_api_key",
    "_private_key",
    "_credential",
    "_credentials",
)
# References and identifiers stay visible even when they mention a credential:
# ``password_ref`` is a template reference, ``token_prefix`` an identifier.
AUDIT_KEEP_SUFFIXES: tuple[str, ...] = ("_ref", "_id", "_hash", "_prefix", "_name")
AUDIT_REDACTION_MARKER = "***REDACTED***"

# Keys whose value is a map from caller-chosen names to values, where any
# value may be a credential. Redacting by key name cannot work inside one:
# the names come from the user, so ``Cookie`` and ``X-Vendor-Auth`` are as
# likely as ``Authorization``. The names stay visible — that a request sets
# ``X-API-Key`` is what an auditor needs — and every value is replaced.
AUDIT_OPAQUE_VALUE_MAP_KEYS: frozenset[str] = frozenset({"headers"})
AUDIT_OPAQUE_VALUE_MAP_SUFFIXES: tuple[str, ...] = ("_headers",)

# Attributes probed, in order, for a human-readable name of the object.
AUDIT_RESOURCE_NAME_ATTRS: tuple[str, ...] = (
    "name",
    "hostname",
    "slug",
    "title",
    "filename",
    "username",
    "display_name",
)


def is_valid_event_type(event_type: str, extra_namespaces: Collection[str] = ()) -> bool:
    """Return True when ``event_type`` matches the pattern and a known namespace.

    ``extra_namespaces`` adds namespaces beyond the platform's: the running
    extensions' own.
    """
    if not isinstance(event_type, str) or not AUDIT_EVENT_TYPE_PATTERN.match(event_type):
        return False
    namespace = event_type.split(".", 1)[0]
    return namespace in AUDIT_EVENT_NAMESPACES or namespace in extra_namespaces


def is_redacted_key(key: str) -> bool:
    """Decide whether a snapshot key holds a secret value.

    Keep-suffixes win over redaction rules so ``password_ref`` and
    ``secret_id`` survive; then exact keys and secret suffixes redact.
    """
    lowered = key.lower()
    if lowered.endswith(AUDIT_KEEP_SUFFIXES):
        return False
    return lowered in AUDIT_REDACTED_KEYS or lowered.endswith(AUDIT_REDACTED_SUFFIXES)


def is_opaque_value_map(key: str) -> bool:
    """Decide whether a key holds a map whose every value is secret-bearing."""
    lowered = key.lower()
    return lowered in AUDIT_OPAQUE_VALUE_MAP_KEYS or lowered.endswith(
        AUDIT_OPAQUE_VALUE_MAP_SUFFIXES
    )


def is_secret_change_path(path: str) -> bool:
    """Decide whether a dotted change path names a secret value.

    The leaf may be a secret by its own name, or it may sit inside an opaque
    value map (``config_json.headers.X-API-Key``), where the leaf name is
    caller-chosen and carries no signal at all.
    """
    segments = path.split(".")
    if is_redacted_key(segments[-1]):
        return True
    return any(is_opaque_value_map(segment) for segment in segments[:-1])


def redact_for_audit(data: Any) -> Any:
    """Return a deep copy of ``data`` with secret values replaced by the marker.

    A redacted key loses its whole value, nested or not; every other dict and
    list is walked. Scalars are returned as-is. The input is never mutated.
    """
    if isinstance(data, dict):
        redacted: dict[Any, Any] = {}
        for key, value in data.items():
            if isinstance(key, str) and is_redacted_key(key):
                redacted[key] = AUDIT_REDACTION_MARKER
            elif isinstance(key, str) and is_opaque_value_map(key) and isinstance(value, dict):
                redacted[key] = dict.fromkeys(value, AUDIT_REDACTION_MARKER)
            else:
                redacted[key] = redact_for_audit(value)
        return redacted
    if isinstance(data, list):
        return [redact_for_audit(item) for item in data]
    return data


#: How deep :func:`compute_changes` descends into nested objects before it
#: compares the remainder whole. Four levels reach every configuration shape
#: the API stores without walking an arbitrarily deep payload.
CHANGE_MAX_DEPTH = 4

#: Most leaf changes reported for one top-level field. A field that changed
#: more than this is reported whole instead, so one rewritten object cannot
#: turn into hundreds of entries.
CHANGE_MAX_LEAVES = 50


def is_value_digest(value: Any) -> bool:
    """Whether ``value`` is a :func:`digest_value` stand-in rather than real data."""
    return isinstance(value, dict) and set(value) == {"sha256", "bytes"}


def _leaf_changes(before: Any, after: Any, prefix: str, depth: int) -> dict[str, dict[str, Any]]:
    """Diff two values, descending into objects and naming leaves by path.

    Returns ``{}`` when the two are equal. Anything that is not a pair of
    plain objects — a list, a scalar, a digest, a type change — is one change
    at ``prefix``, because there is no smaller thing to point at.
    """
    if before == after:
        return {}
    both_objects = isinstance(before, dict) and isinstance(after, dict)
    descend = (
        both_objects
        and depth < CHANGE_MAX_DEPTH
        and not is_value_digest(before)
        and not is_value_digest(after)
    )
    if not descend:
        return {prefix: {"from": before, "to": after}}

    changes: dict[str, dict[str, Any]] = {}
    for key in sorted(set(before) | set(after)):
        changes.update(_leaf_changes(before.get(key), after.get(key), f"{prefix}.{key}", depth + 1))
        # A rewrite that touched everything reads better as one change than as
        # fifty, and keeps the entry inside its size budget. Checked inside the
        # loop so a large object stops being walked as soon as the answer is
        # settled, rather than after every leaf has been built and thrown away.
        if len(changes) > CHANGE_MAX_LEAVES:
            return {prefix: {"from": before, "to": after}}
    return changes


def compute_changes(
    before: dict[str, Any] | None, after: dict[str, Any] | None
) -> dict[str, dict[str, Any]]:
    """Field-level diff of two snapshots: ``{field: {"from": a, "to": b}}``.

    Only differing fields are listed, in sorted key order. Nested objects are
    descended into and their leaves named by path, so one changed key inside a
    configuration reads as ``config_json.smtp_host`` rather than as both
    objects side by side. A key present on one side only is reported with
    ``None`` on the other.

    Four things are reported whole rather than descended into: lists (a
    reordered list is one change, not one per element), a value that changed
    type, a digest standing in for a value too large to snapshot, and an
    object nested deeper than :data:`CHANGE_MAX_DEPTH` or whose rewrite
    produced more than :data:`CHANGE_MAX_LEAVES` leaves.

    A key containing a dot makes its path ambiguous with a nested one. That
    costs nothing here: the path is read, never parsed back.
    """
    before = before or {}
    after = after or {}
    changes: dict[str, dict[str, Any]] = {}
    for key in sorted(set(before) | set(after)):
        changes.update(_leaf_changes(before.get(key), after.get(key), key, 1))
    return changes


def redact_changes(changes: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Hide the values of a secret's change while keeping the fact that it changed.

    :func:`compute_changes` runs on the unredacted snapshots, because two
    redaction markers compare equal and a rotated credential would otherwise
    leave no trace at all. This puts the markers back afterwards, keyed on the
    last segment of the path — ``config_json.smtp_password`` is a secret,
    ``config_json.smtp_host`` is not — and walks any whole-object change for
    secrets nested inside it. A leaf inside an opaque value map counts as a
    secret whatever it is called, so ``config_json.headers.X-API-Key`` is
    marked even though nothing in that name says credential.
    """
    redacted: dict[str, dict[str, Any]] = {}
    for path, change in changes.items():
        leaf = path.rsplit(".", 1)[-1]
        if is_secret_change_path(path):
            # A side that was absent stays absent. Setting a credential for the
            # first time, rotating it, and clearing it are three different
            # events, and marking both sides would flatten them into one.
            redacted[path] = {
                key: (None if change.get(key) is None else AUDIT_REDACTION_MARKER)
                for key in ("from", "to")
            }
        elif is_opaque_value_map(leaf):
            # The change is reported at the map itself, not per entry — which
            # is the common case, since ``compute_changes`` only descends when
            # both sides are objects (adding or clearing a header map, or one
            # too deep or too wide to walk). Each side has to be redacted with
            # its key still attached: handing the bare map to
            # ``redact_for_audit`` strips the one name that identifies it as
            # opaque, and every value would pass through in cleartext.
            redacted[path] = {
                key: redact_for_audit({leaf: value}).get(leaf) for key, value in change.items()
            }
        else:
            redacted[path] = {key: redact_for_audit(value) for key, value in change.items()}
    return redacted


def derive_resource_name(details_json: Any) -> str | None:
    """Best-effort display name for an entry from its recorded state.

    Probes ``after`` then ``before`` for :data:`AUDIT_RESOURCE_NAME_ATTRS`.
    Used for rows written before ``resource_name`` was stored explicitly.
    """
    if not isinstance(details_json, dict):
        return None
    for snapshot_key in ("after", "before"):
        snapshot = details_json.get(snapshot_key)
        if not isinstance(snapshot, dict):
            continue
        for attr in AUDIT_RESOURCE_NAME_ATTRS:
            value = snapshot.get(attr)
            if isinstance(value, str) and value.strip():
                return value
    return None


def digest_value(value: Any) -> dict[str, Any]:
    """Stand in for a value too large to snapshot: its canonical-JSON digest and size.

    Keys are sorted and anything JSON cannot represent falls back to ``str``,
    so two equal values always digest the same and a changed one almost
    always digests differently — enough for a flow graph edit to show up in
    an entry's field-level changes without storing the graph. It is a change
    marker, not a cryptographic commitment to the value: two objects that
    differ only in something ``str`` renders identically would collide.
    """
    canonical = json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    return {"sha256": hashlib.sha256(canonical).hexdigest(), "bytes": len(canonical)}


#: Never digested by :func:`shrink_details`: without these an entry stops being
#: readable at all.
_DETAILS_KEPT = frozenset({"request", "truncated", "reason", "status_code", "operation"})

_STAND_IN_KEYS = frozenset({"truncated", "sha256", "bytes"})


def details_size(value: Any) -> int:
    """Bytes ``value`` takes as ASCII-only JSON, the most any JSON form of it needs."""
    return len(json.dumps(value, default=str))


def _is_stand_in(value: Any) -> bool:
    return isinstance(value, dict) and value.keys() == _STAND_IN_KEYS


def _stand_in(value: Any) -> dict[str, Any]:
    """The digest that replaces ``value`` in shortened details."""
    if _is_stand_in(value):
        # Already replaced once; a digest of the digest would describe nothing.
        return value
    return {"truncated": True, **digest_value(value)}


def _digest_heaviest(values: dict[str, Any], keys: list[str], excess: int) -> int:
    """Digest ``values[key]``, largest first, until ``excess`` bytes are saved.

    Returns the excess that is left. Values that are digests already are
    skipped. Stops at the first other value no larger than its digest, as
    replacing that one or any after it would save nothing.
    """
    sizes = {key: details_size(values[key]) for key in keys if not _is_stand_in(values[key])}
    for key in sorted(sizes, key=sizes.__getitem__, reverse=True):
        if excess <= 0:
            break
        stand_in = _stand_in(values[key])
        saved = sizes[key] - details_size(stand_in)
        if saved <= 0:
            break
        values[key] = stand_in
        excess -= saved
    return excess


def shrink_details(details: dict[str, Any], limit: int) -> dict[str, Any]:
    """Return a copy of an entry's details cut down towards ``limit`` bytes.

    Values give way to their digests until the details fit. The snapshots go
    first, because the field-level ``changes`` already say what moved between
    them; then the event-specific keys, largest first; then the values inside
    ``changes``, largest first, keeping the field names, because which fields
    changed is the last thing worth having; and only then ``changes`` itself.
    What is left can still be over the limit (very many keys, or a large value
    under a key that is never digested), so a caller with a hard limit checks.
    ``details`` itself is not modified.
    """
    shrunk = dict(details)
    for key in ("before", "after"):
        if key in shrunk:
            shrunk[key] = _stand_in(shrunk[key])

    own_keys = [
        key
        for key in shrunk
        if key not in _DETAILS_KEPT and key not in ("before", "after", "changes")
    ]
    excess = _digest_heaviest(shrunk, own_keys, details_size(shrunk) - limit)

    changes = shrunk.get("changes")
    if excess > 0 and isinstance(changes, dict) and changes:
        fields = dict(changes)
        excess = _digest_heaviest(fields, list(fields), excess)
        shrunk["changes"] = fields if excess <= 0 else _stand_in(changes)
    return shrunk
