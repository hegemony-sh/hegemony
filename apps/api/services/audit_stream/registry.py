# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The audit sink types the installed plugins register.

Plugins advertise ``register(registry)`` under the ``hegemony.audit_sinks``
entry-point group (``hegemony-audit-sink-sdk``). Unlike the notification
registry, which only keeps metadata because the worker sends, this one keeps
the callables too: the API's dispatcher calls ``send_batch`` and ``check``
itself. A preset keeps its ``build_config`` and borrows its base type's
transport, formats and batch limits.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from hegemony_audit_sink_sdk import (
    AUDIT_SINK_PLUGIN_ENTRY_POINT_GROUP,
    SDK_ABI_VERSION,
    BuildConfigFn,
    CheckFn,
    EventFormat,
    SendBatchFn,
)

from packages.core.plugin_loader import load_entry_point_plugins

_SINK_TYPE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")


@dataclass(frozen=True, slots=True)
class SinkTypeInfo:
    """A registered sink type: a transport, or a preset over one (``base_sink_type``)."""

    sink_type: str
    display_name: str
    description: str
    config_schema: dict[str, Any] = field(default_factory=dict)
    formats: tuple[str, ...] = ()
    send_batch: SendBatchFn | None = None
    check: CheckFn | None = None
    max_batch_events: int = 500
    max_batch_bytes: int = 1_000_000
    base_sink_type: str | None = None
    build_config: BuildConfigFn | None = None


class SinkTypeNotInstalled(LookupError):
    """No installed plugin provides the type, or a preset's base type.

    Its own class: a preset's ``build_config`` may raise ``KeyError``, also a
    ``LookupError``, whose message could carry the config it was handed.
    """


@dataclass(frozen=True, slots=True)
class ResolvedSink:
    """What the dispatcher sends through: the transport and the config it takes."""

    transport: SinkTypeInfo
    config: dict[str, Any]


_TYPES: dict[str, SinkTypeInfo] = {}
_loaded = False
_lock = Lock()


def _check_name(sink_type: str) -> None:
    if not sink_type or not set(sink_type) <= _SINK_TYPE_CHARS:
        raise ValueError(
            f"Audit sink type {sink_type!r} must be lower-case letters, digits, '_' or '-'"
        )
    if sink_type in _TYPES:
        raise ValueError(f"Audit sink type already registered: {sink_type}")


def _schema(sink_type: str, config_schema: dict[str, Any] | None) -> dict[str, Any]:
    if config_schema is None:
        return {}
    if not isinstance(config_schema, dict):
        raise ValueError(f"Audit sink type '{sink_type}' must register config_schema as a dict")
    return dict(config_schema)


class AuditSinkRegistry:
    """The facade a plugin's ``register(registry)`` receives (``AuditSinkPluginRegistry``)."""

    api_version = SDK_ABI_VERSION

    def register_sink_type(
        self,
        *,
        sink_type: str,
        display_name: str,
        description: str,
        formats: Collection[str],
        send_batch: SendBatchFn,
        check: CheckFn | None = None,
        config_schema: dict[str, Any] | None = None,
        max_batch_events: int = 500,
        max_batch_bytes: int = 1_000_000,
    ) -> None:
        """Register a transport with its own ``send_batch``."""
        _check_name(sink_type)
        format_list = tuple(dict.fromkeys(formats))
        unknown = [name for name in format_list if name not in EventFormat.ALL]
        if not format_list or unknown:
            raise ValueError(
                f"Audit sink type '{sink_type}' must list known event formats, got {list(formats)!r}"
            )
        if max_batch_events < 1 or max_batch_bytes < 1:
            raise ValueError(f"Audit sink type '{sink_type}' must allow at least one event")
        _TYPES[sink_type] = SinkTypeInfo(
            sink_type=sink_type,
            display_name=display_name,
            description=description,
            config_schema=_schema(sink_type, config_schema),
            formats=format_list,
            send_batch=send_batch,
            check=check,
            max_batch_events=max_batch_events,
            max_batch_bytes=max_batch_bytes,
        )

    def register_preset(
        self,
        *,
        sink_type: str,
        display_name: str,
        description: str,
        base_sink_type: str,
        build_config: BuildConfigFn,
        config_schema: dict[str, Any] | None = None,
    ) -> None:
        """Register a preset that rewrites its config onto ``base_sink_type``."""
        _check_name(sink_type)
        _TYPES[sink_type] = SinkTypeInfo(
            sink_type=sink_type,
            display_name=display_name,
            description=description,
            config_schema=_schema(sink_type, config_schema),
            base_sink_type=base_sink_type,
            build_config=build_config,
        )


def ensure_loaded() -> None:
    """Load the installed audit sink plugins exactly once."""
    global _loaded
    if _loaded:
        return
    with _lock:
        if _loaded:
            return
        load_entry_point_plugins(
            AUDIT_SINK_PLUGIN_ENTRY_POINT_GROUP,
            AuditSinkRegistry(),
            kind="audit sink",
            registered_types=_TYPES,
        )
        _loaded = True


def get_sink_type(sink_type: str) -> SinkTypeInfo | None:
    """The registered type named ``sink_type``, or ``None``."""
    ensure_loaded()
    return _TYPES.get(sink_type)


def transport_of(info: SinkTypeInfo) -> SinkTypeInfo | None:
    """The transport a type sends through: itself, or a preset's base type."""
    if info.base_sink_type is None:
        return info
    base = get_sink_type(info.base_sink_type)
    if base is None or base.base_sink_type is not None:
        return None
    return base


def list_sink_types() -> list[SinkTypeInfo]:
    """Every registered type whose transport is installed, sorted by name."""
    ensure_loaded()
    return sorted(
        (info for info in _TYPES.values() if transport_of(info) is not None),
        key=lambda info: info.sink_type,
    )


def formats_of(info: SinkTypeInfo) -> tuple[str, ...]:
    """The event formats a type can carry (a preset carries its base type's)."""
    transport = transport_of(info)
    return transport.formats if transport is not None else ()


def resolve(sink_type: str, config: dict[str, Any]) -> ResolvedSink:
    """The transport for ``sink_type`` and the config to hand it.

    Raises :class:`SinkTypeNotInstalled` when the type, or a preset's base type, is not
    installed, and whatever a preset's ``build_config`` raises for a config it
    refuses.
    """
    info = get_sink_type(sink_type)
    if info is None:
        raise SinkTypeNotInstalled(f"Audit sink type '{sink_type}' is not installed")
    transport = transport_of(info)
    if transport is None:
        raise SinkTypeNotInstalled(
            f"Audit sink type '{sink_type}' needs '{info.base_sink_type}', which is not installed"
        )
    if info.build_config is None:
        return ResolvedSink(transport=transport, config=dict(config))
    return ResolvedSink(transport=transport, config=dict(info.build_config(dict(config))))


def reset_for_tests(types: dict[str, SinkTypeInfo] | None = None) -> None:
    """Replace the registered types (tests only); ``None`` reloads the plugins on next use."""
    global _loaded
    with _lock:
        _TYPES.clear()
        if types is not None:
            _TYPES.update(types)
        _loaded = types is not None
