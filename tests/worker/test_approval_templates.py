# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Approval titles and messages render templates, like control-flow expressions.

An approval gating ``tf.apply`` can say ``Plan: {{ steps.plan.output.summary }}``.
Rendering happens in the ``create_approval_request`` activity — no new workflow
command, so runs parked at an approval replay unchanged — with the sandboxed
control-flow context and no secret helpers.
"""

from __future__ import annotations

import dataclasses
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.worker.flow_activities import (
    ApprovalContextUnavailableError,
    ApprovalInput,
    _render_approval_text,
    create_approval_request,
)


def _input(title: str, message: str | None, **extra: Any) -> ApprovalInput:
    return ApprovalInput(
        run_id="run-1",
        step_run_id="sr-1",
        step_id="gate",
        title=title,
        message=message,
        timeout_seconds=None,
        meta_json={},
        resolved_inputs={"service": "telemetry"},
        run_vars={"attempt": 2},
        flow_name="IaC",
        run_name="nightly",
        org_id="org-1",
        org_slug="acme",
        **extra,
    )


async def _render(approval_input: ApprovalInput) -> tuple[str, str | None]:
    rendered = await _render_approval_text(approval_input)
    return rendered.title, rendered.message


def _attempt(monkeypatch, attempt: int) -> None:
    """Run the renderer as the given attempt of the activity."""
    monkeypatch.setattr(
        "apps.worker.flow_activities.activity.info", lambda: MagicMock(attempt=attempt)
    )


_STEPS = {"plan": {"success": True, "output": {"summary": "Plan: +3 ~1 -0", "add": 3}}}


def _set_context(monkeypatch, *, steps: Any = _STEPS, variables: Any = None) -> None:
    """Serve the approval context; ``None`` for a part means its fetch failed."""
    monkeypatch.setattr(
        "apps.worker.flow_activities._try_fetch_step_outputs", AsyncMock(return_value=steps)
    )
    monkeypatch.setattr(
        "apps.worker.template_resolver._try_get_org_variables",
        AsyncMock(return_value=variables),
    )


@pytest.fixture
def _context(monkeypatch):
    _set_context(monkeypatch, variables={"TEAM": "netops"})


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_templates_render_with_step_outputs_inputs_and_vars():
    title, message = await _render(
        _input(
            "Apply {{ inputs.service }}: {{ steps.plan.output.summary }}",
            "{{ steps.plan.output.add }} to add; run {{ run_name }} try {{ run.vars.attempt }}"
            " for {{ vars.TEAM }}",
        )
    )
    assert title == "Apply telemetry: Plan: +3 ~1 -0"
    assert message == "3 to add; run nightly try 2 for netops"


@pytest.mark.asyncio
async def test_plain_text_needs_no_context(monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr("apps.worker.flow_activities._try_fetch_step_outputs", fetch)
    assert await _render(_input("Approve", None)) == ("Approve", None)
    fetch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_a_broken_template_keeps_its_text():
    title, message = await _render(
        _input("Apply {{ steps.missing.output.summary }}", "{{ steps.plan.output.summary }}")
    )
    assert title == "Apply {{ steps.missing.output.summary }}"
    assert message == "Plan: +3 ~1 -0"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_secret_helpers_are_not_available():
    title, _ = await _render(_input("{{ secret('vault://orgs/acme/x/y') }}", None))
    assert title == "{{ secret('vault://orgs/acme/x/y') }}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_titles_are_bounded():
    title, _ = await _render(_input("{{ 'x' * 400 }}", None))
    assert len(title) == 255
    title, _ = await _render(_input("y" * 400, None))
    assert title == "y" * 255


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
@pytest.mark.parametrize("template", ["{{ inputs.missing | default('') }}", "{{ '   ' }}"])
async def test_a_title_that_renders_blank_keeps_its_text(template):
    """The API refuses a blank title: fall back to the raw text, never fail the gate."""
    title, _ = await _render(_input(template, None))
    assert title == template


@pytest.mark.asyncio
async def test_a_blank_title_uses_the_default(monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr("apps.worker.flow_activities._try_fetch_step_outputs", fetch)
    title, _ = await _render(
        dataclasses.replace(_input("  ", None), meta_json={"step_name": "Gate"})
    )
    assert title == "Approval required: Gate"
    fetch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [1, 2])
@pytest.mark.parametrize(
    "title",
    [
        "Apply {{ steps.plan.output.summary }}",
        # A project filter: parsed without it, the template would read nothing.
        "Apply {{ steps.plan.output.add | ternary('changes', 'no changes') }}",
    ],
)
async def test_unloadable_step_outputs_retry_the_attempt(monkeypatch, attempt, title):
    """A transient API failure is not a typo: fail the attempt so the retry renders it."""
    _set_context(monkeypatch, steps=None, variables={"TEAM": "netops"})
    _attempt(monkeypatch, attempt)
    with pytest.raises(ApprovalContextUnavailableError, match="step outputs"):
        await _render_approval_text(_input(title, None))


@pytest.mark.asyncio
async def test_unloadable_step_outputs_are_noted_on_the_last_attempt(monkeypatch, caplog):
    _set_context(monkeypatch, steps=None, variables={"TEAM": "netops"})
    _attempt(monkeypatch, 3)
    with caplog.at_level("WARNING", logger="apps.worker.flow_activities"):
        title, message = await _render(
            _input("Apply {{ steps.plan.output.summary }}", "For {{ vars.TEAM }}")
        )
    assert title == "Apply {{ steps.plan.output.summary }}"
    assert message is not None
    assert message.startswith("For netops\n\nNote: the run's step outputs could not be loaded")
    assert "run_id=run-1, step_id=gate" in caplog.text


@pytest.mark.asyncio
async def test_unloadable_context_note_is_the_message_when_there_is_none(monkeypatch):
    _set_context(monkeypatch, steps=None, variables=None)
    _, message = await _render(
        _input("Apply {{ steps.plan.output.summary }} for {{ vars.TEAM }}", None)
    )
    assert message is not None
    assert message.startswith("Note: the run's step outputs and variables could not be loaded")


@pytest.mark.asyncio
async def test_an_unloadable_part_no_template_reads_is_ignored(monkeypatch):
    _set_context(monkeypatch, steps=None, variables=None)
    _attempt(monkeypatch, 1)
    rendered = await _render_approval_text(_input("Run {{ run_name }}", "For {{ inputs.service }}"))
    assert (rendered.title, rendered.message) == ("Run nightly", "For telemetry")
    assert rendered.render_error is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_a_template_error_is_returned_for_the_author():
    rendered = await _render_approval_text(
        _input("Apply {{ steps.missing.output.summary }}", "{{ inputs.service | no_such_filter }}")
    )
    assert rendered.render_error is not None
    title_error, message_error = rendered.render_error.split("; ")
    assert title_error.startswith("title: UndefinedError: ")
    assert "missing" in title_error
    assert message_error.startswith("message: TemplateAssertionError: ")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_a_loaded_context_adds_no_note():
    _, message = await _render(_input("Apply", "{{ steps.plan.output.summary }}"))
    assert message == "Plan: +3 ~1 -0"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_rendered_messages_are_bounded():
    _, message = await _render(_input("Apply", "{{ 'x' * 10000 }}"))
    assert message is not None
    assert len(message) == 4096
    assert message.endswith("x\u2026")
    # Text written without templates is left as written.
    _, message = await _render(_input("{{ run_name }}", "y" * 5000))
    assert message == "y" * 5000


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_activity_sends_and_returns_the_rendered_text():
    response = MagicMock(status_code=201)
    response.json.return_value = {
        "id": "a-1",
        "status": "PENDING",
        "title": "Apply: Plan: +3 ~1 -0",
        "message": "go",
    }
    client = AsyncMock()
    client.post.return_value = response
    with (
        patch("apps.worker.flow_activities._get_http_client", return_value=client),
        patch("apps.worker.flow_activities.activity"),
    ):
        output = await create_approval_request(
            _input("Apply: {{ steps.plan.output.summary }}", "go")
        )

    sent = client.post.await_args.kwargs["json"]
    assert sent["title"] == "Apply: Plan: +3 ~1 -0"
    assert output.title == "Apply: Plan: +3 ~1 -0"
    assert output.message == "go"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_activity_stores_the_render_error_in_the_request_metadata():
    response = MagicMock(status_code=201)
    response.json.return_value = {"id": "a-1", "status": "PENDING", "title": "t", "message": None}
    client = AsyncMock()
    client.post.return_value = response
    with (
        patch("apps.worker.flow_activities._get_http_client", return_value=client),
        patch("apps.worker.flow_activities.activity"),
    ):
        await create_approval_request(
            dataclasses.replace(
                _input("Apply {{ steps.nope.output }}", None), meta_json={"step_name": "Gate"}
            )
        )

    meta = client.post.await_args.kwargs["json"]["meta_json"]
    assert meta["step_name"] == "Gate"
    assert meta["render_error"].startswith("title: UndefinedError: ")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_context")
async def test_an_oversized_template_value_is_refused_and_the_text_kept():
    import tracemalloc

    tracemalloc.start()
    rendered = await _render_approval_text(_input("Apply {{ '-' * 3 }}", "{{ 'x' * 10**10 }}"))
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert rendered.title == "Apply ---"
    assert rendered.message == "{{ 'x' * 10**10 }}"
    assert rendered.render_error is not None
    assert rendered.render_error.startswith("message: SecurityError: ")
    assert peak < 64 * 1024 * 1024
