# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A ``wait_window`` node's message renders templates from the run.

``Change {{ inputs.change_ticket }}`` shows each run's own change reference on
the run page and in the Runs list. The ``render_wait_window_message`` activity
renders it with the sandboxed context an approval's text uses, and no secret
helpers.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from apps.worker.flow_activities import (
    WAIT_WINDOW_MESSAGE_MAX,
    WaitWindowMessageInput,
    render_wait_window_message,
)


def _input(message: str, **extra: Any) -> WaitWindowMessageInput:
    return WaitWindowMessageInput(
        run_id="run-1",
        step_id="wait",
        message=message,
        resolved_inputs={"change_ticket": "CHG-0042"},
        run_vars={"attempt": 2},
        flow_name="Edge drain",
        run_name="nightly",
        org_id="org-1",
        org_slug="acme",
        **extra,
    )


@pytest.fixture
def _context(monkeypatch):
    monkeypatch.setattr(
        "apps.worker.flow_activities._try_fetch_step_outputs",
        AsyncMock(return_value={"plan": {"success": True, "output": {"summary": "+3"}}}),
    )
    monkeypatch.setattr(
        "apps.worker.template_resolver._try_get_org_variables",
        AsyncMock(return_value={"TEAM": "netops"}),
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_the_message_renders_the_runs_own_inputs():
    rendered = await render_wait_window_message(
        _input("Change {{ inputs.change_ticket }} for {{ vars.TEAM }} ({{ run_name }})")
    )
    assert rendered == "Change CHG-0042 for netops (nightly)"


@pytest.mark.asyncio
async def test_plain_text_needs_no_context(monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr("apps.worker.flow_activities._try_fetch_step_outputs", fetch)
    assert await render_wait_window_message(_input("Change CHG-1")) == "Change CHG-1"
    fetch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_a_broken_template_keeps_its_text():
    message = "Change {{ inputs.missing_field }}"
    assert await render_wait_window_message(_input(message)) == message


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_secret_helpers_are_not_available():
    message = "{{ secret('vault://orgs/acme/x/y') }}"
    assert await render_wait_window_message(_input(message)) == message


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_a_message_that_renders_blank_keeps_its_text_and_a_long_one_is_cut():
    blank = "{{ '' }}"
    assert await render_wait_window_message(_input(blank)) == blank
    long = await render_wait_window_message(_input("{{ 'x' * 5000 }}"))
    assert len(long) == WAIT_WINDOW_MESSAGE_MAX
    assert long.endswith("…")
