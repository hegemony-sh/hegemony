# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Provider config validate/redact helpers, driven by the provider registry.

The per-type Pydantic config model is carried on each registered ``ProviderTypeInfo``
(``config_model``), so built-in and out-of-tree plugin provider types validate through
the same surface without a hard-coded provider-type map. Lives outside the router so
non-router callers (sync adapters, exporters) can reuse it without importing FastAPI
route modules.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from .errors import InventoryProviderError
from .registry import get_provider_type_info
from .validation import validate_access_config


class ProviderConfigError(ValueError):
    """Raised when a provider config dict fails type-specific validation."""


def _format_validation_errors(exc: ValidationError) -> list[str]:
    """Turn pydantic's error list into ``field: message`` lines an operator can act on.

    The plugin's own validators carry the useful text (which status is not a
    maintenance state, which key is unknown); collapsing them to one fixed
    string threw that away.
    """
    lines: list[str] = []
    for error in exc.errors(include_url=False):
        loc = ".".join(str(part) for part in error.get("loc", ()) if part != "__root__")
        message = str(error.get("msg", "invalid value"))
        lines.append(f"{loc}: {message}" if loc else message)
    return lines


@dataclass(frozen=True)
class ProviderConfigView:
    """What a caller may see of a stored config: the redaction, or why there is none.

    A stored config that no longer validates against the installed plugin (a
    plugin upgrade added a required field, a legacy key the model now forbids)
    is shown as *invalid with these errors* -- never as its raw keys, since a
    legacy key may hold a credential-shaped value the current schema cannot
    mark as secret, and never as an empty config, which reads as "configured
    with nothing" and exports as an unimportable bundle.
    """

    redacted: dict[str, Any]
    valid: bool = True
    errors: list[str] = field(default_factory=list)
    # False when no plugin for the type is installed on this instance. The
    # config cannot be judged, let alone redacted; callers that must keep
    # working without the plugin (export of a bundle that another instance
    # will import) treat this differently from a config that fails its model.
    known_type: bool = True


def _config_model_for(provider_type: str) -> type[BaseModel] | None:
    if provider_type == "local":
        return None
    info = get_provider_type_info(provider_type)
    return info.config_model if info is not None else None


def validate_provider_config(
    provider_type: str, config: dict[str, Any], *, provider_id: str | None = None
) -> tuple[dict, dict]:
    """Validate config and return ``(normalized, redacted)`` payload dicts.

    A ``default_access_config`` in the config is the access config every projected
    device starts from, so it is held to the rule projection applies per device: every
    credential field is a ``secret()`` reference and nothing else. Checking it here
    means an operator learns at save time, with the field named, rather than from a
    partial sync naming the devices it could not project.
    """
    model_type = _config_model_for(provider_type)
    if model_type is None:
        raise ProviderConfigError(f"Unsupported provider_type: {provider_type}")
    try:
        model = model_type.model_validate(config or {})
    except ValidationError as exc:
        raise ProviderConfigError(
            "Invalid provider config: " + "; ".join(_format_validation_errors(exc))
        ) from exc
    data = model.model_dump(mode="json")
    default_access_config = data.get("default_access_config")
    if isinstance(default_access_config, Mapping) and default_access_config:
        try:
            validate_access_config(
                default_access_config,
                provider_id=provider_id or provider_type,
                provider_type=provider_type,
                operation="validate_provider_config",
                allow_raw_literals=False,
            )
        except InventoryProviderError as exc:
            raise ProviderConfigError(
                f"Invalid provider config: default_access_config: {exc.envelope.message}"
            ) from exc
    redacted = _redact_from_model(model)
    return data, redacted


def inspect_provider_config(provider_type: str, config: dict[str, Any]) -> ProviderConfigView:
    """Describe a stored config: its redaction when valid, its errors when not."""
    model_type = _config_model_for(provider_type)
    if model_type is None:
        return ProviderConfigView(
            redacted={},
            valid=False,
            known_type=False,
            errors=[
                f"Provider type '{provider_type}' has no plugin installed on this "
                "instance, so the stored config cannot be validated or shown"
            ],
        )
    try:
        model = model_type.model_validate(config or {})
    except ValidationError as exc:
        return ProviderConfigView(redacted={}, valid=False, errors=_format_validation_errors(exc))
    return ProviderConfigView(redacted=_redact_from_model(model))


def redact_provider_config(provider_type: str, config: dict[str, Any]) -> dict:
    """Return a display-safe view of ``config`` for a given provider type.

    Empty when the stored config does not validate; callers that must tell
    "empty" from "broken" use :func:`inspect_provider_config`.
    """
    return inspect_provider_config(provider_type, config).redacted


def _redact_from_model(model: Any) -> dict:
    safe_config = getattr(model, "safe_config", None)
    if callable(safe_config):
        redacted = safe_config()
        return redacted if isinstance(redacted, dict) else {}
    return model.model_dump(mode="json")


__all__ = [
    "ProviderConfigError",
    "ProviderConfigView",
    "inspect_provider_config",
    "redact_provider_config",
    "validate_provider_config",
]
