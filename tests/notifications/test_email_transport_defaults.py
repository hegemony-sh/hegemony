# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The core email transport fills empty fields itself and never reads the worker environment."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from apps.worker.notifications import dispatcher


@pytest.fixture
def resolved_refs(monkeypatch) -> list[str]:
    """Record every ref the transport hands the worker, resolving each to itself."""
    from apps.worker import template_resolver

    calls: list[str] = []

    async def _resolve_template_ref(value, **_kwargs):
        calls.append(value)
        return value

    monkeypatch.setattr(template_resolver, "resolve_template_ref", _resolve_template_ref)
    monkeypatch.setenv("HEGEMONY_SMTP_PORT", "2525")
    monkeypatch.setenv("HEGEMONY_SMTP_USE_TLS", "true")
    monkeypatch.setenv("HEGEMONY_SMTP_FROM", "worker@example.com")
    return calls


async def test_empty_fields_use_fixed_defaults(resolved_refs):
    config = {
        "to": ["ops@example.com"],
        "from": "noc@example.com",
        "smtp_host_ref": "smtp.example.com",
    }

    with patch("aiosmtplib.send", new_callable=AsyncMock) as send:
        await dispatcher.dispatch_to_destination("email", config, "Title", "Body")

    kwargs = send.call_args.kwargs
    assert (kwargs["port"], kwargs["use_tls"], kwargs["start_tls"]) == (587, False, True)
    assert send.call_args.args[0]["From"] == "noc@example.com"
    assert not any("env(" in ref for ref in resolved_refs), resolved_refs


async def test_a_destination_without_a_sender_is_refused(resolved_refs):
    config = {"to": ["ops@example.com"], "smtp_host_ref": "smtp.example.com"}

    with (
        patch("aiosmtplib.send", new_callable=AsyncMock) as send,
        pytest.raises(ValueError, match="sender address"),
    ):
        await dispatcher.dispatch_to_destination("email", config, "Title", "Body")

    send.assert_not_awaited()
