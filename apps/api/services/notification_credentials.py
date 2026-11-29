# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Credential fields of notification destination configs.

Credential fields (SMTP password, Shoutrrr URL, webhook auth and signing
secrets, credential-like webhook headers) hold references only:
``{{ secret('scheme://path/key') }}`` or ``{{ vars.NAME }}``. The REST API and
the bundle import refuse anything else. Configs saved before that rule may
still hold a literal value; it keeps working when a notification is sent, but
read, export and audit snapshots show :data:`CREDENTIAL_REDACTION_MARKER`.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

from packages.core.enums import NotificationDestinationType

from .notification_registry import get_destination_type
from .secret_backend_validation import CREDENTIAL_REDACTION_MARKER, is_reference_template

# Top-level config keys that carry a credential, per built-in type. The value
# says whether plain text may surround the reference blocks (a templated URL).
_BUILTIN_CREDENTIAL_FIELDS: dict[str, dict[str, bool]] = {
    NotificationDestinationType.EMAIL.value: {"smtp_password_ref": False},
    NotificationDestinationType.SHOUTRRR.value: {"url_secret": True},
    NotificationDestinationType.OUTGOING_WEBHOOK.value: {
        "auth_token_ref": False,
        "auth_password_ref": False,
        "auth_header_value_ref": False,
    },
}

# Webhook header names whose value is a credential.
_CREDENTIAL_HEADER_NAMES = frozenset(
    {"authorization", "proxy-authorization", "cookie", "x-api-key", "api-key", "apikey"}
)
_CREDENTIAL_HEADER_WORDS = ("token", "secret", "password", "auth", "api-key", "apikey")

__all__ = [
    "CREDENTIAL_REDACTION_MARKER",
    "credential_field_error_message",
    "credential_field_errors",
    "is_credential_header",
    "redact_destination_config",
]


def is_credential_header(name: str) -> bool:
    """Whether a webhook header named ``name`` carries a credential."""
    lowered = name.lower()
    return lowered in _CREDENTIAL_HEADER_NAMES or any(
        word in lowered for word in _CREDENTIAL_HEADER_WORDS
    )


def _plugin_credential_fields(dest_type: str) -> dict[str, bool]:
    """Fields a plugin type marks ``x_secret_ref`` in its config schema."""
    info = get_destination_type(dest_type)
    schema = info.config_schema if info is not None else None
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    if not isinstance(properties, Mapping):
        return {}
    return {
        str(name): False
        for name, field_schema in properties.items()
        if isinstance(field_schema, Mapping) and field_schema.get("x_secret_ref")
    }


def _credential_slots(
    dest_type: str, config: Mapping[str, Any]
) -> Iterator[tuple[str, Any, str, bool]]:
    """Yield ``(path, container, key, allow_text)`` for each credential value set."""
    fields = _BUILTIN_CREDENTIAL_FIELDS.get(dest_type)
    if fields is None:
        fields = _plugin_credential_fields(dest_type)
    for key, allow_text in fields.items():
        if config.get(key) not in (None, ""):
            yield key, config, key, allow_text
    if dest_type != NotificationDestinationType.OUTGOING_WEBHOOK.value:
        return
    signing = config.get("signing")
    if isinstance(signing, Mapping) and signing.get("secret_ref") not in (None, ""):
        yield "signing.secret_ref", signing, "secret_ref", False
    headers = config.get("headers")
    if isinstance(headers, Mapping):
        for name, value in headers.items():
            if isinstance(name, str) and is_credential_header(name) and value not in (None, ""):
                yield f"headers.{name}", headers, name, True


def credential_field_errors(dest_type: str, config: Mapping[str, Any]) -> list[str]:
    """Return the paths of credential fields in ``config`` that are not references."""
    return [
        path
        for path, container, key, allow_text in _credential_slots(dest_type, config)
        if not is_reference_template(container[key], allow_text=allow_text)
    ]


def credential_field_error_message(paths: list[str]) -> str:
    """Build the save-time error for the paths :func:`credential_field_errors` returned."""
    shown = ", ".join(f"'{path}'" for path in paths)
    return (
        f"Credential fields {shown} must be secret references "
        "({{ secret('scheme://path/key') }} or {{ vars.NAME }}), not plaintext values"
    )


def redact_destination_config(
    dest_type: str, config: Mapping[str, Any] | None
) -> tuple[dict[str, Any], list[str]]:
    """Return a copy of ``config`` with non-reference credential values redacted.

    Also returns the redacted paths. The input is not mutated.
    """
    result: dict[str, Any] = dict(config or {})
    if isinstance(result.get("signing"), Mapping):
        result["signing"] = dict(result["signing"])
    if isinstance(result.get("headers"), Mapping):
        result["headers"] = dict(result["headers"])
    redacted: list[str] = []
    for path, container, key, allow_text in list(_credential_slots(dest_type, result)):
        if not is_reference_template(container[key], allow_text=allow_text):
            container[key] = CREDENTIAL_REDACTION_MARKER
            redacted.append(path)
    return result, redacted
