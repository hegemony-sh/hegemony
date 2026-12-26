# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Approval provider registry (canonical, cross-process) with entry-point loading.

An approval provider lets an external system (Jira, ServiceNow) decide an
approval node instead of a person in Hegemony. Providers live in out-of-tree
wheels registered under the ``hegemony.approval_providers`` entry-point group;
each wheel exposes a ``register(registry)`` callable that calls
:meth:`ApprovalProviderRegistry.register_approval_provider` with a provider
class. The contract is ``hegemony_step_sdk.BaseApprovalProvider``; see
``docs/features/external-approvals.md`` for how the platform uses it.

The API reads the registry to describe providers to the flow editor and to
validate approval nodes; the worker reads it to run the checks. Providers are
duck-typed here like probes (a ``provider_id``, a ``config_model``, an
``async check(config, ctx)``), so this module never imports the SDK.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from threading import RLock
from typing import Any

from packages.core.plugin_loader import load_entry_point_plugins

logger = logging.getLogger(__name__)

# Mirrors ``hegemony_step_sdk.APPROVAL_PROVIDER_ENTRY_POINT_GROUP``.
APPROVAL_PROVIDER_ENTRY_POINT_GROUP = "hegemony.approval_providers"

# The provider's config key the host fills with its view of the approval
# (id, kind, options). Mirrors the reserved key in the SDK contract.
APPROVAL_INFO_CONFIG_KEY = "_approval"

_PROVIDERS: dict[str, Any] = {}
_loaded: bool = False
_lock = RLock()


@dataclass(frozen=True)
class ApprovalProviderInfo:
    """What the flow editor and the API need to know about one provider."""

    provider_id: str
    title: str
    description: str
    config_schema: dict[str, Any]
    secret_fields: tuple[str, ...]
    supports_options: bool
    default_poll_interval_seconds: int
    min_poll_interval_seconds: int


def register_approval_provider_class(provider_class: type) -> None:
    """Instantiate and register a provider class by its ``provider_id``."""
    provider_id = getattr(provider_class, "provider_id", "")
    if not provider_id or not isinstance(provider_id, str):
        raise ValueError(f"Approval provider {provider_class.__name__} has no provider_id")
    with _lock:
        if provider_id in _PROVIDERS:
            raise ValueError(f"Approval provider already registered: {provider_id}")
        # Providers are stateless; instantiate once and reuse.
        _PROVIDERS[provider_id] = provider_class()


def unregister_approval_provider(provider_id: str) -> None:
    """Remove a provider (tests only)."""
    with _lock:
        _PROVIDERS.pop(provider_id, None)


class ApprovalProviderRegistry:
    """Facade passed to a provider plugin's ``register(registry)`` callable.

    Satisfies ``hegemony_step_sdk.ApprovalProviderRegistry``.
    """

    def register_approval_provider(self, provider_class: type) -> None:
        """Register an approval provider from its class."""
        register_approval_provider_class(provider_class)


def ensure_approval_providers_loaded() -> None:
    """Load out-of-tree approval provider plugins from entry points exactly once."""
    global _loaded
    if _loaded:
        return
    with _lock:
        if _loaded:
            return
        load_entry_point_plugins(
            APPROVAL_PROVIDER_ENTRY_POINT_GROUP,
            ApprovalProviderRegistry(),
            kind="approval provider",
            registered_types=_PROVIDERS,
        )
        _loaded = True


def get_approval_provider(provider_id: str) -> Any:
    """Return the provider instance for ``provider_id`` (``KeyError`` if unknown)."""
    ensure_approval_providers_loaded()
    with _lock:
        if provider_id not in _PROVIDERS:
            raise KeyError(f"Approval provider not registered: {provider_id}")
        return _PROVIDERS[provider_id]


def has_approval_provider(provider_id: str) -> bool:
    """Whether ``provider_id`` is registered."""
    ensure_approval_providers_loaded()
    with _lock:
        return provider_id in _PROVIDERS


def _config_schema(provider: Any) -> dict[str, Any]:
    model = getattr(provider, "config_model", None)
    if model is None:
        return {"type": "object", "properties": {}}
    return model.model_json_schema()


def describe_approval_provider(provider: Any) -> ApprovalProviderInfo:
    """Build the editor-facing description of one provider instance."""
    return ApprovalProviderInfo(
        provider_id=provider.provider_id,
        title=getattr(provider, "title", "") or provider.provider_id,
        description=getattr(provider, "description", "") or "",
        config_schema=_config_schema(provider),
        secret_fields=tuple(sorted(getattr(provider, "secret_fields", ()) or ())),
        supports_options=bool(getattr(provider, "supports_options", False)),
        default_poll_interval_seconds=int(getattr(provider, "default_poll_interval_seconds", 60)),
        min_poll_interval_seconds=int(getattr(provider, "min_poll_interval_seconds", 15)),
    )


def list_approval_providers() -> list[ApprovalProviderInfo]:
    """Describe every registered provider, sorted by id."""
    ensure_approval_providers_loaded()
    with _lock:
        providers = [_PROVIDERS[k] for k in sorted(_PROVIDERS)]
    return [describe_approval_provider(p) for p in providers]


def approval_options(options: Any) -> list[dict[str, str]]:
    """A decision node's options as a provider sees them, at commit and at run time.

    Each option is ``{"id": str, "label": str}``; one without an id is left
    out, and a missing label falls back to the id. One shape in both places
    means a provider cannot pass a flow at commit and then act differently
    when the approval runs.
    """
    if not isinstance(options, list):
        return []
    return [
        {"id": str(o["id"]), "label": str(o.get("label") or o["id"])}
        for o in options
        if isinstance(o, dict) and o.get("id")
    ]


def validate_external_approval(external: Any, *, kind: str, options: Any = None) -> list[str]:
    """Check an approval node's ``external`` setting; return the problems found.

    ``external`` is ``{"provider": id, "config": {...}, "poll_interval_seconds": n}``.
    ``kind`` is ``"approval"`` or ``"decision"``, and ``options`` a decision
    node's options. An unknown provider is a problem: a flow saved with it
    could never be decided. The provider's ``validate_config`` gets the node's
    kind and options under ``_approval``, in the shape ``check`` gets at run
    time (see :func:`approval_options`), so it can refuse settings that could
    never pick one of the options.
    """
    if not isinstance(external, dict):
        return ["external: must be an object with 'provider' and 'config'"]
    provider_id = external.get("provider")
    if not isinstance(provider_id, str) or not provider_id:
        return ["external.provider: required"]
    if not has_approval_provider(provider_id):
        return [f"external.provider: unknown approval provider '{provider_id}'"]
    provider = get_approval_provider(provider_id)
    errors: list[str] = []
    config = external.get("config") or {}
    if not isinstance(config, dict):
        errors.append("external.config: must be an object")
        config = {}
    if kind == "decision" and not getattr(provider, "supports_options", False):
        errors.append(
            f"external.provider: '{provider_id}' cannot answer a decision node (no options)"
        )
    interval = external.get("poll_interval_seconds")
    if interval is not None:
        minimum = int(getattr(provider, "min_poll_interval_seconds", 15))
        if not isinstance(interval, int) or isinstance(interval, bool) or interval < minimum:
            errors.append(f"external.poll_interval_seconds: must be a whole number >= {minimum}")
    clean = {k: v for k, v in config.items() if k != APPROVAL_INFO_CONFIG_KEY}
    clean[APPROVAL_INFO_CONFIG_KEY] = {
        "kind": kind,
        "options": approval_options(options),
    }
    errors.extend(
        f"external.config.{e}"
        for e in provider.validate_config(clean)
        if not _about_approval_info(e)
    )
    return errors


def _about_approval_info(error: str) -> bool:
    """Whether a provider's error is about the host's own ``_approval`` key.

    The key is the platform's, never the flow author's. A provider whose
    settings model forbids unknown keys and whose SDK predates the key
    (hegemony-step-sdk < 1.2.1 validates the whole dict) reports it as
    ``"_approval: Extra inputs are not permitted"``; that says nothing about
    the node, so it is dropped rather than refusing a valid flow.
    """
    path = error.split(":", 1)[0].strip()
    return path == APPROVAL_INFO_CONFIG_KEY or path.startswith(f"{APPROVAL_INFO_CONFIG_KEY}.")


def poll_interval_seconds(external: dict[str, Any]) -> int:
    """The interval the host checks at: the node's, else the provider's default."""
    provider = get_approval_provider(external["provider"])
    minimum = int(getattr(provider, "min_poll_interval_seconds", 15))
    interval = external.get("poll_interval_seconds")
    if isinstance(interval, int) and not isinstance(interval, bool):
        return max(interval, minimum)
    return max(int(getattr(provider, "default_poll_interval_seconds", 60)), minimum)
