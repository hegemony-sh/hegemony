# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the handler checks the worker runs on a step before executing it.

After rendering, the worker asks the handler's ``validate_config`` about the
settings the handler is about to receive. Problems are a warning on the run,
never a refusal, and the warning must not quote the settings' values. IP
targets on a handler that declares it takes none are a warning too. These
use stand-in handlers, so they do not depend on which plugin revision is
pinned.
"""

import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.worker.flow_activities import StepInput, execute_step
from hegemony_step_sdk import HandlerTargeting

SECRET = "hunter2-rendered-token"


def _step_input(config: dict[str, Any], *, step_target_ips: list[str] | None = None) -> StepInput:
    return StepInput(
        run_id="run-123",
        flow_id="flow-123",
        step_run_id="step-run-456",
        step_id="step-001",
        name="Checked step",
        handler="fake.checked",
        config=config,
        params={},
        timeout_seconds=300,
        target_devices_by_role={},
        step_target_ips=step_target_ips,
    )


class _Handler:
    """Rejects any config without ``seconds``; records what it was asked."""

    raw_config_keys = frozenset()

    def __init__(self) -> None:
        self.checked: list[dict[str, Any]] = []
        self.executed = False

    def validate_config(self, config: dict[str, Any]) -> list[str]:
        self.checked.append(config)
        if "seconds" not in config:
            return ["seconds: Field required"]
        return []

    async def execute(self, ctx):
        self.executed = True
        self.ran_with = ctx.config
        return SimpleNamespace(
            success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
        )


class _QuotingHandler(_Handler):
    """A semantic check that quotes the value it rejects."""

    def validate_config(self, config: dict[str, Any]) -> list[str]:
        return [f"token: '{config['token']}' is not a known token"]


class _NoCheckHandler(_Handler):
    """A handler built without the check."""

    validate_config = None


class _RewritingHandler(_Handler):
    """A check that normalizes a nested value, then quotes the one it was given."""

    def validate_config(self, config: dict[str, Any]) -> list[str]:
        given = config["auth"]["token"]
        config["auth"]["token"] = "normalized"
        config["hosts"].append("added-by-check")
        return [f"auth.token: '{given}' is not a known token"]


class _ReprQuotingHandler(_Handler):
    """A check that quotes the value it rejects with repr(), escaping a newline."""

    def validate_config(self, config: dict[str, Any]) -> list[str]:
        return [f"token: {config['token']!r} is not a known token"]


class _BrokenCheckHandler(_Handler):
    def validate_config(self, config: dict[str, Any]) -> list[str]:
        raise RuntimeError(f"boom on {config['token']}")


async def _run_step(handler: Any, step_input: StepInput, rendered: dict[str, Any]):
    """Run ``execute_step`` with ``rendered`` as the resolved config; return result and events."""
    fake_activity = MagicMock()
    fake_activity.info.return_value = MagicMock(attempt=1)
    client = MagicMock()
    client.post = AsyncMock(return_value=MagicMock(status_code=201))
    with (
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch(
            "apps.worker.template_resolver.resolve_step_templates",
            new=AsyncMock(return_value=(dict(rendered), {})),
        ),
        patch("apps.worker.flow_activities._get_http_client", return_value=client),
        patch(
            "apps.worker.flow_activities._emit_step_egress_report",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "apps.worker.flow_activities._emit_worker_egress_report",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "apps.worker.flow_activities._read_step_egress_baseline",
            new=AsyncMock(return_value={}),
        ),
        patch("apps.worker.flow_activities.activity", fake_activity),
        patch(
            "apps.worker.flow_activities.bind_log_context",
            return_value=contextlib.nullcontext(),
        ),
        patch(
            "apps.worker.flow_activities.tracer.start_as_current_span",
            return_value=contextlib.nullcontext(MagicMock()),
        ),
    ):
        result = await execute_step(step_input)
    events = [call.kwargs["json"]["message"] for call in client.post.call_args_list]
    return result, events


@pytest.mark.asyncio
async def test_settings_the_handler_rejects_warn_and_the_step_still_runs():
    handler = _Handler()

    result, events = await _run_step(handler, _step_input({}), rendered={})

    assert result.success is True, result.error
    assert handler.executed is True
    assert events == [
        "fake.checked does not accept these settings (the step runs anyway): "
        "seconds: Field required"
    ]


@pytest.mark.asyncio
async def test_the_handler_is_asked_about_the_rendered_settings():
    handler = _Handler()

    await _run_step(handler, _step_input({"seconds": "{{ inputs.wait }}"}), rendered={"seconds": 5})

    assert handler.checked == [{"seconds": 5}]


@pytest.mark.asyncio
async def test_accepted_settings_emit_nothing():
    handler = _Handler()

    result, events = await _run_step(handler, _step_input({"seconds": 5}), rendered={"seconds": 5})

    assert result.success is True, result.error
    assert handler.checked == [{"seconds": 5}]
    assert events == []


@pytest.mark.asyncio
async def test_the_warning_never_quotes_a_setting_value():
    handler = _QuotingHandler()

    result, events = await _run_step(
        handler, _step_input({"token": "{{ secret('kv/token') }}"}), rendered={"token": SECRET}
    )

    assert result.success is True, result.error
    assert len(events) == 1
    assert SECRET not in events[0]
    assert "token: '[redacted]' is not a known token" in events[0]


@pytest.mark.asyncio
async def test_a_check_that_rewrites_nested_settings_does_not_change_what_runs():
    handler = _RewritingHandler()
    rendered = {"auth": {"token": SECRET}, "hosts": ["core-1"]}

    result, events = await _run_step(handler, _step_input({}), rendered=rendered)

    assert result.success is True, result.error
    assert handler.ran_with == {"auth": {"token": SECRET}, "hosts": ["core-1"]}
    # The value as rendered is still hidden, though the check replaced it.
    assert len(events) == 1
    assert SECRET not in events[0]
    assert "auth.token: '[redacted]' is not a known token" in events[0]


@pytest.mark.asyncio
async def test_the_warning_hides_a_value_quoted_with_escapes():
    handler = _ReprQuotingHandler()
    multiline = f"first line\n{SECRET}"

    _, events = await _run_step(handler, _step_input({}), rendered={"token": multiline})

    assert len(events) == 1
    assert SECRET not in events[0]
    assert events[0].endswith("token: '[redacted]' is not a known token")


@pytest.mark.asyncio
async def test_a_check_that_raises_is_logged_and_the_step_runs(caplog: pytest.LogCaptureFixture):
    handler = _BrokenCheckHandler()

    with caplog.at_level("WARNING", logger="apps.worker.flow_activities"):
        result, events = await _run_step(
            handler, _step_input({"token": "x"}), rendered={"token": SECRET}
        )

    assert result.success is True, result.error
    assert handler.executed is True
    assert events == []
    assert "validate_config raised for step handler fake.checked: RuntimeError" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_a_handler_without_the_check_runs_unchecked():
    handler = _NoCheckHandler()

    result, events = await _run_step(handler, _step_input({}), rendered={})

    assert result.success is True, result.error
    assert events == []


# ── IP targets the handler does not take ─────────────────────────────────────


class _NoIpHandler(_Handler):
    targeting = HandlerTargeting(roles=True, ips=False)


class _IpHandler(_Handler):
    targeting = HandlerTargeting(roles=True, ips=True)


@pytest.mark.asyncio
async def test_ip_targets_on_a_handler_that_takes_none_warn_and_the_step_runs():
    handler = _NoIpHandler()
    step_input = _step_input({"seconds": 5}, step_target_ips=["192.0.2.10", "192.0.2.11"])

    result, events = await _run_step(handler, step_input, rendered={"seconds": 5})

    assert result.success is True, result.error
    assert handler.executed is True
    assert events == ["fake.checked takes no IP targets; this step's 2 IP target(s) are not used"]


@pytest.mark.asyncio
async def test_ip_targets_on_a_handler_that_takes_them_emit_nothing():
    step_input = _step_input({"seconds": 5}, step_target_ips=["192.0.2.10"])

    _, events = await _run_step(_IpHandler(), step_input, rendered={"seconds": 5})

    assert events == []


@pytest.mark.asyncio
async def test_a_handler_that_takes_no_ips_but_got_none_emits_nothing():
    _, events = await _run_step(
        _NoIpHandler(), _step_input({"seconds": 5}), rendered={"seconds": 5}
    )

    assert events == []


def test_a_rendered_time_limit_longer_than_the_step_timeout_is_noted():
    """A limit set by a template the engine could not read is checked once it renders."""
    from dataclasses import replace

    from apps.worker.flow_activities import _short_timeout_note

    step = replace(_step_input({}), handler="probe.wait_reachable")

    assert _short_timeout_note(step, {"max_wait_seconds": "3600"}) == (
        "'max_wait_seconds' renders to 3600 s, but the step's timeout is 300 s, so the "
        "step is stopped first; set the step's timeout override to at least 3660 s"
    )
    # Within the timeout, or a handler without its own limit: nothing to say.
    assert _short_timeout_note(step, {"max_wait_seconds": "200"}) is None
    assert _short_timeout_note(replace(step, handler="netcli.execute"), {}) is None
