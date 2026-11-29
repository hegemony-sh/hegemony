# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every platform setting, as the API process runs with it, for platform admins.

Reads the platform's :class:`Settings` and each installed extension's own
settings, and labels each value with where it came from. Secrets never leave
this module: their value and default are replaced by null, and only whether
they are set is reported. Any other text value has passwords inside URLs
replaced by ``***``.

The values are the API process's. A worker or the scheduler reads its own
environment and can differ; the values stored under Settings -> Platform
Configuration apply to every process (``packages.core.settings_overrides``).

It also stores those values: :func:`set_setting` and :func:`clear_setting`
validate and write ``platform_setting_overrides``, :func:`refresh_overrides`
applies what is stored to this process, and :func:`build_export` writes every
setting to a file, secrets masked.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field as dataclass_field
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from pydantic_core import PydanticUndefined
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import Settings, get_settings
from packages.core.settings_catalog import (
    ENV_ONLY_REASONS,
    GROUPS,
    env_var_names,
    is_secret_name,
    redact_credentials,
    render_annotation,
    render_constraints,
    setting_meta,
)
from packages.core.settings_overrides import (
    SettingsOverrideError,
    applied_overrides,
    apply_overrides,
    build_settings,
    overrides_fingerprint,
)
from packages.core.version import HEGEMONY_VERSION

from ..models import PlatformSettingOverride
from ..schemas import (
    PlatformConfigurationExport,
    PlatformConfigurationExportEntry,
    PlatformConfigurationResponse,
    PlatformSettingGroup,
    PlatformSettingRead,
    PlatformSettingSourceLiteral,
    PlatformSettingValue,
)

__all__ = [
    "NotEditableError",
    "SettingsOverrideError",
    "UnknownSettingError",
    "build_export",
    "build_platform_configuration",
    "clear_setting",
    "refresh_overrides",
    "set_setting",
    "stored_overrides",
]

logger = logging.getLogger(__name__)

# One refresh at a time per process, so a refresh that read the stored values
# before a commit cannot apply them after one that read them since.
_REFRESH_LOCK = asyncio.Lock()

_EXTENSION_ENV_ONLY_REASON = (
    "An extension reads its settings once, when the platform discovers it, "
    "so they come from the environment."
)

_UNLISTABLE_EXTENSION_NOTE = (
    "This extension's settings are not a Pydantic settings class, so they cannot be listed here."
)


def _json_value(value: Any) -> PlatformSettingValue:
    """A setting value as JSON can carry it."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return str(value)


#: A default that cannot be determined: a required field, or a default
#: factory that fails or needs the other fields' values.
_NO_DEFAULT = object()


def _default(field: Any) -> Any:
    """A field's default, calling its default factory, or ``_NO_DEFAULT``."""
    if field.default_factory is None:
        return _NO_DEFAULT if field.default is PydanticUndefined else field.default
    try:
        return field.get_default(call_default_factory=True, validated_data={})
    except Exception:
        return _NO_DEFAULT


def _source(
    settings: Any, name: str, env_vars: list[str], environ: Mapping[str, str]
) -> tuple[PlatformSettingSourceLiteral, str | None]:
    """Where a value came from, and the environment variable it was read from."""
    lowered = {key.lower(): key for key in environ}
    for env_var in env_vars:
        found = lowered.get(env_var.lower())
        if found is not None:
            return "environment", found
    if name in settings.model_fields_set:
        return "env_file", None
    return "default", None


@dataclass
class _Overrides:
    """The stored values, and what the environment alone gives, for one response."""

    rows: Mapping[str, PlatformSettingOverride] = dataclass_field(default_factory=dict)
    applied: Mapping[str, Any] = dataclass_field(default_factory=dict)
    environment: Callable[[], Settings | None] = lambda: None


def _shown(value: Any, *, secret: bool) -> PlatformSettingValue:
    """A value as the page shows it: null for a secret, URL passwords masked."""
    # Masked after conversion to JSON, so a URL object or a list of URLs is
    # masked as the text it is shown as.
    return None if secret else redact_credentials(_json_value(value))


def _setting(
    settings: Any,
    name: str,
    *,
    secret: bool,
    editable: bool,
    env_only_reason: str | None,
    security: bool,
    environ: Mapping[str, str],
    restart_required: bool = False,
    overrides: _Overrides | None = None,
) -> PlatformSettingRead:
    settings_class = type(settings)
    field = settings_class.model_fields[name]
    env_vars = env_var_names(settings_class, name)
    raw = getattr(settings, name)
    default = _default(field)
    source, source_env_var = _source(settings, name, env_vars, environ)
    environment_value: PlatformSettingValue = None
    stored_value: PlatformSettingValue = None
    pending_restart = False
    row = overrides.rows.get(name) if overrides is not None else None
    if row is not None:
        stored_value = _shown(row.value, secret=secret)
        # A restart-only setting keeps the value the process started with.
        pending_restart = restart_required and row.value != _json_value(raw)
    elif restart_required and overrides is not None:
        # Reset after the process started with a stored value: that value
        # keeps running until a restart brings back the environment's.
        environment = overrides.environment()
        if environment is not None:
            pending_restart = _json_value(getattr(environment, name)) != _json_value(raw)
            if pending_restart:
                # The value the restart brings back, for the page and its editor.
                environment_value = _shown(getattr(environment, name), secret=secret)
    if overrides is not None and name in overrides.applied:
        # Stored in the UI: it wins over the environment, which the page still
        # shows beside it.
        environment = overrides.environment()
        if environment is not None:
            environment_value = _shown(getattr(environment, name), secret=secret)
        source, source_env_var = "database", None
    return PlatformSettingRead(
        key=name,
        env_var=env_vars[0],
        env_var_aliases=env_vars[1:],
        type=render_annotation(field.annotation) + render_constraints(field),
        description=field.description or "",
        value=_shown(raw, secret=secret),
        default=(
            None if secret or default is _NO_DEFAULT else redact_credentials(_json_value(default))
        ),
        is_set=raw is not None and raw != "",
        # Without a known default there is nothing to differ from.
        differs_from_default=default is not _NO_DEFAULT and raw != default,
        source=source,
        source_env_var=source_env_var,
        secret=secret,
        editable=editable,
        env_only_reason=env_only_reason,
        security_sensitive=security,
        restart_required=restart_required,
        environment_value=environment_value,
        stored_value=stored_value,
        pending_restart=pending_restart,
        updated_at=row.updated_at if row is not None else None,
        updated_by=row.updated_by if row is not None else None,
    )


def _platform_groups(
    settings: Settings, environ: Mapping[str, str], overrides: _Overrides | None = None
) -> list[PlatformSettingGroup]:
    by_group: dict[str, list[PlatformSettingRead]] = {group_id: [] for group_id, _ in GROUPS}
    for name in Settings.model_fields:
        meta = setting_meta(name)
        by_group.setdefault(meta.group, []).append(
            _setting(
                settings,
                name,
                secret=meta.secret,
                editable=meta.editable,
                env_only_reason=ENV_ONLY_REASONS[meta.env_only] if meta.env_only else None,
                security=meta.security,
                environ=environ,
                restart_required=meta.restart_required,
                overrides=overrides,
            )
        )
    titles = dict(GROUPS)
    return [
        PlatformSettingGroup(id=group_id, title=titles.get(group_id, group_id), settings=items)
        for group_id, items in by_group.items()
        if items
    ]


def _extension_secret(field: Any, name: str) -> bool:
    extra = field.json_schema_extra
    if isinstance(extra, Mapping) and "secret" in extra:
        return bool(extra["secret"])
    return is_secret_name(name)


def _extension_groups(environ: Mapping[str, str]) -> list[PlatformSettingGroup]:
    from packages.core.extensions import installed_extensions

    groups: list[PlatformSettingGroup] = []
    for installed in sorted(installed_extensions(), key=lambda item: item.id):
        own = installed.settings
        if own is None:
            continue
        if not isinstance(own, BaseModel):
            # The extension contract only asks for a class. Without a Pydantic
            # model there is no field list, type, default or environment
            # variable to show, and nothing says which values are secret.
            groups.append(
                PlatformSettingGroup(
                    id=f"extension:{installed.id}",
                    title=f"Extension: {installed.extension.name}",
                    settings=[],
                    note=_UNLISTABLE_EXTENSION_NOTE,
                )
            )
            continue
        fields = type(own).model_fields
        groups.append(
            PlatformSettingGroup(
                id=f"extension:{installed.id}",
                title=f"Extension: {installed.extension.name}",
                settings=[
                    _setting(
                        own,
                        name,
                        secret=_extension_secret(field, name),
                        editable=False,
                        env_only_reason=_EXTENSION_ENV_ONLY_REASON,
                        security=False,
                        environ=environ,
                    )
                    for name, field in fields.items()
                ],
            )
        )
    return groups


def _environment_only() -> Settings | None:
    """The settings the environment and defaults alone give, or None if they fail."""
    try:
        return build_settings({})
    except SettingsOverrideError:
        logger.warning("The environment alone does not validate", exc_info=True)
        return None


def _overrides_view(rows: Mapping[str, PlatformSettingOverride] | None) -> _Overrides:
    applied = applied_overrides()
    cache: list[Settings | None] = []

    def environment() -> Settings | None:
        if not cache:
            cache.append(_environment_only())
        return cache[0]

    return _Overrides(rows=rows or {}, applied=applied, environment=environment)


def build_platform_configuration(
    settings: Settings | None = None,
    environ: Mapping[str, str] | None = None,
    rows: Mapping[str, PlatformSettingOverride] | None = None,
) -> PlatformConfigurationResponse:
    """Every platform and extension setting, secrets masked, by section.

    ``rows`` are the stored values (for who changed them and when); which
    ones are in force is what this process applied last.
    """
    settings = settings if settings is not None else get_settings()
    environ = environ if environ is not None else os.environ  # noqa: TID251 - shows where each setting came from
    overrides = _overrides_view(rows)
    return PlatformConfigurationResponse(
        groups=_platform_groups(settings, environ, overrides) + _extension_groups(environ),
        overrides_fingerprint=overrides_fingerprint(overrides.applied),
    )


# =============================================================================
# Stored values
# =============================================================================


class UnknownSettingError(LookupError):
    """No platform setting has this name."""


class NotEditableError(ValueError):
    """The setting exists but can only come from the environment."""


def _check_editable(key: str) -> None:
    if key not in Settings.model_fields:
        raise UnknownSettingError(key)
    meta = setting_meta(key)
    if not meta.editable or meta.secret:
        raise NotEditableError(
            ENV_ONLY_REASONS[meta.env_only]
            if meta.env_only
            else "A secret is never stored in the database."
        )


async def stored_overrides(db: AsyncSession) -> dict[str, PlatformSettingOverride]:
    """Every stored value, by setting name."""
    rows = (await db.execute(select(PlatformSettingOverride))).scalars().all()
    return {row.key: row for row in rows}


def _values(rows: Mapping[str, PlatformSettingOverride]) -> dict[str, Any]:
    return {key: row.value for key, row in rows.items()}


_MASKED_PASSWORD = ":***@"


def _unmasked(key: str, value: Any, previous: Any) -> Any:
    """``value`` with the password the page masked put back, when it was sent back masked.

    The page shows a password inside a URL as ``***``, and the edit dialog
    starts from what the page shows. Sent back as shown, the value keeps the
    stored password. A changed value that still holds ``***`` where a
    password goes is refused, so a masked password is never stored.
    """
    if not isinstance(value, str) or _MASKED_PASSWORD not in value:
        return value
    if isinstance(previous, str) and value == redact_credentials(previous):
        return previous
    raise SettingsOverrideError(
        {
            key: "The value holds a masked password (***). Type the password again, "
            "or leave the value as it was to keep the stored one."
        }
    )


async def set_setting(
    db: AsyncSession, key: str, value: Any, *, updated_by: str | None
) -> tuple[Any, bool, PlatformSettingOverride]:
    """Store ``value`` for ``key``, validated with every other stored value.

    Returns the value the setting had before, whether it was stored before,
    and the row; the caller audits and commits. Raises
    :class:`UnknownSettingError`, :class:`NotEditableError` or
    :class:`SettingsOverrideError`.
    """
    _check_editable(key)
    rows = await stored_overrides(db)
    values = _values(rows)
    previous_stored = key in rows
    previous = rows[key].value if previous_stored else _json_value(getattr(get_settings(), key))
    value = _unmasked(key, value, previous)
    values[key] = value
    candidate = build_settings(values)
    # Stored as the validated value ("30" for an int is stored as 30).
    normalized = _json_value(getattr(candidate, key))
    row = rows.get(key)
    if row is None:
        row = PlatformSettingOverride(key=key, value=normalized, updated_by=updated_by)
        db.add(row)
    else:
        row.value = normalized
        row.updated_by = updated_by
    await db.flush()
    return previous, previous_stored, row


async def clear_setting(db: AsyncSession, key: str) -> PlatformSettingOverride | None:
    """Remove the stored value for ``key``; the environment or default applies again.

    Returns the removed row, or None when nothing was stored. The rest of the
    stored values must still validate without it.
    """
    _check_editable(key)
    rows = await stored_overrides(db)
    row = rows.pop(key, None)
    if row is None:
        return None
    build_settings(_values(rows))
    await db.delete(row)
    await db.flush()
    return row


async def refresh_overrides(session_factory: Any, *, at_startup: bool = False) -> list[str]:
    """Apply the stored values to this process when they changed; return what changed.

    ``at_startup`` also applies the settings marked ``restart_required``; a
    later refresh leaves those as the process started with them. A
    combination that does not validate (an environment variable changed
    since, say) is logged and the values in force stay.
    """
    async with _REFRESH_LOCK:
        async with session_factory() as db:
            values = _values(await stored_overrides(db))
        if not at_startup and overrides_fingerprint(values) == overrides_fingerprint(
            applied_overrides()
        ):
            return []
        try:
            changed = apply_overrides(values, at_startup=at_startup)
        except SettingsOverrideError as exc:
            logger.error(
                "Stored platform settings do not validate; the values in force stay: %s",
                exc,
                extra={"action": "platform_settings_refresh_failed"},
            )
            return []
    if changed:
        logger.info(
            "Platform settings changed: %s",
            ", ".join(changed),
            extra={"action": "platform_settings_applied", "settings": changed},
        )
    return changed


# =============================================================================
# Export
# =============================================================================

EXPORT_FORMAT = "hegemony.platform-configuration"
EXPORT_VERSION = 1


def build_export(
    configuration: PlatformConfigurationResponse, *, exported_by: str | None
) -> PlatformConfigurationExport:
    """Every setting in a file: values as shown on the page, secrets never included."""
    entries = [
        PlatformConfigurationExportEntry(
            key=setting.key,
            section=group.id,
            env_var=setting.env_var,
            value=setting.value,
            secret=setting.secret,
            is_set=setting.is_set,
            source=setting.source,
            editable=setting.editable,
            importable=setting.editable and not setting.secret,
        )
        for group in configuration.groups
        for setting in group.settings
    ]
    return PlatformConfigurationExport(
        format=EXPORT_FORMAT,
        format_version=EXPORT_VERSION,
        platform_version=HEGEMONY_VERSION,
        exported_at=datetime.now(UTC),
        exported_by=exported_by,
        settings=entries,
    )
