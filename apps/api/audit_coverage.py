# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Route audit-coverage registry.

``audit_coverage.yaml`` classifies every mutating API route (POST, PUT,
PATCH, DELETE) as ``audited``, ``exempt`` (nothing durable changes, or
another record is authoritative), or a ``known_gaps`` entry that names the
change closing it. The registry is the audit analogue of
:mod:`apps.api.auth.permissions`: one reviewable file, loaded once at import
time, enforced both ways by ``tests/api/audit/test_audit_coverage.py`` and
rendered into ``docs/reference/audit-events.md``.

Design principles mirror the permission registry:

1. Explicit over implicit: a route missing from the file fails the suite.
2. No dead entries: an entry for a route that no longer exists fails too.
3. Reasons are mandatory wherever a route is not audited.
4. Easy to audit: the file is the backlog, in the open.

See ``docs/development/audit-logging.md``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml

CoverageStatus = Literal["audited", "exempt", "known_gaps"]

COVERAGE_SECTIONS: tuple[CoverageStatus, ...] = ("audited", "exempt", "known_gaps")
SNAPSHOT_KINDS: tuple[str, ...] = ("before", "after", "both", "none", "mixed")
MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
#: Methods an ``audited`` entry may use beyond the mutating ones. A read route that
#: changes durable state as a side effect (the object-types listing adopting a refreshed
#: shared schema) is registered so the emitter gate covers it; the completeness gate
#: never demands a decision for a read, so this only ever adds coverage.
AUDITED_READ_METHODS: frozenset[str] = frozenset({"GET"})

#: Functions the static reachability gate treats as "this route is audited".
#: Every entry must itself reach ``emit_audit_log`` (asserted by the gate), so
#: a renamed wrapper cannot silently stop being a terminal.
AUDIT_EMITTERS: frozenset[str] = frozenset(
    {
        "apps.api.audit.emit_audit_log",
        "apps.api.audit.emit_audit_log_now",
        "apps.api.routers.flows.git._emit_flow_git_audit_log",
        "apps.api.routers.config_exchange._emit_config_exchange_audit_logs",
        "apps.api.services.sync.platform.engine.audit._emit_sync_operation_audit",
        "apps.api.services.approvals_audit.emit_approval_audit",
    }
)

_PATH_PARAM_RE = re.compile(r"\{[^}]*\}")
_DOTTED_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")
_AUDITED_KEYS = {"route", "resource_type", "actions", "snapshot", "emitter", "also_records"}
_REASON_KEYS = {"route", "reason"}


@dataclass(frozen=True)
class RouteAuditPolicy:
    """One registry entry: the audit decision for a mutating route.

    Attributes:
        method: HTTP method, upper case.
        path: FastAPI-style path pattern as declared on the router.
        status: ``audited`` | ``exempt`` | ``known_gaps``.
        resource_type: Primary ``AuditResourceType`` value (audited only).
        also_records: Further resource types the route may record. A route
            whose failure path names a different object than its success
            path — a skipped schedule occurrence records the schedule,
            because there is no run — declares the second one here rather
            than leaving the reference telling half the story.
        actions: ``AuditAction`` values the route may record (audited only).
        snapshot: Which states the entry records: before/after/both/none, or
            mixed when entries emitted by the route have different snapshot shapes.
        emitter: Optional dotted name the reachability gate treats as terminal.
        reason: Why the route is exempt or still a gap (non-audited only).
    """

    method: str
    path: str
    status: CoverageStatus
    resource_type: str | None = None
    also_records: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    snapshot: str | None = None
    emitter: str | None = None
    reason: str | None = None

    @property
    def route(self) -> str:
        """``METHOD /path`` as written in the registry."""
        return f"{self.method} {self.path}"

    @property
    def key(self) -> str:
        """Lookup key with path parameters wildcarded (see :func:`normalize_route`)."""
        return normalize_route(self.method, self.path)


def normalize_route(method: str, path: str) -> str:
    """Key a route by method and path with ``{param}`` names wildcarded.

    Parameter naming is not the subject of the registry, so ``/runs/{run_id}``
    and ``/runs/{id}`` are the same route.
    """
    return f"{method.upper()} {_PATH_PARAM_RE.sub('{}', path)}"


def _parse_route(entry: Any, section: str) -> tuple[str, str]:
    if not isinstance(entry, str):
        raise ValueError(f"audit_coverage.yaml [{section}]: route must be a string, got {entry!r}")
    parts = entry.strip().split(maxsplit=1)
    if len(parts) != 2:
        raise ValueError(f"audit_coverage.yaml [{section}]: invalid route entry {entry!r}")
    method, path = parts[0].upper(), parts[1].strip()
    allowed = MUTATING_METHODS | (AUDITED_READ_METHODS if section == "audited" else frozenset())
    if method not in allowed:
        raise ValueError(
            f"audit_coverage.yaml [{section}]: {entry!r} uses {method}; only mutating "
            f"methods ({', '.join(sorted(MUTATING_METHODS))}) belong in the registry"
            + (
                f", or a read ({', '.join(sorted(AUDITED_READ_METHODS))}) that is audited "
                "for a side effect"
                if section == "audited"
                else ""
            )
        )
    if not path.startswith("/"):
        raise ValueError(f"audit_coverage.yaml [{section}]: path must start with '/': {entry!r}")
    return method, path


def _parse_entry(raw: Any, section: CoverageStatus) -> RouteAuditPolicy:
    if not isinstance(raw, dict):
        raise ValueError(f"audit_coverage.yaml [{section}]: entries must be mappings, got {raw!r}")
    method, path = _parse_route(raw.get("route"), section)
    route = f"{method} {path}"
    keys = set(raw)
    if section == "audited":
        unknown = keys - _AUDITED_KEYS
        if unknown:
            raise ValueError(
                f"audit_coverage.yaml [{section}] {route}: unknown keys {sorted(unknown)}"
            )
        resource_type = raw.get("resource_type")
        if not isinstance(resource_type, str) or not resource_type.strip():
            raise ValueError(f"audit_coverage.yaml [audited] {route}: resource_type is required")
        actions = raw.get("actions")
        if (
            not isinstance(actions, list)
            or not actions
            or not all(isinstance(a, str) and a.strip() for a in actions)
        ):
            raise ValueError(
                f"audit_coverage.yaml [audited] {route}: actions must be a non-empty list"
            )
        snapshot = raw.get("snapshot")
        if snapshot not in SNAPSHOT_KINDS:
            raise ValueError(
                f"audit_coverage.yaml [audited] {route}: snapshot must be one of "
                f"{', '.join(SNAPSHOT_KINDS)}, got {snapshot!r}"
            )
        also_records = raw.get("also_records", [])
        if not isinstance(also_records, list) or not all(
            isinstance(value, str) and value.strip() for value in also_records
        ):
            raise ValueError(
                f"audit_coverage.yaml [audited] {route}: also_records must be a list of "
                "resource types"
            )
        if resource_type in also_records:
            raise ValueError(
                f"audit_coverage.yaml [audited] {route}: also_records repeats the primary "
                f"resource_type {resource_type!r}"
            )
        emitter = raw.get("emitter")
        if emitter is not None and (
            not isinstance(emitter, str) or not _DOTTED_NAME_RE.match(emitter)
        ):
            raise ValueError(
                f"audit_coverage.yaml [audited] {route}: emitter must be a dotted name"
            )
        return RouteAuditPolicy(
            method=method,
            path=path,
            status="audited",
            resource_type=resource_type,
            also_records=tuple(also_records),
            actions=tuple(actions),
            snapshot=snapshot,
            emitter=emitter,
        )
    unknown = keys - _REASON_KEYS
    if unknown:
        raise ValueError(f"audit_coverage.yaml [{section}] {route}: unknown keys {sorted(unknown)}")
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"audit_coverage.yaml [{section}] {route}: a reason is required")
    return RouteAuditPolicy(method=method, path=path, status=section, reason=reason.strip())


def load_audit_coverage(path: Path | None = None) -> list[RouteAuditPolicy]:
    """Parse the registry, validating shape, sections, and uniqueness.

    Args:
        path: Registry file; defaults to ``audit_coverage.yaml`` beside this module.

    Raises:
        ValueError: On any structural problem, naming the section and route.
    """
    yaml_path = path or Path(__file__).parent / "audit_coverage.yaml"
    with open(yaml_path, encoding="utf-8") as f:
        config = yaml.safe_load(f)
    return parse_audit_coverage(config)


def parse_audit_coverage(config: Any) -> list[RouteAuditPolicy]:
    """Validate a registry mapping (``audit_coverage.yaml``'s shape) into entries.

    Also takes an extension's ``audit_coverage``, which has the same shape.

    Raises:
        ValueError: On any structural problem, naming the section and route.
    """
    if not isinstance(config, dict):
        raise ValueError("audit_coverage.yaml: root must be a mapping of sections")
    unknown_sections = set(config) - set(COVERAGE_SECTIONS)
    if unknown_sections:
        raise ValueError(
            f"audit_coverage.yaml: unknown section(s) {sorted(unknown_sections)}; "
            f"expected {', '.join(COVERAGE_SECTIONS)}"
        )

    policies: list[RouteAuditPolicy] = []
    seen: dict[str, str] = {}
    for section in COVERAGE_SECTIONS:
        entries = config.get(section) or []
        if not isinstance(entries, list):
            raise ValueError(f"audit_coverage.yaml [{section}]: must be a list")
        for raw in entries:
            policy = _parse_entry(raw, section)
            if policy.key in seen:
                raise ValueError(
                    f"audit_coverage.yaml: {policy.route} appears in both "
                    f"'{seen[policy.key]}' and '{section}'"
                )
            seen[policy.key] = section
            policies.append(policy)
    return policies


def _merge_extension_policies(
    registry: dict[str, RouteAuditPolicy], extensions: list[Any]
) -> dict[str, RouteAuditPolicy]:
    """Add each extension's audit decisions, refusing an extension whose do not fit.

    An extension's ``audit_coverage`` classifies its own mutating routes; one
    that does not parse, or names a route the registry already classifies,
    takes the extension out of service (``refuse_extension``) and the others
    still merge. ``extensions`` are ``InstalledExtension`` values.
    """
    from packages.core.extensions import refuse_extension

    merged = dict(registry)
    for installed in extensions:
        extension = installed.extension
        if not extension.audit_coverage:
            continue
        try:
            policies = parse_audit_coverage(
                {section: list(entries) for section, entries in extension.audit_coverage.items()}
            )
        except (TypeError, ValueError) as exc:
            refuse_extension(extension.id, f"its audit decisions do not parse: {exc}")
            continue
        taken = sorted(policy.route for policy in policies if policy.key in merged)
        if taken:
            refuse_extension(
                extension.id, f"its audit decisions name routes already classified: {taken}"
            )
            continue
        merged.update((policy.key, policy) for policy in policies)
    return merged


@lru_cache(maxsize=1)
def _registry() -> dict[str, RouteAuditPolicy]:
    from packages.core.extensions import installed_extensions

    own = {policy.key: policy for policy in load_audit_coverage()}
    return _merge_extension_policies(own, installed_extensions())


def get_all_route_policies() -> list[RouteAuditPolicy]:
    """Every registry entry, in file order."""
    return list(_registry().values())


def get_route_policy(method: str, path: str) -> RouteAuditPolicy | None:
    """Look up the audit decision for a route (parameter names wildcarded)."""
    return _registry().get(normalize_route(method, path))


def iter_known_gaps() -> list[RouteAuditPolicy]:
    """Routes that change state and are not audited yet, in file order."""
    return [policy for policy in _registry().values() if policy.status == "known_gaps"]
