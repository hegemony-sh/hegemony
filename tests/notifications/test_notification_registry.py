# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the notification provider registry and plugin facade."""

import pytest

from apps.worker.notifications import registry as reg
from apps.worker.notifications.services import WorkerNotificationServices
from hegemony_notification_sdk import NotificationSendContext


def test_core_transport_types_are_registered():
    """The auto-installed core transports plugin provides the built-in destination types."""
    types = {info.destination_type for info in reg.list_notification_provider_types()}
    assert {"email", "shoutrrr", "outgoing_webhook"} <= types


def test_get_unknown_type_returns_none():
    assert reg.get_notification_provider("does-not-exist") is None


def test_is_known_destination_type():
    assert reg.is_known_destination_type("email") is True
    assert reg.is_known_destination_type("nope") is False


def test_facade_exposes_api_version():
    assert isinstance(reg.NotificationPluginRegistry.api_version, int)


@pytest.mark.asyncio
async def test_dispatch_routes_to_plugin_registered_type():
    """A type registered through the plugin facade is dispatched a NotificationSendContext."""
    reg.ensure_providers_loaded()
    sent: dict[str, NotificationSendContext] = {}

    async def fake_send(ctx: NotificationSendContext) -> None:
        sent["ctx"] = ctx

    facade = reg.NotificationPluginRegistry()
    facade.register_destination_type(
        destination_type="webex_test",
        display_name="Webex (test)",
        description="Test native transport.",
        send=fake_send,
    )
    try:
        from apps.worker.notifications.dispatcher import dispatch_to_destination

        await dispatch_to_destination("webex_test", {"room": "r1"}, "Title", "Body")
        assert sent["ctx"].config == {"room": "r1"}
        assert sent["ctx"].title == "Title"
        assert sent["ctx"].body == "Body"
        assert isinstance(sent["ctx"].services, WorkerNotificationServices)
    finally:
        reg._PROVIDERS.pop("webex_test", None)


@pytest.mark.asyncio
async def test_preset_rewrites_config_and_delegates_to_base_transport():
    """A preset builds the base transport's config and dispatches through it."""
    reg.ensure_providers_loaded()
    base_calls: dict[str, NotificationSendContext] = {}

    async def fake_base_send(ctx: NotificationSendContext) -> None:
        base_calls["ctx"] = ctx

    facade = reg.NotificationPluginRegistry()
    facade.register_destination_type(
        destination_type="base_test",
        display_name="Base",
        description="base transport",
        send=fake_base_send,
    )
    facade.register_preset(
        destination_type="telegram_test",
        display_name="Telegram (test)",
        description="Friendly Telegram preset over base_test.",
        base_transport="base_test",
        build_config=lambda cfg: {
            "url_secret": f"telegram://{cfg['token']}@telegram?chats={cfg['chat_id']}"
        },
        config_schema={"type": "object"},
    )
    try:
        info = reg.get_notification_provider("telegram_test")
        assert info is not None and info.base_transport == "base_test"

        from apps.worker.notifications.dispatcher import dispatch_to_destination

        await dispatch_to_destination(
            "telegram_test",
            {"token": "{{ secret('vault://tg/token') }}", "chat_id": "42"},
            "T",
            "B",
        )
        ctx = base_calls["ctx"]
        assert ctx.config == {
            "url_secret": "telegram://{{ secret('vault://tg/token') }}@telegram?chats=42"
        }
        assert ctx.title == "T" and ctx.body == "B"
        assert isinstance(ctx.services, WorkerNotificationServices)
    finally:
        reg._PROVIDERS.pop("telegram_test", None)
        reg._PROVIDERS.pop("base_test", None)


@pytest.mark.asyncio
async def test_dispatch_applies_destination_title_body_overrides():
    """A destination's title/body override templates are applied before the transport runs."""
    reg.ensure_providers_loaded()
    captured: dict[str, NotificationSendContext] = {}

    async def fake_send(ctx: NotificationSendContext) -> None:
        captured["ctx"] = ctx

    facade = reg.NotificationPluginRegistry()
    facade.register_destination_type(
        destination_type="override_test", display_name="Override", description="d", send=fake_send
    )
    try:
        from apps.worker.notifications.dispatcher import dispatch_to_destination

        await dispatch_to_destination(
            "override_test",
            {"title": "[P] {{ title }}", "body": "{{ body }} (end)"},
            "Hello",
            "World",
        )
        ctx = captured["ctx"]
        assert ctx.config == {}
        assert ctx.title == "[P] Hello"
        assert ctx.body == "World (end)"
        assert isinstance(ctx.services, WorkerNotificationServices)
    finally:
        reg._PROVIDERS.pop("override_test", None)


def test_duplicate_registration_raises():
    reg.ensure_providers_loaded()

    async def _send(ctx: NotificationSendContext) -> None:
        return None

    facade = reg.NotificationPluginRegistry()
    facade.register_destination_type(
        destination_type="dup_test", display_name="Dup", description="d", send=_send
    )
    try:
        with pytest.raises(ValueError, match="already registered"):
            facade.register_destination_type(
                destination_type="dup_test", display_name="Dup", description="d", send=_send
            )
    finally:
        reg._PROVIDERS.pop("dup_test", None)


def test_prune_invalid_presets_removes_missing_base_transport():
    async def _send(ctx: NotificationSendContext) -> None:
        return None

    reg._register(
        destination_type="missing_base_preset_test",
        display_name="Broken preset",
        description="d",
        send=_send,
        base_transport="does_not_exist",
        replace=True,
    )
    try:
        reg._prune_invalid_presets()
        assert "missing_base_preset_test" not in reg._PROVIDERS
    finally:
        reg._PROVIDERS.pop("missing_base_preset_test", None)


def test_prune_invalid_presets_removes_cycles():
    async def _send(ctx: NotificationSendContext) -> None:
        return None

    reg._register(
        destination_type="cycle_a_test",
        display_name="A",
        description="d",
        send=_send,
        base_transport="cycle_b_test",
        replace=True,
    )
    reg._register(
        destination_type="cycle_b_test",
        display_name="B",
        description="d",
        send=_send,
        base_transport="cycle_a_test",
        replace=True,
    )
    try:
        reg._prune_invalid_presets()
        assert "cycle_a_test" not in reg._PROVIDERS
        assert "cycle_b_test" not in reg._PROVIDERS
    finally:
        reg._PROVIDERS.pop("cycle_a_test", None)
        reg._PROVIDERS.pop("cycle_b_test", None)
