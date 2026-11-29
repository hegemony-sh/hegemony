# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the API-side notification destination-type registry, endpoint, and validation."""

from uuid import uuid4

import pytest
from fastapi import HTTPException

from apps.api.routers.notifications import (
    _validate_destination_config,
    get_destination_types,
)
from apps.api.services import notification_registry as reg
from hegemony_notification_sdk import NotificationSendContext


def _unique_type(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def test_core_transport_types_are_listed():
    """The auto-installed core transports plugin supplies email/shoutrrr/outgoing_webhook."""
    types = {t.destination_type for t in reg.list_destination_types()}
    assert {"email", "shoutrrr", "outgoing_webhook"} <= types
    for t in reg.list_destination_types():
        if t.destination_type in {"email", "shoutrrr", "outgoing_webhook"}:
            assert t.config_schema  # core transports expose a schema for the UI


def test_unknown_type_is_not_known():
    assert reg.is_known_destination_type(_unique_type("unknown")) is False
    assert reg.is_known_destination_type("email") is True


@pytest.mark.asyncio
async def test_destination_types_endpoint_returns_core_transports():
    response = await get_destination_types()
    by_type = {t.destination_type: t for t in response.types}
    assert {"email", "shoutrrr", "outgoing_webhook"} <= set(by_type)
    assert by_type["email"].config_schema


def test_validate_rejects_unknown_type():
    with pytest.raises(HTTPException) as exc:
        _validate_destination_config("does_not_exist", {})
    assert exc.value.status_code == 400
    assert "Unknown destination type" in str(exc.value.detail)


def test_validate_plugin_type_checks_required_fields():
    """A plugin preset type passes when required fields are present, 400 when missing."""
    reg.ensure_loaded()
    facade = reg.NotificationPluginRegistry()
    destination_type = _unique_type("telegram_apitest")
    facade.register_preset(
        destination_type=destination_type,
        display_name="Telegram",
        description="preset",
        base_transport="shoutrrr",
        build_config=lambda cfg: cfg,
        config_schema={"type": "object", "required": ["token", "enabled", "count", "chats"]},
    )
    try:
        # Missing required fields -> 400
        with pytest.raises(HTTPException) as exc:
            _validate_destination_config(
                destination_type, {"token": "x", "enabled": False, "count": 0}
            )
        assert exc.value.status_code == 400
        assert "chats" in str(exc.value.detail)

        # All required present -> no error, including falsy values.
        _validate_destination_config(
            destination_type,
            {"token": "x", "enabled": False, "count": 0, "chats": []},
        )

        info = reg.get_destination_type(destination_type)
        assert info is not None and info.base_transport == "shoutrrr"
    finally:
        reg._TYPES.pop(destination_type, None)


def test_register_destination_type_discards_send_callable():
    """The API facade captures metadata and ignores the dispatch-only send callable."""
    reg.ensure_loaded()
    facade = reg.NotificationPluginRegistry()
    destination_type = _unique_type("native_apitest")

    async def _send(ctx: NotificationSendContext) -> None:  # pragma: no cover
        return None

    facade.register_destination_type(
        destination_type=destination_type,
        display_name="Native",
        description="native transport",
        send=_send,
        config_schema={"type": "object"},
    )
    try:
        info = reg.get_destination_type(destination_type)
        assert info is not None and info.base_transport is None
    finally:
        reg._TYPES.pop(destination_type, None)


def test_register_destination_type_rejects_non_dict_schema():
    reg.ensure_loaded()
    facade = reg.NotificationPluginRegistry()

    async def _send(ctx: NotificationSendContext) -> None:  # pragma: no cover
        return None

    with pytest.raises(ValueError, match="config_schema as a dict"):
        facade.register_destination_type(
            destination_type=_unique_type("invalid_schema"),
            display_name="Invalid",
            description="invalid transport",
            send=_send,
            config_schema=["not", "a", "dict"],  # type: ignore[arg-type]
        )
