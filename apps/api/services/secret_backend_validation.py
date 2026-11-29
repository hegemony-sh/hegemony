# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared validation for secret backends and secret folders.

Both write paths into ``secrets_backends``/``secrets`` — the settings/secrets routers
and the platform-sync adapters — must enforce the same invariants (no plaintext
credentials, reserved/unique schemes, tier-0 reference rules, folder path safety).
The logic lives here, transport-agnostic: validators raise
:class:`SecretBackendValidationError` (or :class:`SecretBackendConflictError` for
uniqueness violations) and each caller maps that to its own error type
(``HTTPException`` in routers, ``PlatformSyncError`` in sync adapters).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING
from urllib.parse import unquote
from uuid import UUID

from sqlalchemy import select

from packages.core.audit import AUDIT_REDACTION_MARKER
from packages.core.secret_backends.registry import get_backend_type
from packages.core.templates import (
    RESERVED_SCHEMES,
    find_secret_ref_schemes,
    is_jinja_expression,
)

from ..models import SecretBackend

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# The auto-provisioned bootstrap backend; its config must stay env()/file()-only
# because other backends' configs may resolve through it (see tier-0 rules below).
INTERNAL_VAULT_TAG = "vault_internal"


# Stands in for a stored credential value that read and export responses must
# not return (a value saved before a field accepted references only).
CREDENTIAL_REDACTION_MARKER = AUDIT_REDACTION_MARKER


class SecretBackendValidationError(ValueError):
    """A secret-backend or folder payload violates a validation invariant."""


class SecretBackendConflictError(SecretBackendValidationError):
    """The payload conflicts with existing state (e.g. duplicate scheme)."""


# Patterns for placeholder validation. Both quote styles are accepted (via a
# backreference) to match the reference-scanning regexes — previously a
# double-quoted {{ env("X") }} was rejected here yet still counted as a
# reference by the delete/demote checks.
_JINJA_ENV_PATTERN = re.compile(
    r"^\{\{\s*env\(\s*(['\"])[A-Za-z_][A-Za-z0-9_]*\1"
    r"(?:\s*,\s*(['\"])(?P<default>[^'\"]*)\2)?\s*\)\s*\}\}$"
)
_JINJA_FILE_PATTERN = re.compile(r"^\{\{\s*file\(\s*(['\"])[A-Za-z0-9_.-]+\1\s*\)\s*\}\}$")
_JINJA_SECRET_PATTERN = re.compile(
    r"^\{\{\s*secret\(\s*(['\"])[a-zA-Z][a-zA-Z0-9_]*://[^'\"]+\1\s*\)\s*\}\}$"
)

# Static baseline of sensitive config fields that MUST use placeholder syntax (no
# plaintext secrets). Registered backend types extend this set with their schema
# properties marked ``x_secret_ref`` — see :func:`sensitive_config_fields` — so the
# baseline mainly protects configs whose type is unknown (e.g. plugin not loaded).
SENSITIVE_FIELDS_BASELINE = frozenset(
    {
        "token",
        "api_role_id",
        "api_secret_id",
        "secret_id",
        "role_id",
        "password",
        "worker_role_id",
        "worker_secret_id",
    }
)


def sensitive_config_fields(backend_type: str | None) -> frozenset[str]:
    """Config fields that must use placeholder syntax for ``backend_type``.

    Unions the static baseline with the type's ``config_schema`` properties marked
    ``x_secret_ref`` — the marker plugins already use to declare credential fields for
    the UI's secret picker — so out-of-tree backends (e.g. 1Password's
    ``connect_token``/``service_account_token``) get the no-plaintext policy without a
    host change. Unknown or unloaded types fall back to the baseline alone.
    """
    fields = set(SENSITIVE_FIELDS_BASELINE)
    info = get_backend_type(backend_type) if backend_type else None
    schema = info.config_schema if info is not None else None
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    if isinstance(properties, Mapping):
        for name, field_schema in properties.items():
            if isinstance(field_schema, Mapping) and field_schema.get("x_secret_ref"):
                fields.add(str(name))
    return frozenset(fields)


def is_valid_placeholder_template(value: str, *, allow_secret_refs: bool = True) -> bool:
    """True when ``value`` is exactly one valid placeholder expression.

    Accepts ``{{ env('VAR') }}``, ``{{ file('NAME') }}``, and — unless
    ``allow_secret_refs`` is off — ``{{ secret('scheme://path/key') }}``, in
    either quote style. The grammar for secret-backend configs, which are
    platform configuration; organization content uses
    :func:`is_secret_ref_template` instead.
    """
    if _JINJA_ENV_PATTERN.match(value) or _JINJA_FILE_PATTERN.match(value):
        return True
    return allow_secret_refs and bool(_JINJA_SECRET_PATTERN.match(value))


def is_sensitive_placeholder_template(value: str, *, allow_secret_refs: bool = True) -> bool:
    """True when ``value`` is a placeholder a credential field may hold.

    Same grammar as :func:`is_valid_placeholder_template`, except that an
    ``env()`` fallback must be empty: a literal fallback would store the
    credential itself in the backend config.
    """
    env_match = _JINJA_ENV_PATTERN.match(value)
    if env_match is not None:
        return not env_match.group("default")
    return is_valid_placeholder_template(value, allow_secret_refs=allow_secret_refs)


def is_secret_ref_template(value: str) -> bool:
    """True when ``value`` is exactly one ``{{ secret('scheme://path/key') }}`` expression.

    The credential grammar for organization content, which may not use the
    platform-only ``env()``/``file()`` helpers.
    """
    return bool(_JINJA_SECRET_PATTERN.match(value))


_BLOCK_DELIMITERS = (("{{", "}}"), ("{%", "%}"))


def _split_template_blocks(value: str) -> tuple[list[str], str]:
    """Return the ``{{ … }}``/``{% … %}`` blocks of ``value`` and the text outside them.

    Each block runs from its opener to the first closer of the same kind, as a
    lazy ``\\{\\{.*?\\}\\}|\\{%.*?%\\}`` match would, but in one linear pass.
    The next position of each opener is kept and searched again only once the
    scan has passed it, so no part of ``value`` is searched twice for the same
    opener (an opener that never occurs is searched for once).
    """
    blocks: list[str] = []
    outside: list[str] = []
    pos = 0
    # Once a closer no longer occurs after some point, no later opener of
    # that kind can be closed either.
    closable = {opener: True for opener, _ in _BLOCK_DELIMITERS}
    next_open = {opener: value.find(opener) for opener, _ in _BLOCK_DELIMITERS}
    while True:
        starts = []
        for opener, closer in _BLOCK_DELIMITERS:
            if not closable[opener]:
                continue
            if -1 < next_open[opener] < pos:
                next_open[opener] = value.find(opener, pos)
            if next_open[opener] != -1:
                starts.append((next_open[opener], opener, closer))
        if not starts:
            break
        start, opener, closer = min(starts)
        end = value.find(closer, start + len(opener))
        if end == -1:
            closable[opener] = False
            continue
        end += len(closer)
        outside.append(value[pos:start])
        blocks.append(value[start:end])
        pos = end
    outside.append(value[pos:])
    return blocks, "".join(outside)


# One whole template block that refers to a credential and does nothing else:
# {{ secret('...') }}, {{ vars.NAME }} or {{ vars['NAME'] }}. No filters, no
# fallbacks, no other expression -- anything more could carry the value itself.
_REFERENCE_BLOCK_PATTERN = re.compile(
    r"^\{\{\s*(?:secret\(\s*(['\"])[^'\"]+\1\s*\)"
    r"|vars\.[A-Za-z_][A-Za-z0-9_]*"
    r"|vars\[\s*(['\"])[A-Za-z_][A-Za-z0-9_]*\2\s*\])\s*\}\}$"
)


def is_reference_template(value: object, *, allow_text: bool = False) -> bool:
    """True when ``value`` refers to a credential instead of holding it.

    Every Jinja block must be exactly one ``secret('...')`` call or one ``vars``
    lookup, with no filter or fallback, so ``env()``/``file()`` are refused too
    (organization content). Without
    ``allow_text`` the value may hold nothing but such blocks; with it, plain
    text around them is kept (a templated URL such as
    ``telegram://{{ secret('…') }}@telegram``).
    """
    # No separate env()/file() scan: a block that calls them is not a bare
    # reference, and the block grammar below refuses it in the same pass.
    if not isinstance(value, str):
        return False
    blocks, outside = _split_template_blocks(value)
    if not blocks:
        return False
    if not all(_REFERENCE_BLOCK_PATTERN.match(block) for block in blocks):
        return False
    return allow_text or not outside.strip()


def validate_placeholder_refs(
    config: dict, *, backend_type: str | None = None, allow_secret_refs: bool = True
) -> None:
    """Validate placeholder syntax and sensitive field policy for backend config.

    Checks that:
    - Sensitive fields (token, secret_id, etc.) ONLY use Jinja templates, not plaintext,
      and an ``env()`` there has no literal fallback
    - Templates use valid {{ env('VAR') }}, {{ file('NAME') }}, or (when
      ``allow_secret_refs``) {{ secret('scheme://path/key') }} syntax

    ``backend_type`` extends the sensitive-field set with the type's
    ``x_secret_ref``-marked schema properties (see :func:`sensitive_config_fields`).

    ``allow_secret_refs=False`` is for tier-0 backends (the internal one): backends
    that other backends' configs may reference must themselves resolve with the builtin
    env/file resolvers alone — a secret() ref there would be a chicken-and-egg.
    Tier membership of referenced targets is checked separately by
    :func:`validate_tier0_secret_refs` (it needs the DB).

    Note:
    Runtime existence of env vars/files is not validated here. Secret resolution
    happens in the worker process and may differ from API runtime environment.

    Raises:
        SecretBackendValidationError: If template syntax is invalid or a sensitive
            field uses plaintext.
    """
    allowed = "{{ env('VAR_NAME') }}, {{ file('FILENAME') }}"
    if allow_secret_refs:
        allowed += ", or {{ secret('scheme://path/key') }}"

    sensitive_fields = sensitive_config_fields(backend_type)

    def is_placeholder(value: str) -> bool:
        """Check if value is a valid Jinja placeholder template."""
        return is_valid_placeholder_template(value, allow_secret_refs=allow_secret_refs)

    def validate_value(key: str, value: object) -> None:
        """Validate a config value, recursing into nested containers.

        Nested values inherit the nearest dict key for the sensitive-field check, so
        e.g. ``{"auth": {"token": "plaintext"}}`` is still caught.
        """
        if isinstance(value, dict):
            for nested_key, nested_value in value.items():
                validate_value(str(nested_key), nested_value)
            return
        if isinstance(value, list):
            for item in value:
                validate_value(key, item)
            return
        if not isinstance(value, str):
            return

        # Check if sensitive field - must use template syntax
        if key in sensitive_fields and not is_placeholder(value):
            raise SecretBackendValidationError(
                f"Sensitive field '{key}' must use Jinja template syntax "
                f"({allowed}), not plaintext values"
            )
        if key in sensitive_fields and not is_sensitive_placeholder_template(
            value, allow_secret_refs=allow_secret_refs
        ):
            raise SecretBackendValidationError(
                f"Sensitive field '{key}' must not set an env() fallback value; "
                "store the credential in the environment variable or a secrets file"
            )

        # Validate template syntax for values that look like Jinja expressions
        if is_jinja_expression(value) and not is_placeholder(value):
            raise SecretBackendValidationError(f"Invalid template in '{key}'. Use {allowed}")

    for key, value in config.items():
        validate_value(key, value)


def redact_sensitive_config(
    config: Mapping[str, object] | None, *, backend_type: str | None = None
) -> tuple[dict[str, object], list[str]]:
    """Return ``config`` with non-placeholder values in sensitive fields redacted.

    Configs saved before the stricter rules may still hold a literal
    ``env()`` fallback (or a plaintext value) in a credential field. Such rows
    keep working at run time, but read and export responses must not repeat
    the value: it becomes :data:`CREDENTIAL_REDACTION_MARKER`. Returns the
    copy and the dotted paths that were redacted. The input is not mutated.
    """
    sensitive_fields = sensitive_config_fields(backend_type)
    redacted_paths: list[str] = []

    def redact(key: str, path: str, value: object) -> object:
        if isinstance(value, Mapping):
            return {
                str(k): redact(str(k), f"{path}.{k}" if path else str(k), v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [redact(key, f"{path}[{i}]", item) for i, item in enumerate(value)]
        if (
            key in sensitive_fields
            and isinstance(value, str)
            and not is_sensitive_placeholder_template(value)
        ):
            redacted_paths.append(path)
            return CREDENTIAL_REDACTION_MARKER
        return value

    result = {str(k): redact(str(k), str(k), v) for k, v in (config or {}).items()}
    return result, redacted_paths


def validate_scheme_not_reserved(scheme: str, *, label: str = "Scheme") -> None:
    """Reject reserved schemes (``env``, ``file``, ``http``, ...) for ``scheme``.

    ``label`` names the offending field in the message ("Scheme" / "Backend tag").

    Raises:
        SecretBackendValidationError: If the scheme is reserved.
    """
    if scheme.lower() in RESERVED_SCHEMES:
        raise SecretBackendValidationError(
            f"{label} '{scheme}' is reserved. "
            f"Reserved schemes: {', '.join(sorted(RESERVED_SCHEMES))}"
        )


async def validate_scheme_unique(
    db: AsyncSession,
    scheme: str,
    exclude_id: UUID | None = None,
) -> None:
    """Ensure no other backend already uses ``scheme``.

    Duplicate schemes would silently shadow one another: secret refs address backends
    by scheme, and the worker's backend payload is keyed by it.

    Raises:
        SecretBackendConflictError: If another backend uses the scheme.
    """
    query = select(SecretBackend).where(SecretBackend.scheme == scheme)
    if exclude_id:
        query = query.where(SecretBackend.id != exclude_id)

    existing = await db.execute(query)
    if existing.scalar_one_or_none():
        raise SecretBackendConflictError(f"Scheme '{scheme}' is already in use by another backend")


async def validate_tier0_secret_refs(
    db: AsyncSession,
    config: dict,
    *,
    own_scheme: str,
    missing_ok: bool = False,
) -> None:
    """Ensure every secret() ref in ``config`` targets an enabled tier-0 backend.

    Tier 0 = a backend whose own config contains no secret() refs (it resolves with
    env/file alone). Restricting references to tier-0 targets makes dependency cycles
    impossible by construction — including self-references, since a config containing
    the ref is by definition not tier 0.

    ``missing_ok`` tolerates refs to schemes with no backend row yet — platform-sync
    imports apply backends one at a time, so a tier-1 config may legitimately arrive
    before its tier-0 target within the same bundle. Targets that DO exist are always
    fully checked.

    Raises:
        SecretBackendValidationError: If a ref targets an unknown scheme (unless
            ``missing_ok``), a disabled backend, this backend itself, or a backend
            that is not tier 0.
    """
    schemes = find_secret_ref_schemes(config)
    if not schemes:
        return

    for scheme in sorted(schemes):
        if scheme == own_scheme:
            raise SecretBackendValidationError(
                f"Backend config cannot reference its own scheme '{scheme}'"
            )
        result = await db.execute(select(SecretBackend).where(SecretBackend.scheme == scheme))
        target = result.scalar_one_or_none()
        if target is None:
            if missing_ok:
                continue
            raise SecretBackendValidationError(
                f"Config references unknown secret backend scheme '{scheme}'"
            )
        if not target.enabled:
            raise SecretBackendValidationError(
                f"Config references disabled secret backend '{target.tag}'"
            )
        if find_secret_ref_schemes(target.config or {}):
            raise SecretBackendValidationError(
                f"Config can only reference bootstrap backends whose own config uses "
                f"env()/file() exclusively; backend '{target.tag}' ('{scheme}') itself "
                "contains secret() references"
            )


async def scheme_referenced_by_other_backend_configs(
    db: AsyncSession,
    scheme: str,
    *,
    exclude_id: UUID | None,
) -> str | None:
    """Return the tag of another enabled backend whose config references ``scheme``."""
    pattern = secret_reference_pattern(scheme)
    query = select(SecretBackend).where(SecretBackend.enabled.is_(True))
    if exclude_id is not None:
        query = query.where(SecretBackend.id != exclude_id)
    result = await db.execute(query)
    for other in result.scalars():
        if contains_secret_reference(other.config or {}, pattern):
            return other.tag
    return None


def secret_reference_pattern(backend_scheme: str) -> re.Pattern[str]:
    """Regex matching a full quoted ``{{ secret('scheme://...') }}`` expression."""
    scheme = re.escape(backend_scheme)
    return re.compile(
        r"\{\{\s*secret\(\s*(['\"])" + scheme + r"://[^'\"]+\1\s*\)"
        r"(?:\s*\|\s*[A-Za-z_][A-Za-z0-9_]*(?:\([^{}]*\))?)*\s*\}\}"
    )


def contains_secret_reference(value: object, reference_pattern: re.Pattern[str]) -> bool:
    """Return True if a nested JSON-compatible value contains a secret() ref."""
    if isinstance(value, str):
        return reference_pattern.search(value) is not None
    if isinstance(value, dict):
        return any(contains_secret_reference(item, reference_pattern) for item in value.values())
    if isinstance(value, list):
        return any(contains_secret_reference(item, reference_pattern) for item in value)
    return False


def escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def validate_folder_security(folder: str) -> None:
    """Reject folder paths with traversal/absolute/control sequences.

    These are the security-critical checks shared by every folder acceptance path
    (create, claim, platform-sync import). Charset/depth conventions for
    Hegemony-generated folders are stricter and enforced only by the create endpoint.

    Raises:
        SecretBackendValidationError: If the folder is unsafe.
    """
    decoded = unquote(folder)
    if "\x00" in decoded:
        raise SecretBackendValidationError("Invalid folder: null bytes not allowed")
    if "\\" in decoded:
        raise SecretBackendValidationError("Invalid folder: backslashes not allowed")
    if decoded.startswith("/"):
        raise SecretBackendValidationError("Invalid folder: use relative path (no leading slash)")
    if ".." in decoded:
        raise SecretBackendValidationError("Invalid folder: path traversal not allowed")
    if "//" in decoded:
        raise SecretBackendValidationError("Invalid folder: double slashes not allowed")


def is_unscoped_secret_folder(folder: str) -> bool:
    """True when ``folder`` is outside the ``orgs/`` namespace.

    Any casing of the first segment counts as the namespace, as it does for
    the runtime resolver, so a folder such as ``ORGS/<slug>/…`` is never taken
    for a custom layout.
    """
    return folder.strip("/").split("/", 1)[0].lower() != "orgs"


def is_foreign_org_secret_namespace(folder: str, org_slug: str, *, org_is_default: bool) -> bool:
    """True when ``folder`` is not organization ``org_slug``'s to use.

    Secret backends are shared across tenants, so the path is the only thing
    keeping one org's secret values away from another org. Two kinds of folder
    are foreign:

    - a path under a *different* org's ``orgs/<other-slug>/`` prefix;
    - a path outside ``orgs/`` (a custom layout, such as a 1Password
      ``vault/item``), unless the org is the default organization, which
      owns those paths. Pass ``org_is_default`` from
      :func:`packages.core.tenancy.is_default_org`.

    Shared by the interactive create/claim endpoints, backend discovery and
    the config-exchange / platform-sync import adapter so all enforce the
    confinement the runtime ``secret()`` resolver applies
    (:func:`packages.core.templates.validate_org_secret_path`).
    """
    if is_unscoped_secret_folder(folder):
        return not org_is_default
    normalized = folder.strip("/")
    return not (normalized == f"orgs/{org_slug}" or normalized.startswith(f"orgs/{org_slug}/"))
