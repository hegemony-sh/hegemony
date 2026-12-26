# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Step-handler registry with entry-point plugin loading.

A step handler implements the work one flow step performs (run CLI commands,
launch a container, stage an upgrade image, …). Handler *types* are pluggable:
out-of-tree wheels register under the ``hegemony.step_handlers`` entry-point
group, each exposing a ``register(registry)`` callable that calls
:meth:`StepHandlerRegistry.register_handler_type` with a handler class. The
host's in-tree handlers register through the same functions via the worker's
``@register_handler`` decorator.

The registry stores handler classes plus metadata derived from class attributes
(duck-typed — this module never imports the worker's ``BaseHandler`` or a plugin
SDK): ``handler_id``, ``supported_kinds``, ``display_name``/``description``/
``category``, ``targeting``, ``hidden``, and a JSON ``config_schema`` computed
from the class's pydantic ``config_model``. The worker resolves handler
instances for step execution through :func:`build_handler`; the API serves
handler metadata for the flow editor from :func:`list_handler_types`.
Mirrors the secret-backend/notification registries.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from threading import RLock
from typing import Any, cast

from packages.core.frozen import deep_freeze
from packages.core.plugin_loader import load_entry_point_plugins

logger = logging.getLogger(__name__)

# Will be mirrored by ``hegemony_step_handler_sdk.STEP_HANDLER_ENTRY_POINT_GROUP``.
STEP_HANDLER_ENTRY_POINT_GROUP = "hegemony.step_handlers"
# Plugin registration ABI; will mirror ``hegemony_step_handler_sdk.SDK_ABI_VERSION``.
STEP_HANDLER_API_VERSION = 1
#: Time a step gets past its handler's own time limit (the SDK's
#: ``run_timeout_margin_seconds`` default) to save its output and report back.
DEFAULT_RUN_TIMEOUT_MARGIN_SECONDS = 60


@dataclass(frozen=True, slots=True)
class StepHandlerTypeInfo:
    """Metadata + implementation class for a registered step-handler type."""

    handler_id: str
    display_name: str
    description: str
    category: str
    # StepKind values as plain strings (e.g. "CHECK"), host- and SDK-enum agnostic.
    supported_kinds: tuple[str, ...]
    # {"roles": bool, "ips": bool, "multi_role": bool} — editor targeting support.
    targeting: Mapping[str, bool]
    # Hidden handlers stay registered and executable (existing flow definitions
    # keep resolving) but are omitted from editor pickers — internal handlers.
    hidden: bool
    # Built-in step timeout declared by the handler (see the SDK attribute);
    # None for handlers predating the field or without long-running semantics.
    default_timeout_seconds: int | None = None
    # Config field holding the handler's own overall time limit in seconds
    # (the SDK's ``run_timeout_field``, e.g. container.run's
    # ``timeout_seconds``); the engine raises the step timeout to that limit
    # plus ``run_timeout_margin_seconds``. None for handlers without one or
    # predating the attribute.
    run_timeout_field: str | None = None
    run_timeout_margin_seconds: int = DEFAULT_RUN_TIMEOUT_MARGIN_SECONDS
    # Whether the handler launches step containers on the sandbox (the SDK's
    # ``container_backed``): its steps get container egress enforcement and
    # admission rules. False for handlers predating the attribute.
    container_backed: bool = False
    # Whether the handler's container calls the platform API itself (the SDK's
    # ``platform_api_access``, e.g. tf.* managed state): the worker lets it
    # reach the API endpoint through the step's egress policy.
    platform_api_access: bool = False
    # Whether the handler builds an image and pushes it into the organization's
    # namespace of the platform registry (the SDK's ``builds_images``, e.g.
    # container.build): the worker asks for the build scope for its registry
    # token and serves the push target as ``ContainerRuntime.image_build``.
    builds_images: bool = False
    # Whether the handler keeps run-scoped state keyed by its node id (the
    # SDK's ``node_scoped_state``, e.g. tf.plan's working directory): refused
    # in the body of a loop with parallel iterations.
    node_scoped_state: bool = False
    # Whether the handler stores values in the run organization's secret store
    # (the SDK's ``writes_secrets``, e.g. secret.write): only such a step may
    # call the secret-store services, and only where the organization allows.
    writes_secrets: bool = False
    # Whether the handler starts syncs of the run organization's inventory
    # providers (the SDK's ``syncs_inventory``, e.g. inventory.sync): only such
    # a step may call ``services.sync_inventory``, and only for a provider an
    # admin has opened to flows.
    syncs_inventory: bool = False
    # The handler drives the platform instead of a device (the SDK's
    # ``central_only``: flow.run, flow.notify, secret.write, inventory.sync).
    # Its steps always run inside the platform's network, never in a remote
    # zone; zone routing reads it.
    central_only: bool = False
    config_schema: Mapping[str, Any] = field(default_factory=dict)
    default_config: Mapping[str, Any] = field(default_factory=dict)
    # The keys the handler puts in its step output (the SDK's
    # ``output_fields``), each ``{"name", "description", "type"}``: the flow
    # editor's variable picker offers them as ``steps.<id>.output.<name>``.
    # Empty for handlers that declare none or predate the attribute.
    output_fields: tuple[Mapping[str, str], ...] = ()
    # The handler class; instantiated per step execution via ``build_handler``.
    handler_class: type = type


_HANDLER_TYPES: dict[str, StepHandlerTypeInfo] = {}
_loaded = False
_lock = RLock()


def _check_not_registered(handler_id: str) -> None:
    """Raise if ``handler_id`` is already committed to the shared registry."""
    if handler_id in _HANDLER_TYPES:
        raise ValueError(f"Handler ID '{handler_id}' already registered")


#: An output field name: dotted segments of letters, digits and underscores,
#: so it reads as ``steps.<id>.output.<name>`` in a template.
_OUTPUT_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


def _field_text(item: object, key: str) -> str:
    """``item``'s ``key`` (an attribute, or a key of a mapping) when it is text, else ""."""
    if isinstance(item, Mapping):
        value = cast("Mapping[str, object]", item).get(key)
    else:
        value = getattr(item, key, None)
    return value if isinstance(value, str) else ""


def _output_fields(handler_class: type) -> tuple[Mapping[str, str], ...]:
    """The handler's declared output fields, duck-typed; malformed ones are skipped."""
    raw = getattr(handler_class, "output_fields", ()) or ()
    if not isinstance(raw, (list, tuple)):
        return ()
    fields: list[Mapping[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        name = _field_text(item, "name")
        if not _OUTPUT_FIELD_NAME.fullmatch(name) or name in seen:
            continue
        seen.add(name)
        fields.append(
            deep_freeze(
                {
                    "name": name,
                    "description": _field_text(item, "description"),
                    "type": _field_text(item, "type"),
                }
            )
        )
    return tuple(fields)


def _type_info_from_class(handler_class: type) -> StepHandlerTypeInfo:
    """Derive registry metadata from a handler class's attributes (duck-typed)."""
    handler_id = getattr(handler_class, "handler_id", "")
    if not handler_id:
        raise ValueError(f"Handler {handler_class.__name__} has no handler_id")

    supported_kinds = tuple(
        str(getattr(kind, "value", kind)) for kind in getattr(handler_class, "supported_kinds", ())
    )

    targeting_attr = getattr(handler_class, "targeting", None)
    targeting = {
        "roles": bool(getattr(targeting_attr, "roles", True)),
        "ips": bool(getattr(targeting_attr, "ips", True)),
        "multi_role": bool(getattr(targeting_attr, "multi_role", True)),
    }

    config_model = getattr(handler_class, "config_model", None)
    config_schema = config_model.model_json_schema() if config_model is not None else {}

    raw_timeout = getattr(handler_class, "default_timeout_seconds", None)
    default_timeout_seconds = (
        int(raw_timeout)
        if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) and raw_timeout > 0
        else None
    )
    raw_field = getattr(handler_class, "run_timeout_field", None)
    raw_margin = getattr(
        handler_class, "run_timeout_margin_seconds", DEFAULT_RUN_TIMEOUT_MARGIN_SECONDS
    )
    run_timeout_margin_seconds = (
        raw_margin
        if isinstance(raw_margin, int) and not isinstance(raw_margin, bool) and raw_margin >= 0
        else DEFAULT_RUN_TIMEOUT_MARGIN_SECONDS
    )

    return StepHandlerTypeInfo(
        handler_id=handler_id,
        display_name=getattr(handler_class, "display_name", "") or handler_id,
        description=getattr(handler_class, "description", ""),
        category=getattr(handler_class, "category", ""),
        supported_kinds=supported_kinds,
        targeting=deep_freeze(targeting),
        hidden=bool(getattr(handler_class, "hidden", False)),
        default_timeout_seconds=default_timeout_seconds,
        run_timeout_field=raw_field if isinstance(raw_field, str) and raw_field else None,
        run_timeout_margin_seconds=run_timeout_margin_seconds,
        container_backed=getattr(handler_class, "container_backed", False) is True,
        platform_api_access=getattr(handler_class, "platform_api_access", False) is True,
        builds_images=getattr(handler_class, "builds_images", False) is True,
        node_scoped_state=getattr(handler_class, "node_scoped_state", False) is True,
        writes_secrets=getattr(handler_class, "writes_secrets", False) is True,
        syncs_inventory=getattr(handler_class, "syncs_inventory", False) is True,
        central_only=getattr(handler_class, "central_only", False) is True,
        config_schema=deep_freeze(config_schema),
        default_config=deep_freeze(dict(getattr(handler_class, "default_config", {}) or {})),
        output_fields=_output_fields(handler_class),
        handler_class=handler_class,
    )


def register_handler_class(handler_class: type) -> None:
    """Add a handler class directly to the shared registry (no staging).

    The host's in-tree registration path (the worker's ``@register_handler``
    decorator); plugins go through :class:`StepHandlerRegistry` instead. No
    first-party handler uses this any more - every one ships as a wheel - so it
    exists for out-of-tree hosts embedding the worker.
    """
    info = _type_info_from_class(handler_class)
    with _lock:
        _check_not_registered(info.handler_id)
        _HANDLER_TYPES[info.handler_id] = info


class StepHandlerRegistry:
    """Facade passed to out-of-tree plugin ``register(registry)`` callables.

    Satisfies ``hegemony_step_sdk.StepHandlerRegistry``: a plugin calls
    :meth:`register_handler_type` once per handler class.

    A plugin may register several handlers in one ``register()`` call. To keep
    that atomic — so a failure on the Nth registration doesn't leave the first
    N-1 live in the shared registry — each plugin gets its own facade instance
    during entry-point loading (see :func:`ensure_handlers_loaded`), and
    registrations are staged into that instance's ``_pending`` dict;
    :meth:`_commit` merges them into the shared registry once the plugin's
    ``register()`` has returned without raising. Facades constructed standalone
    (e.g. tests) commit immediately.

    ``namespace`` is the plugin's claimed handler-id prefix — the entry-point
    name (e.g. ``netcli``, ``netbox``). Every id the plugin registers must
    live under ``<namespace>.``; anything else is rejected so plugins cannot
    collide with or shadow each other's ids (see CONVENTIONS.md in
    hegemony-step-plugins).
    """

    api_version = STEP_HANDLER_API_VERSION

    def __init__(self, *, commit_immediately: bool = True, namespace: str | None = None) -> None:
        self._pending: dict[str, StepHandlerTypeInfo] = {}
        self._commit_immediately = commit_immediately
        self._namespace = namespace

    def _check_namespace(self, handler_id: str) -> None:
        if self._namespace is not None and not handler_id.startswith(self._namespace + "."):
            raise ValueError(
                f"Handler ID '{handler_id}' is outside this plugin's claimed "
                f"namespace '{self._namespace}.' (the entry-point name)"
            )

    def register_handler_type(self, handler_class: type) -> None:
        """Register a step-handler type from its handler class."""
        if self._commit_immediately:
            info = _type_info_from_class(handler_class)
            self._check_namespace(info.handler_id)
            register_handler_class(handler_class)
            return

        info = _type_info_from_class(handler_class)
        self._check_namespace(info.handler_id)
        with _lock:
            _check_not_registered(info.handler_id)
            if info.handler_id in self._pending:
                raise ValueError(f"Handler ID '{info.handler_id}' already registered")
            self._pending[info.handler_id] = info

    def _commit(self) -> None:
        """Merge this facade's staged registrations into the shared registry atomically."""
        if not self._pending:
            return
        with _lock:
            for handler_id in self._pending:
                _check_not_registered(handler_id)
            _HANDLER_TYPES.update(self._pending)
        self._pending = {}


def ensure_handlers_loaded() -> None:
    """Load out-of-tree step-handler plugins from entry points exactly once.

    The host's in-tree handlers do not come through here — they register at
    import time via the worker's ``@register_handler`` decorator. Each plugin
    gets its own staging facade so a plugin registering multiple handlers
    either registers all of them or none (see :class:`StepHandlerRegistry`).
    """
    global _loaded
    if _loaded:
        return
    with _lock:
        if _loaded:
            return
        load_entry_point_plugins(
            STEP_HANDLER_ENTRY_POINT_GROUP,
            StepHandlerRegistry(),
            kind="step handler",
            # The entry-point name is the plugin's claimed handler-id namespace prefix.
            registry_factory_with_name=lambda ep_name: StepHandlerRegistry(
                commit_immediately=False, namespace=ep_name
            ),
            on_plugin_loaded=lambda plugin_registry: plugin_registry._commit(),
            registered_types=_HANDLER_TYPES,
        )
        _loaded = True


def get_handler_type(handler_id: str) -> StepHandlerTypeInfo | None:
    """Return metadata for ``handler_id`` (or ``None``)."""
    ensure_handlers_loaded()
    return _HANDLER_TYPES.get(handler_id)


#: The platform's original container handler. Always treated as container
#: backed, even when its wheel is not installed: the admission rules for its
#: stored definitions must not depend on which plugins this process loaded.
RUN_CONTAINER_HANDLER_ID = "container.run"


def is_container_backed_handler(handler_id: object) -> bool:
    """Whether steps of ``handler_id`` launch containers on the sandbox.

    Such steps get the container treatment everywhere the platform used to
    special-case ``container.run``: the flow's egress policy is enforced on
    the container's network, their options must live in ``params``, and the
    admission rules for egress and host-access fields apply to them.
    """
    if not isinstance(handler_id, str) or not handler_id:
        return False
    if handler_id == RUN_CONTAINER_HANDLER_ID:
        return True
    info = get_handler_type(handler_id)
    return info is not None and info.container_backed


def has_platform_api_access(handler_id: object) -> bool:
    """Whether a container-backed handler's container calls the platform API."""
    if not isinstance(handler_id, str) or not handler_id:
        return False
    info = get_handler_type(handler_id)
    return info is not None and info.container_backed and info.platform_api_access


def builds_images(handler_id: object) -> bool:
    """Whether a container-backed handler builds an image and pushes it to the registry."""
    if not isinstance(handler_id, str) or not handler_id:
        return False
    info = get_handler_type(handler_id)
    return info is not None and info.container_backed and info.builds_images


def has_node_scoped_state(handler_id: object) -> bool:
    """Whether steps of ``handler_id`` keep run-scoped state keyed by node id.

    Two executions of one such node at the same time would share that state,
    so the host refuses these steps in the body of a loop with parallel
    iterations.
    """
    if not isinstance(handler_id, str) or not handler_id:
        return False
    info = get_handler_type(handler_id)
    return info is not None and info.node_scoped_state


def writes_secrets(handler_id: object) -> bool:
    """Whether steps of ``handler_id`` may use the organization's secret store.

    The handler declares it (the SDK's ``writes_secrets``); the organization
    still decides whether, and under which paths, its steps may write.
    """
    if not isinstance(handler_id, str) or not handler_id:
        return False
    info = get_handler_type(handler_id)
    return info is not None and info.writes_secrets


def syncs_inventory(handler_id: object) -> bool:
    """Whether steps of ``handler_id`` may start inventory provider syncs.

    The handler declares it (the SDK's ``syncs_inventory``); an admin still
    decides, per provider, whether flows may sync it.
    """
    if not isinstance(handler_id, str) or not handler_id:
        return False
    info = get_handler_type(handler_id)
    return info is not None and info.syncs_inventory


def central_only(handler_id: object) -> bool:
    """Whether steps of ``handler_id`` must run inside the platform's network.

    The handler declares it (the SDK's ``central_only``). A handler that
    writes secrets or syncs inventory counts as central-only even without the
    flag: a third-party handler may forget it, and plugin releases from
    before the flag have none. An unknown handler answers False; zone routing
    decides what to do with a step it cannot place.
    """
    if not isinstance(handler_id, str) or not handler_id:
        return False
    info = get_handler_type(handler_id)
    return info is not None and (info.central_only or info.writes_secrets or info.syncs_inventory)


#: The most a step's own time limit can raise its step timeout to, before the
#: handler's margin. A larger setting counts as this much: the activity's
#: timeout must fit a timedelta, and no step needs more.
MAX_RUN_TIMEOUT_SECONDS = 30 * 86400


def _positive_seconds(value: object) -> int | None:
    """A positive number of seconds from a step-config value, else ``None``.

    Takes an int, a finite float (rounded up) or a string of digits. A
    template (``{{ ... }}``) is resolved only when the step runs, so it gives
    ``None`` like any other value.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        return math.ceil(value) if math.isfinite(value) and value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            try:
                seconds = int(text)
            except ValueError:  # more digits than int() converts
                return None
            return seconds if seconds > 0 else None
    return None


def _run_timeout_value(info: StepHandlerTypeInfo, config: Mapping[str, Any]) -> object:
    """The step's value for its handler's own time limit, read as the handler reads it.

    The field itself when the config has it; else the first of the field's
    earlier names (its ``x_legacy_keys`` in the config schema) that the config
    has; else the field's schema default, which the handler applies when the
    step leaves the field out.
    """
    field_name = info.run_timeout_field
    if field_name is None:
        return None
    if field_name in config:
        return config[field_name]
    properties = info.config_schema.get("properties")
    prop = properties.get(field_name) if isinstance(properties, Mapping) else None
    if not isinstance(prop, Mapping):
        return None
    legacy_keys = prop.get("x_legacy_keys")
    if isinstance(legacy_keys, (list, tuple)):
        for key in legacy_keys:
            if isinstance(key, str) and key in config:
                return config[key]
    return prop.get("default")


#: A value that is exactly one run input: ``{{ inputs.NAME }}`` or
#: ``{{ inputs['NAME'] }}``, optionally ``| int``.
_INPUT_REFERENCE = re.compile(
    r"^\s*\{\{\s*inputs(?:\.([A-Za-z_][A-Za-z0-9_]*)|\[\s*(['\"])([^'\"]+)\2\s*\])"
    r"(?:\s*\|\s*int)?\s*\}\}\s*$"
)


def run_input_reference(value: object) -> str | None:
    """The input a value names when it is exactly one run input reference, else ``None``."""
    if not isinstance(value, str):
        return None
    match = _INPUT_REFERENCE.match(value)
    if match is None:
        return None
    return match.group(1) or match.group(3)


def handler_run_timeout_seconds(
    handler_id: object,
    config: Mapping[str, Any],
    inputs: Mapping[str, Any] | None = None,
) -> int | None:
    """The step timeout a step's own time limit needs, or ``None``.

    A handler that declares ``run_timeout_field`` stops its work at the limit
    the step's config sets there (under an earlier name of the field, or the
    field's default when the config leaves it out) and needs
    ``run_timeout_margin_seconds`` more to save its output and report back.
    Returns that limit plus the margin; ``None`` when the handler declares no
    such field or the value is not usable (see :func:`_positive_seconds`). A
    limit above :data:`MAX_RUN_TIMEOUT_SECONDS` counts as that.

    ``inputs``: the run's input values. A limit set to exactly one of them
    (``{{ inputs.wait }}``) is read from it, as the step will render it; any
    other template is known only when the step runs.
    """
    if not isinstance(handler_id, str) or not handler_id:
        return None
    info = get_handler_type(handler_id)
    if info is None or info.run_timeout_field is None:
        return None
    value = _run_timeout_value(info, config)
    name = run_input_reference(value)
    if name is not None and inputs is not None and name in inputs:
        value = inputs[name]
    seconds = _positive_seconds(value)
    if seconds is None:
        return None
    return min(seconds, MAX_RUN_TIMEOUT_SECONDS) + info.run_timeout_margin_seconds


def build_handler(handler_id: str) -> Any | None:
    """Instantiate the handler registered for ``handler_id`` (or ``None`` if unknown)."""
    info = get_handler_type(handler_id)
    if info is None:
        return None
    return info.handler_class()


def list_handler_types() -> list[StepHandlerTypeInfo]:
    """Return all registered handler types (in-tree + plugin-supplied)."""
    ensure_handlers_loaded()
    return sorted(_HANDLER_TYPES.values(), key=lambda info: info.handler_id)


def is_known_handler_type(handler_id: str) -> bool:
    """Whether ``handler_id`` is registered (in-tree or plugin-supplied)."""
    return get_handler_type(handler_id) is not None
