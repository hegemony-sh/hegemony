# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for ``role_member`` target selectors on the worker.

A ``role_member`` selector narrows a role bound by the run form to the devices
its ``device`` value names, rendered just before the step runs (for example
``{{ loop.item }}`` in a for-each loop). The step must never reach a device
outside the role.
"""

import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.worker.flow_activities import StepInput, execute_step
from packages.core.templates import TemplateResolver

SWITCHES = [
    {"id": "11111111-0000-0000-0000-000000000001", "name": "nx-01"},
    {"id": "11111111-0000-0000-0000-000000000002", "name": "nx-02"},
    {"id": "11111111-0000-0000-0000-000000000003", "name": "nx-03"},
]
PEERS = [{"id": "22222222-0000-0000-0000-000000000001", "name": "core-01"}]


def _step_input(device: str, *, item: Any = None, extra_selectors=None) -> StepInput:
    return StepInput(
        run_id="run-123",
        flow_id="flow-123",
        step_run_id="step-run-456",
        step_id="change",
        name="Change one switch",
        tags={},
        handler="fake.capture",
        config={},
        params={},
        timeout_seconds=300,
        target_devices_by_role={"switches": list(SWITCHES), "peers": list(PEERS)},
        target_roles=[],
        target_selectors=[
            {"type": "role_member", "role": "switches", "device": device},
            *(extra_selectors or []),
        ],
        loop_frames=[{"loop_id": "each_switch", "index": 1, "item": item}],
    )


class _CapturingHandler:
    raw_config_keys = frozenset()

    def __init__(self) -> None:
        self.ctx: Any = None

    async def execute(self, ctx):
        self.ctx = ctx
        return SimpleNamespace(
            success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
        )


async def _fake_get_template_resolver(**_kwargs):
    return TemplateResolver(backends={})


STEP_OUTPUTS = {"check": {"success": True, "output": {"failed": ["nx-03"]}}}


async def _fake_step_outputs(run_id: str) -> dict:
    return STEP_OUTPUTS


async def _no_variables(org_id, *, allow_default_fallback=False) -> dict:
    return {}


async def _unavailable(*_args: Any, **_kwargs: Any) -> None:
    """A context fetch that failed: the ``_try_*`` helpers return ``None``."""
    return None


async def _run_step(
    handler: _CapturingHandler,
    step_input: StepInput,
    *,
    step_outputs=_fake_step_outputs,
    variables=_no_variables,
    attempt: int = 1,
    maximum_attempts: int = 1,
):
    fake_activity = MagicMock()
    fake_activity.info.return_value = MagicMock(
        attempt=attempt, retry_policy=MagicMock(maximum_attempts=maximum_attempts)
    )
    progress = MagicMock(status_code=201)
    client = MagicMock()
    client.post = AsyncMock(return_value=progress)
    with (
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch(
            "apps.worker.template_resolver.get_template_resolver",
            new=_fake_get_template_resolver,
        ),
        patch("apps.worker.flow_activities._fetch_step_outputs", new=_fake_step_outputs),
        patch("apps.worker.flow_activities._try_fetch_step_outputs", new=step_outputs),
        patch("apps.worker.template_resolver._get_org_variables", new=_no_variables),
        patch("apps.worker.template_resolver._try_get_org_variables", new=variables),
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
    return result, client


@pytest.mark.asyncio
async def test_loop_item_narrows_the_role_to_that_device():
    handler = _CapturingHandler()

    result, client = await _run_step(handler, _step_input("{{ loop.item }}", item="nx-02"))

    assert result.success is True
    assert [d["name"] for d in handler.ctx.get_target_devices()] == ["nx-02"]
    # Other roles reach the handler untouched; the narrowed role is a copy.
    assert handler.ctx.target_devices_by_role["peers"] == PEERS
    assert handler.ctx.target_roles == ["switches"]
    messages = [call.kwargs["json"]["message"] for call in client.post.await_args_list]
    assert "Targets of role 'switches' for this run: nx-02" in messages


@pytest.mark.asyncio
async def test_a_device_record_or_a_list_picks_by_id_in_role_order():
    handler = _CapturingHandler()
    value = "{{ [targets.switches[2], targets.switches[0].id] }}"

    result, _ = await _run_step(handler, _step_input(value))

    assert result.success is True
    assert [d["name"] for d in handler.ctx.get_target_devices()] == ["nx-01", "nx-03"]


@pytest.mark.asyncio
async def test_a_device_outside_the_role_fails_before_the_handler_runs():
    handler = _CapturingHandler()

    result, _ = await _run_step(handler, _step_input("{{ loop.item }}", item="core-01"))

    assert result.success is False
    assert result.summary == "Target role 'switches' has no device core-01"
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_an_empty_value_fails_the_step():
    handler = _CapturingHandler()

    result, _ = await _run_step(handler, _step_input("{{ loop.item }}", item=[]))

    assert result.success is False
    assert "names no device" in result.summary
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_an_undefined_value_fails_the_step():
    handler = _CapturingHandler()

    result, _ = await _run_step(handler, _step_input("{{ run.vars.missing }}"))

    assert result.success is False
    assert result.summary == "Target role 'switches': the device value is undefined"
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_a_secret_in_a_failing_value_is_redacted():
    """A value read through a variable may hold a secret; the failure that
    names it reaches Temporal history and the step record, so it is redacted."""
    handler = _CapturingHandler()
    step_input = _step_input("{{ run.vars.leaked }}")
    step_input.run_vars = {"leaked": "s3cr3t-token"}

    with patch("apps.worker.secret_registry.current_step_secrets", return_value={"s3cr3t-token"}):
        result, _ = await _run_step(handler, step_input)

    assert result.success is False
    assert "s3cr3t-token" not in result.summary
    assert "s3cr3t-token" not in (result.error or "")
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_a_value_naming_too_many_devices_fails_instead_of_truncating():
    handler = _CapturingHandler()
    step_input = _step_input("{{ run.vars.many }}")
    step_input.run_vars = {"many": ["nx-01"] * 501}

    result, _ = await _run_step(handler, step_input)

    assert result.success is False
    assert result.summary == "Target role 'switches': the device value names too many devices"
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_a_sleep_step_narrows_its_devices_and_rejects_an_unknown_one(monkeypatch):
    """general.sleep runs through prepare_sleep_step, not execute_step; its
    settings must see the narrowed devices, and a bad value must fail it."""
    from apps.worker import flow_activities, template_resolver
    from apps.worker.flow_activities import prepare_sleep_step
    from packages.core.step_handlers import registry as step_handler_registry

    async def _none(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _no_backends() -> dict:
        return {}

    monkeypatch.setattr(flow_activities, "_stamp_step_worker_id", _none)
    monkeypatch.setattr(flow_activities, "_announce_sleep", _none)
    monkeypatch.setattr(flow_activities, "_fetch_step_outputs", _fake_step_outputs)
    monkeypatch.setattr(flow_activities, "_try_fetch_step_outputs", _fake_step_outputs)
    monkeypatch.setattr(template_resolver, "_get_org_variables", _no_variables)
    monkeypatch.setattr(template_resolver, "_try_get_org_variables", _no_variables)
    monkeypatch.setattr(template_resolver, "_get_secret_backends", _no_backends)
    step_handler_registry.ensure_handlers_loaded()

    def sleep_input(item: str) -> StepInput:
        step_input = _step_input("{{ loop.item }}", item=item)
        step_input.handler = "general.sleep"
        step_input.config = {"duration_seconds": 5, "message": "Soak {{ device.name }}"}
        return step_input

    events: list[tuple[str, str | None]] = []

    async def _record_event(*args: Any, **kwargs: Any) -> bool:
        events.append((args[5], kwargs.get("device_id")))
        return True

    monkeypatch.setattr(flow_activities, "emit_run_event", _record_event)

    plan = await prepare_sleep_step(sleep_input("nx-03"))
    assert plan.failure is None
    assert plan.message == "Soak nx-03"
    assert events == [("Targets of role 'switches' for this run: nx-03", SWITCHES[2]["id"])]

    plan = await prepare_sleep_step(sleep_input("core-01"))
    assert plan.failure is not None
    assert plan.failure.summary == "Target role 'switches' has no device core-01"


@pytest.mark.asyncio
async def test_a_sleep_step_retries_then_fails_when_step_outputs_are_missing(monkeypatch):
    """prepare_sleep_step narrows through the same code: it retries while its
    activity has attempts left and fails the plan on the last one."""
    from apps.worker import flow_activities, template_resolver
    from apps.worker.flow_activities import StepContextUnavailableError, prepare_sleep_step
    from packages.core.step_handlers import registry as step_handler_registry

    async def _none(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(flow_activities, "_stamp_step_worker_id", _none)
    monkeypatch.setattr(flow_activities, "_announce_sleep", _none)
    monkeypatch.setattr(flow_activities, "_try_fetch_step_outputs", _unavailable)
    monkeypatch.setattr(template_resolver, "_try_get_org_variables", _no_variables)
    step_handler_registry.ensure_handlers_loaded()

    step_input = _step_input("{{ steps.check.output.failed }}")
    step_input.handler = "general.sleep"
    step_input.config = {"duration_seconds": 5}

    def on_attempt(attempt: int) -> None:
        fake_activity = MagicMock()
        fake_activity.info.return_value = MagicMock(
            attempt=attempt, retry_policy=MagicMock(maximum_attempts=3)
        )
        monkeypatch.setattr(flow_activities, "activity", fake_activity)

    on_attempt(1)
    with pytest.raises(StepContextUnavailableError, match="step outputs"):
        await prepare_sleep_step(step_input)

    on_attempt(3)
    plan = await prepare_sleep_step(step_input)
    assert plan.failure is not None
    assert plan.failure.summary == "Target devices: the run's step outputs could not be loaded"


@pytest.mark.asyncio
async def test_a_step_output_can_name_the_devices():
    handler = _CapturingHandler()

    result, _ = await _run_step(handler, _step_input("{{ steps.check.output.failed }}"))

    assert result.success is True
    assert [d["name"] for d in handler.ctx.get_target_devices()] == ["nx-03"]


@pytest.mark.asyncio
async def test_secret_helpers_are_not_reachable_from_a_device_value():
    """The value renders where branch and loop expressions do: secret(),
    env() and file() do not exist there, however they are spelled."""
    handler = _CapturingHandler()

    result, _ = await _run_step(
        handler, _step_input("{{ (secret)('vault://orgs/acme/secrets/x/value') }}")
    )

    assert result.success is False
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_a_template_cannot_add_a_device_to_the_role_it_picks_from():
    """The sandbox lets a template mutate a list; matching must use the run
    form's bindings, not the copy the template saw."""
    handler = _CapturingHandler()
    step_input = _step_input("{{ targets.switches.append(targets.peers[0]) or targets.peers[0] }}")

    result, _ = await _run_step(handler, step_input)

    assert result.success is False
    assert result.summary == "Target role 'switches' has no device core-01"
    assert [d["name"] for d in step_input.target_devices_by_role["switches"]] == [
        "nx-01",
        "nx-02",
        "nx-03",
    ]
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_whitespace_control_delimiters_keep_the_value_native():
    handler = _CapturingHandler()
    step_input = _step_input("{{- [loop.item, 'nx-01'] -}}", item="nx-03")

    result, _ = await _run_step(handler, step_input)

    assert result.success is True
    assert [d["name"] for d in handler.ctx.get_target_devices()] == ["nx-01", "nx-03"]


@pytest.mark.asyncio
async def test_each_narrowed_role_event_names_its_own_device():
    handler = _CapturingHandler()
    step_input = _step_input(
        "{{ loop.item }}",
        item="nx-02",
        extra_selectors=[{"type": "role_member", "role": "peers", "device": "core-01"}],
    )

    result, client = await _run_step(handler, step_input)

    assert result.success is True
    events = {
        call.kwargs["json"]["attrs"].get("target_role"): call.kwargs["json"]["device_id"]
        for call in client.post.await_args_list
        if call.kwargs["json"]["message"].startswith("Targets of role")
    }
    assert events == {"switches": SWITCHES[1]["id"], "peers": PEERS[0]["id"]}


@pytest.mark.asyncio
async def test_an_undefined_name_in_a_record_fails_the_step_instead_of_raising():
    handler = _CapturingHandler()
    step_input = _step_input("{{ {'id': 'outside', 'name': run.vars.missing} }}")

    result, _ = await _run_step(handler, step_input)

    assert result.success is False
    assert result.summary == "Target role 'switches' has no device outside"


@pytest.mark.asyncio
async def test_step_outputs_the_api_could_not_serve_retry_the_activity():
    """An empty stand-in for step outputs could fail the step for good or
    pick other devices; while attempts remain, the activity raises to retry."""
    from apps.worker.flow_activities import StepContextUnavailableError

    handler = _CapturingHandler()

    with pytest.raises(StepContextUnavailableError, match="step outputs"):
        await _run_step(
            handler,
            _step_input("{{ steps.check.output.failed }}"),
            step_outputs=_unavailable,
            attempt=1,
            maximum_attempts=3,
        )
    assert handler.ctx is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("device", "missing", "fetches"),
    [
        ("{{ steps.check.output.failed }}", "step outputs", {"step_outputs": _unavailable}),
        ("{{ vars.CANARY }}", "variables", {"variables": _unavailable}),
    ],
)
async def test_a_missing_context_part_retries_then_fails_the_step(device, missing, fetches):
    """Each part of the run's context a value reads gets the same treatment:
    retry while attempts remain, fail the step on the last one."""
    from apps.worker.flow_activities import StepContextUnavailableError

    handler = _CapturingHandler()

    with pytest.raises(StepContextUnavailableError, match=missing):
        await _run_step(handler, _step_input(device), attempt=2, maximum_attempts=3, **fetches)

    result, _ = await _run_step(
        handler, _step_input(device), attempt=3, maximum_attempts=3, **fetches
    )

    assert result.success is False
    assert result.summary == f"Target devices: the run's {missing} could not be loaded"
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_on_the_last_attempt_missing_step_outputs_fail_the_step():
    handler = _CapturingHandler()

    result, _ = await _run_step(
        handler,
        _step_input("{{ steps.check.output.failed }}"),
        step_outputs=_unavailable,
        attempt=3,
        maximum_attempts=3,
    )

    assert result.success is False
    assert result.summary == "Target devices: the run's step outputs could not be loaded"
    assert handler.ctx is None


@pytest.mark.asyncio
async def test_a_value_that_reads_no_step_outputs_runs_without_them():
    handler = _CapturingHandler()

    result, _ = await _run_step(
        handler,
        _step_input("{{ loop.item }}", item="nx-02"),
        step_outputs=_unavailable,
        maximum_attempts=3,
    )

    assert result.success is True
    assert [d["name"] for d in handler.ctx.get_target_devices()] == ["nx-02"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "device",
    [
        "{{ {'id': targets.switches[1].id}}}",
        "{{ {'id': targets.switches[1].id, 'name': '}}'} }}",
    ],
)
async def test_a_compact_record_expression_keeps_the_value_native(device):
    """A literal's closing brace may touch ``}}``, and ``}}`` may sit in a
    string: the value is still one whole expression and selects its device."""
    handler = _CapturingHandler()

    result, _ = await _run_step(handler, _step_input(device))

    assert result.success is True
    assert [d["name"] for d in handler.ctx.get_target_devices()] == ["nx-02"]
