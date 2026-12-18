# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory provider validation helpers."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import urlparse

from pydantic import ValidationError

from hegemony_inventory_sdk import AccessConfigModel, ProviderErrorCode
from packages.core.settings import get_settings

from .errors import InventoryProviderError, ProviderErrorEnvelope

_ACCESS_CONFIG_PATHS = (
    ("ssh", "username_ref"),
    ("ssh", "password_ref"),
    ("enable", "password_ref"),
    ("ssh", "private_key_ref"),
    # The bastion hop authenticates with its own credentials, resolved the same
    # protected-template way as the ssh scope (container-sandbox.md#bastion-access-to-lab-devices).
    # Without these paths the whole jump_host block is dropped on validation and
    # the worker connects directly to lab devices it can no longer route to.
    ("jump_host", "username_ref"),
    ("jump_host", "password_ref"),
    ("jump_host", "private_key_ref"),
    # A Windows device's WinRM login; the worker reaches a device with this
    # scope over WinRM instead of SSH.
    ("winrm", "username_ref"),
    ("winrm", "password_ref"),
)
# Literal fields are part of the same SDK contract and must survive validation.
_SSH_LITERAL_FIELDS = ("transport", "port", "allow_legacy_ssh")
_JUMP_HOST_LITERAL_FIELDS = ("host", "port", "allow_legacy_ssh")
_WINRM_LITERAL_FIELDS = ("port", "https", "verify_tls", "auth")
# The device's own gNMI port, which the gnmi steps dial instead of the step's Port.
_GNMI_LITERAL_FIELDS = ("port",)
_ACCESS_CONFIG_FIELDS = {
    "ssh": {"username_ref", "password_ref", "private_key_ref", *_SSH_LITERAL_FIELDS},
    "enable": {"password_ref"},
    "jump_host": {"username_ref", "password_ref", "private_key_ref", *_JUMP_HOST_LITERAL_FIELDS},
    "winrm": {"username_ref", "password_ref", *_WINRM_LITERAL_FIELDS},
    "gnmi": {*_GNMI_LITERAL_FIELDS},
}
_PROTECTED_HELPERS = ("secret", "env", "file")
_JINJA_CALL_RE = re.compile(r"^\s*\{\{\s*(secret|env|file)\s*\(.*\)\s*\}\}\s*$")
_VAR_RE = re.compile(r"^\s*\{\{\s*vars\.[A-Za-z_][A-Za-z0-9_]*\s*\}\}\s*$")


def normalize_optional_ref(value: object) -> str | None:
    """Strip ``value`` to a non-empty string; non-strings and blanks normalize to ``None``."""
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _get_path(config: Mapping[str, object], scope: str, field: str) -> object:
    scoped = config.get(scope)
    if not isinstance(scoped, Mapping):
        return None
    scoped_map = cast(Mapping[str, object], scoped)
    return scoped_map.get(field)


def _set_path(config: dict[str, dict[str, Any]], scope: str, field: str, value: Any) -> None:
    """Write ``config[scope][field]``, creating the scope dict on demand."""
    config.setdefault(scope, {})[field] = value


def _carry_jump_host_literals(
    access_config: Mapping[str, object], normalized: dict[str, dict[str, Any]]
) -> None:
    """Preserve the jump_host block's non-secret literals (host, port).

    Its ref fields are validated as protected templates like any other scope;
    ``host``/``port`` are plain values with nothing to protect, so they would
    otherwise be dropped and leave an unusable jump_host block behind.
    """
    raw_block = access_config.get("jump_host")
    if not isinstance(raw_block, Mapping):
        return
    block = cast(Mapping[str, object], raw_block)
    host = block.get("host")
    if isinstance(host, str) and host.strip():
        _set_path(normalized, "jump_host", "host", host.strip())
    port = _jump_host_port(block.get("port"))
    if port is not None:
        _set_path(normalized, "jump_host", "port", port)
    _carry_legacy_ssh_flag(block, normalized, "jump_host")


def _carry_ssh_literals(
    access_config: Mapping[str, object], normalized: dict[str, dict[str, Any]]
) -> None:
    """Preserve transport selection and the legacy SSH port input."""
    raw_block = access_config.get("ssh")
    if not isinstance(raw_block, Mapping):
        return
    block = cast(Mapping[str, object], raw_block)
    transport = block.get("transport")
    if isinstance(transport, str) and transport.strip():
        _set_path(normalized, "ssh", "transport", transport.strip())
    port = _jump_host_port(block.get("port"))
    if port is not None:
        _set_path(normalized, "ssh", "port", port)
    _carry_legacy_ssh_flag(block, normalized, "ssh")


def _carry_winrm_literals(
    access_config: Mapping[str, object], normalized: dict[str, dict[str, Any]]
) -> None:
    """Preserve the winrm block's plain values (port, https, verify_tls, auth).

    They are carried exactly as given: the SDK schema then refuses a text
    flag or port, because reading ``"false"`` as a choice, or dropping it,
    could send the login without TLS (Transport Layer Security).
    """
    raw_block = access_config.get("winrm")
    if not isinstance(raw_block, Mapping):
        return
    # Keep the scope even when nothing in it survived: the device asked for
    # WinRM, so an empty or blank block must be refused below, not turn into
    # no block and send the device's SSH login instead.
    normalized.setdefault("winrm", {})
    block = cast(Mapping[str, object], raw_block)
    for field in _WINRM_LITERAL_FIELDS:
        value = block.get(field)
        if value is not None:
            _set_path(normalized, "winrm", field, value)


def _carry_gnmi_literals(
    access_config: Mapping[str, object], normalized: dict[str, dict[str, Any]]
) -> None:
    """Preserve the gnmi block's port exactly as given.

    The SDK schema then refuses a text, boolean or out-of-range port, as a
    local device save does, rather than the gnmi steps failing on every run.
    """
    raw_block = access_config.get("gnmi")
    if not isinstance(raw_block, Mapping):
        return
    block = cast(Mapping[str, object], raw_block)
    for field in _GNMI_LITERAL_FIELDS:
        if field in block:
            _set_path(normalized, "gnmi", field, block[field])


def _carry_legacy_ssh_flag(
    block: Mapping[str, object], normalized: dict[str, dict[str, Any]], scope: str
) -> None:
    """Preserve a hop's ``allow_legacy_ssh`` opt-in, exactly as given.

    The flag lets connections to that hop use weak SSH algorithms and small
    keys. A value that is not a boolean is carried too, so the SDK schema
    refuses it: dropping it would save the device as if nothing had been
    asked, and reading ``"false"`` as true would weaken the hop.
    """
    value = block.get("allow_legacy_ssh")
    if value is not None:
        _set_path(normalized, scope, "allow_legacy_ssh", value)


def _jump_host_port(value: object) -> int | None:
    """The bastion port as an int, or None when unset.

    Accepting only a real ``int`` is too strict: these blocks arrive from YAML
    provider descriptors and JSON request bodies, where ``port: "2222"`` is an
    easy and natural thing to write. Dropping it silently left the hop on the
    default 22 — the connection then fails, or worse succeeds against an
    unintended service, with nothing anywhere naming the port as the cause.
    Out-of-range and unparsable values are dropped rather than raised on:
    ``_require_jump_host_credentials`` below still rejects the block if it
    names a host, so the failure surfaces at save time either way.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            return None
    if not isinstance(value, int):
        return None
    return value if 1 <= value <= 65535 else None


def _validate_access_shape(
    access_config: Mapping[str, object],
    *,
    provider_id: str,
    provider_type: str,
    operation: str,
) -> None:
    """Reject unknown scopes and fields instead of silently discarding them."""
    message: str | None = None
    for raw_scope, raw_block in access_config.items():
        if raw_scope not in _ACCESS_CONFIG_FIELDS:
            message = f"Unknown access config scope {raw_scope!r}"
            break
        if not isinstance(raw_block, Mapping):
            message = f"Access config scope {raw_scope!r} must be an object"
            break
        unknown = sorted(set(raw_block) - _ACCESS_CONFIG_FIELDS[raw_scope])
        if unknown:
            message = f"Unknown access config field {raw_scope}.{unknown[0]}"
            break
    if message is None:
        return
    raise InventoryProviderError(
        ProviderErrorEnvelope(
            provider_id=provider_id,
            provider_type=provider_type,
            operation=operation,
            code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
            message=message,
            retryable=False,
        )
    )


def validate_access_config(
    access_config: Mapping[str, object] | None,
    *,
    provider_id: str,
    provider_type: str,
    operation: str,
    allow_raw_literals: bool = False,
) -> dict[str, Any]:
    """Validate scoped access refs with external-provider fail-closed semantics."""
    normalized: dict[str, dict[str, Any]] = {}
    if not access_config:
        return normalized
    _validate_access_shape(
        access_config,
        provider_id=provider_id,
        provider_type=provider_type,
        operation=operation,
    )
    for scope, field in _ACCESS_CONFIG_PATHS:
        value = normalize_optional_ref(_get_path(access_config, scope, field))
        if value is None:
            continue
        protected = _JINJA_CALL_RE.match(value)
        if protected and (allow_raw_literals or protected.group(1) == "secret"):
            _set_path(normalized, scope, field, value)
            continue
        if allow_raw_literals and _VAR_RE.match(value):
            _set_path(normalized, scope, field, value)
            continue
        if allow_raw_literals and "{{" not in value and "}}" not in value:
            _set_path(normalized, scope, field, value)
            continue
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type=provider_type,
                operation=operation,
                code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                message=f"Access config field '{scope}.{field}' must be a protected template reference",
                retryable=False,
            )
        )
    _carry_ssh_literals(access_config, normalized)
    _carry_jump_host_literals(access_config, normalized)
    _carry_winrm_literals(access_config, normalized)
    _carry_gnmi_literals(access_config, normalized)
    try:
        normalized = AccessConfigModel.model_validate(normalized).model_dump(exclude_none=True)
    except ValidationError as exc:
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type=provider_type,
                operation=operation,
                code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                message="Access config does not match the SDK schema",
                retryable=False,
            )
        ) from exc
    _require_jump_host_credentials(
        normalized,
        provider_id=provider_id,
        provider_type=provider_type,
        operation=operation,
    )
    _require_usable_winrm(
        normalized,
        provider_id=provider_id,
        provider_type=provider_type,
        operation=operation,
    )
    return normalized


def _require_usable_winrm(
    normalized: Mapping[str, Any],
    *,
    provider_id: str,
    provider_type: str,
    operation: str,
) -> None:
    """Refuse a winrm block the worker could not use, as a local device save does.

    The worker reaches every device with this block over WinRM, so one without
    its login, or with a login method it does not support, would fail every
    run. The same check as ``access_config.winrm`` on a device the API saves.
    """
    if "winrm" not in normalized:
        return
    # Lazy import: the schemas module pulls in service-layer neighbours.
    from apps.api.schemas import reject_invalid_winrm

    try:
        reject_invalid_winrm(dict(normalized), "access_config")
    except ValueError as exc:
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type=provider_type,
                operation=operation,
                code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                message=str(exc),
                retryable=False,
            )
        ) from exc


def _require_jump_host_credentials(
    normalized: Mapping[str, Mapping[str, Any]],
    *,
    provider_id: str,
    provider_type: str,
    operation: str,
) -> None:
    """Reject a bastion hop that names a host but no way to authenticate to it.

    Every later connection to the device routes through this hop, so an
    unauthenticatable one does not degrade — it fails the device outright,
    and it does so at run time inside ``_resolve_jump_host_refs`` with a
    missing-secret error that names the ref rather than the mistake. Catching
    it here turns a broken device into a rejected save.
    """
    block = normalized.get("jump_host")
    if not block or not block.get("host"):
        return
    if any(block.get(field) for field in ("username_ref", "password_ref", "private_key_ref")):
        return
    raise InventoryProviderError(
        ProviderErrorEnvelope(
            provider_id=provider_id,
            provider_type=provider_type,
            operation=operation,
            code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
            message=(
                "Access config 'jump_host' names a host but no credentials; set "
                "jump_host.username_ref plus password_ref or private_key_ref "
                "(every connection to this device routes through the hop)"
            ),
            retryable=False,
        )
    )


def merge_access_config(
    descriptor_config: Mapping[str, object] | None,
    identity_config: Mapping[str, object] | None,
    default_config: Mapping[str, object] | None,
    *,
    provider_id: str,
    provider_type: str,
    operation: str,
    identity_allows_raw: bool,
) -> dict[str, Any]:
    """Validate and merge the three access-config layers field by field.

    Each layer goes through :func:`validate_access_config` first (only the
    identity layer may carry raw literals, per ``identity_allows_raw``); the
    surviving values — jump_host ``host``/``port`` literals included — are then
    merged with descriptor > identity > defaults precedence.
    """
    descriptor = validate_access_config(
        descriptor_config,
        provider_id=provider_id,
        provider_type=provider_type,
        operation=operation,
        allow_raw_literals=False,
    )
    identity = validate_access_config(
        identity_config,
        provider_id=provider_id,
        provider_type=provider_type,
        operation=operation,
        allow_raw_literals=identity_allows_raw,
    )
    defaults = validate_access_config(
        default_config,
        provider_id=provider_id,
        provider_type=provider_type,
        operation=operation,
        allow_raw_literals=False,
    )
    merged: dict[str, Any] = {}
    for scope, field in _ACCESS_CONFIG_PATHS:
        value = (
            _get_path(descriptor, scope, field)
            or _get_path(identity, scope, field)
            or _get_path(defaults, scope, field)
        )
        if value:
            _set_path(merged, scope, field, str(value))
    for field in ("transport", "port"):
        value = (
            _get_path(descriptor, "ssh", field)
            or _get_path(identity, "ssh", field)
            or _get_path(defaults, "ssh", field)
        )
        if value is not None:
            _set_path(merged, "ssh", field, value)

    # jump_host literals (host, port) survived validation on each layer above;
    # merge them with the same descriptor > identity > defaults precedence.
    for field in ("host", "port"):
        value = (
            _get_path(descriptor, "jump_host", field)
            or _get_path(identity, "jump_host", field)
            or _get_path(defaults, "jump_host", field)
        )
        if value:
            _set_path(merged, "jump_host", field, value)

    # winrm values: the first layer that sets one decides, so an explicit
    # ``verify_tls: false`` on the device is not lost to an "or" chain.
    for field in _WINRM_LITERAL_FIELDS:
        for layer in (descriptor, identity, defaults):
            value = _get_path(layer, "winrm", field)
            if value is not None:
                _set_path(merged, "winrm", field, value)
                break

    # The gNMI port: the first layer that sets one decides, like winrm's.
    for field in _GNMI_LITERAL_FIELDS:
        for layer in (descriptor, identity, defaults):
            value = _get_path(layer, "gnmi", field)
            if value is not None:
                _set_path(merged, "gnmi", field, value)
                break

    # The legacy SSH opt-in of each hop: the first layer that says anything
    # decides, so an explicit false on the device is not turned back on by a
    # provider default (the "or" chains above would skip it as falsy).
    for scope in ("ssh", "jump_host"):
        for layer in (descriptor, identity, defaults):
            flag = _get_path(layer, scope, "allow_legacy_ssh")
            if flag is not None:
                _set_path(merged, scope, "allow_legacy_ssh", flag)
                break
    return merged


def _parse_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _resolve_addresses(hostname: str) -> list[str]:
    addresses: list[str] = []
    for *_prefix, sockaddr in socket.getaddrinfo(hostname, None):
        host = sockaddr[0]
        if isinstance(host, str):
            addresses.append(host)
    return addresses


async def validate_provider_url(
    url: str,
    *,
    provider_id: str,
    provider_type: str,
    operation: str,
) -> str:
    """Validate HTTP(S) provider URL and optional SSRF allow-lists."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type=provider_type,
                operation=operation,
                code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                message="Provider URL must be an http(s) URL with a hostname",
            )
        )
    if parsed.username or parsed.password:
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type=provider_type,
                operation=operation,
                code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                message="Provider URL must not contain embedded credentials",
            )
        )

    settings = get_settings()
    allowed_hosts = set(_parse_csv(settings.inventory_provider_allowed_hosts))
    if allowed_hosts and parsed.hostname not in allowed_hosts:
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type=provider_type,
                operation=operation,
                code=ProviderErrorCode.UNAVAILABLE,
                message="Provider host is not allowed by configuration",
                safe_details={"host": parsed.hostname},
            )
        )

    cidr_values = _parse_csv(settings.inventory_provider_allowed_cidrs)
    if cidr_values:
        try:
            networks = [ipaddress.ip_network(cidr, strict=False) for cidr in cidr_values]
        except ValueError as exc:
            raise InventoryProviderError(
                ProviderErrorEnvelope(
                    provider_id=provider_id,
                    provider_type=provider_type,
                    operation=operation,
                    code=ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                    message="Provider allowed CIDR configuration is invalid",
                    retryable=False,
                    cause_chain=[type(exc).__name__],
                )
            ) from exc
        try:
            addresses = await asyncio.to_thread(_resolve_addresses, parsed.hostname)
        except OSError as exc:
            raise InventoryProviderError(
                ProviderErrorEnvelope(
                    provider_id=provider_id,
                    provider_type=provider_type,
                    operation=operation,
                    code=ProviderErrorCode.UNAVAILABLE,
                    message="Provider hostname resolution failed",
                    retryable=True,
                    cause_chain=[type(exc).__name__],
                    safe_details={"host": parsed.hostname},
                )
            ) from exc
        for address in addresses:
            try:
                ip = ipaddress.ip_address(address)
            except ValueError as exc:
                raise InventoryProviderError(
                    ProviderErrorEnvelope(
                        provider_id=provider_id,
                        provider_type=provider_type,
                        operation=operation,
                        code=ProviderErrorCode.UNAVAILABLE,
                        message="Provider resolved address is invalid",
                        retryable=False,
                        cause_chain=[type(exc).__name__],
                        safe_details={"host": parsed.hostname},
                    )
                ) from exc
            if not any(ip in network for network in networks):
                raise InventoryProviderError(
                    ProviderErrorEnvelope(
                        provider_id=provider_id,
                        provider_type=provider_type,
                        operation=operation,
                        code=ProviderErrorCode.UNAVAILABLE,
                        message="Provider resolved address is not allowed by configuration",
                        safe_details={"host": parsed.hostname},
                    )
                )
    return parsed.hostname
