# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform settings a platform admin changed in the UI, applied to a running process.

A platform admin can change an editable setting under Settings -> Platform
Configuration. The API stores the value in ``platform_setting_overrides``, and
a stored value wins over the environment variable. Every process (each API
replica, every worker, the scheduler) loads the stored values and applies them
here, while it runs:

- :func:`build_settings` validates the environment plus the stored values
  together, with every check of :class:`Settings` (cross-field ones too), so
  a value that cannot run is refused before it is stored or applied.
- :func:`apply_overrides` copies the editable settings of that validated
  result onto the process's settings object in place. Code that reads
  ``get_settings().<name>`` where it uses a setting, or holds the object
  itself, sees the new value at once. A setting read once at startup
  (``restart_required`` in the catalog) applies after a restart.

Only editable settings are applied, so an environment-only setting (a database
URL, a key, a per-host value such as ``worker_id``) is never touched, and a
removed stored value falls back to the environment or the default.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any

from .settings import Settings, get_settings
from .settings_catalog import (
    editable_setting_names,
    env_var_names,
    restart_required_setting_names,
)

__all__ = [
    "REFRESH_SECONDS",
    "SettingsOverrideError",
    "add_change_listener",
    "applied_overrides",
    "apply_log_level",
    "apply_overrides",
    "build_settings",
    "overrides_fingerprint",
]

logger = logging.getLogger(__name__)

#: How often each process looks for values changed in the UI.
REFRESH_SECONDS = 10

_lock = threading.Lock()
_applied: dict[str, Any] = {}
_listeners: list[Callable[[list[str]], None]] = []


def add_change_listener(listener: Callable[[list[str]], None]) -> None:
    """Call ``listener`` with the names of the settings that changed, after each apply.

    For a setting a process holds outside the settings object (the log level,
    say), so the process can re-apply it.
    """
    _listeners.append(listener)


def apply_log_level(changed: list[str]) -> None:
    """A change listener that re-applies ``log_level`` to the root logger."""
    if "log_level" in changed:
        logging.getLogger().setLevel(get_settings().log_level)


class SettingsOverrideError(ValueError):
    """Stored values that cannot be applied, with the reason per setting."""

    def __init__(self, problems: dict[str, str]) -> None:
        self.problems = problems
        super().__init__("; ".join(f"{key}: {reason}" for key, reason in problems.items()))


def _init_kwargs(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """The overrides as keyword arguments :class:`Settings` accepts.

    A field read through an alias (an older variable name it still accepts)
    takes its value under the alias, not the field name.
    """
    kwargs: dict[str, Any] = {}
    for key, value in overrides.items():
        field = Settings.model_fields[key]
        kwargs[env_var_names(Settings, key)[0] if field.validation_alias else key] = value
    return kwargs


def _problems_from(exc: Exception, keys: list[str]) -> dict[str, str]:
    """A validation error as ``{setting: reason}``, without the values given."""
    from pydantic import ValidationError

    if not isinstance(exc, ValidationError):
        return {"settings": str(exc)}
    problems: dict[str, str] = {}
    aliases = {env_var_names(Settings, key)[0].lower(): key for key in keys}
    for error in exc.errors(include_input=False, include_url=False):
        loc = [str(part) for part in error.get("loc", ())]
        name = loc[0] if loc else "settings"
        name = aliases.get(name.lower(), name)
        message = str(error.get("msg", "invalid value"))
        problems[name] = f"{problems[name]}; {message}" if name in problems else message
    return problems


def build_settings(overrides: Mapping[str, Any]) -> Settings:
    """The environment plus ``overrides``, validated together; the overrides win.

    Raises :class:`SettingsOverrideError` for a key that is not an editable
    setting, or when the combination does not validate.
    """
    editable = editable_setting_names()
    unknown = sorted(set(overrides) - editable)
    if unknown:
        raise SettingsOverrideError(
            {key: "not a setting that can be changed from the UI" for key in unknown}
        )
    try:
        return Settings(**_init_kwargs(overrides))
    except Exception as exc:
        raise SettingsOverrideError(_problems_from(exc, list(overrides))) from exc


def apply_overrides(
    overrides: Mapping[str, Any],
    target: Settings | None = None,
    *,
    at_startup: bool = False,
) -> list[str]:
    """Apply ``overrides`` to this process's settings, in place; return what changed.

    Validates first (see :func:`build_settings`); when that fails nothing is
    applied and :class:`SettingsOverrideError` is raised. A setting no longer
    overridden returns to its environment or default value.

    A setting marked ``restart_required`` in the catalog is applied only
    ``at_startup``, before the process reads it once for good. Later, while
    the process runs, it keeps the value it started with, so the part of the
    process built from it and the parts that read it again stay consistent.
    """
    global _applied
    candidate = build_settings(overrides)
    target = target if target is not None else get_settings()
    names = editable_setting_names()
    if not at_startup:
        names = names - restart_required_setting_names()
    changed: list[str] = []
    with _lock:
        for name in sorted(names):
            new = getattr(candidate, name)
            if getattr(target, name) != new:
                setattr(target, name, new)
                changed.append(name)
        _applied = dict(overrides)
    if changed:
        for listener in list(_listeners):
            try:
                listener(changed)
            except Exception:
                logger.warning("A settings change listener failed", exc_info=True)
    return changed


def applied_overrides() -> dict[str, Any]:
    """The stored values this process applied last."""
    with _lock:
        return dict(_applied)


def overrides_fingerprint(overrides: Mapping[str, Any]) -> str:
    """A short hash of ``overrides``, equal for equal values."""
    payload = json.dumps(dict(overrides), sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def reset_applied_for_tests() -> None:
    """Forget the applied overrides and listeners (tests only)."""
    global _applied
    with _lock:
        _applied = {}
    _listeners.clear()
