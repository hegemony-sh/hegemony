# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Cancelling a step closes the device sessions its handler opened.

``execute_step`` binds the step run it executes; ``services.connect`` hands
the transport that attempt's cancellation key even when the handler names no
step run, and the activity's cancel path closes everything registered under
it. Keys are attempt-scoped, so a cancelled attempt never touches its retry.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run


class _FakeTransport:
    # connect() refuses a transport that cannot check SSH host keys.
    supports_host_key_verifier = True
    captured: list[dict] = []

    def __init__(self, spec, **kwargs):
        type(self).captured.append(kwargs)


class _FakeConnection:
    """Stands in for a netmiko connection; the registry closes its channel."""

    def __init__(self) -> None:
        self.closed = False
        self.remote_conn = self

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def connect_env(monkeypatch: pytest.MonkeyPatch):
    _FakeTransport.captured = []
    monkeypatch.setattr(
        "packages.core.transports.get_transport_class", lambda transport_id: _FakeTransport
    )
    monkeypatch.setattr(
        "apps.worker.template_resolver.get_run_org_context", lambda: ("org", "slug", "")
    )
    monkeypatch.setattr(
        "apps.worker.template_resolver.resolve_template_ref_sync", lambda ref, **kwargs: "value"
    )


@pytest.fixture
def bound_step_run():
    token = bind_step_run(StepRunBinding(run_id="run-1", step_run_id="sr-1", attempt=2))
    yield
    reset_step_run(token)


def _device() -> dict:
    return {
        "id": "lab-1",
        "mgmt_host": "172.20.30.11",
        # A transport from another plugin; the fake says it checks host keys.
        "access_config": {
            "ssh": {"username_ref": "user-ref", "password_ref": "pass-ref", "transport": "fake"}
        },
    }


def _connect(**kwargs) -> dict:
    from apps.worker.ssh_transport import connection_registry
    from apps.worker.step_handlers.services import WorkerHandlerServices

    WorkerHandlerServices().connect(_device(), **kwargs)
    captured = _FakeTransport.captured[-1]
    assert captured["cancellation_registry"] is connection_registry
    return captured


@pytest.mark.usefixtures("connect_env", "bound_step_run")
def test_connect_registers_under_the_bound_attempt_when_the_handler_passes_none() -> None:
    assert _connect()["step_run_id"] == "sr-1#2"


@pytest.mark.usefixtures("connect_env", "bound_step_run")
def test_connect_maps_the_handlers_own_step_run_id_to_the_attempt_key() -> None:
    """A handler that names its own step run stays cancellable too."""
    assert _connect(step_run_id="sr-1")["step_run_id"] == "sr-1#2"


@pytest.mark.usefixtures("connect_env", "bound_step_run")
def test_connect_keeps_an_explicit_step_run_id_for_another_step_run() -> None:
    assert _connect(step_run_id="sr-other")["step_run_id"] == "sr-other"


@pytest.mark.usefixtures("connect_env")
def test_connect_outside_a_step_is_refused() -> None:
    # Host keys are checked for the running step's organization, so there is
    # no untracked connection: without a step, nothing is dialled.
    with pytest.raises(RuntimeError, match="no step is running here"):
        _connect()
    assert _FakeTransport.captured == []


def test_a_cancelled_attempt_does_not_cancel_the_retry() -> None:
    from apps.worker.ssh_transport import ConnectionRegistry

    registry = ConnectionRegistry()
    first = StepRunBinding(run_id="run-1", step_run_id="sr-1", attempt=1)
    retry = StepRunBinding(run_id="run-1", step_run_id="sr-1", attempt=2)
    old, new = _FakeConnection(), _FakeConnection()

    registry.register(first.cancellation_key, old)
    assert registry.cancel_all(first.cancellation_key) == 1
    assert old.closed

    registry.register(retry.cancellation_key, new)
    assert not registry.is_cancelled(retry.cancellation_key)
    # A late cancellation of the first attempt (a zombie learning of its
    # cancel on its next heartbeat) leaves the retry's session alone.
    registry.cancel_all(first.cancellation_key)
    assert not new.closed
    assert registry.get_active_count() == 1


def test_a_connection_registered_after_its_cancel_is_closed_at_once() -> None:
    """The transport thread was still connecting when the activity was cancelled."""
    from apps.worker.ssh_transport import ConnectionRegistry

    registry = ConnectionRegistry()
    registry.cancel_all("sr-1#1")
    late = _FakeConnection()

    registry.register("sr-1#1", late)

    assert late.closed
    assert registry.get_active_count() == 0
    assert registry.is_cancelled("sr-1#1")


def test_cancelled_keys_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.worker import ssh_transport

    now = [1000.0]
    monkeypatch.setattr(ssh_transport.time, "monotonic", lambda: now[0])
    registry = ssh_transport.ConnectionRegistry()

    registry.cancel_all("sr-old#1")
    now[0] += ssh_transport.CANCELLED_RETENTION_SECONDS + 1
    registry.cancel_all("sr-new#1")

    assert not registry.is_cancelled("sr-old#1")
    assert registry.is_cancelled("sr-new#1")


@pytest.mark.asyncio
async def test_execute_step_cancels_the_attempts_connections() -> None:
    from apps.worker.flow_activities import StepInput, execute_step
    from apps.worker.step_run_context import current_step_run

    seen: list[StepRunBinding | None] = []

    async def _execute(ctx):
        seen.append(current_step_run())
        raise asyncio.CancelledError

    handler = MagicMock()
    handler.raw_config_keys = None
    handler.template_errors = None
    handler.execute = AsyncMock(side_effect=_execute)
    activity_mock = MagicMock()
    activity_mock.info.return_value.attempt = 3

    with (
        patch("apps.worker.flow_activities.activity", activity_mock),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch("apps.worker.flow_activities._stamp_step_worker_id", AsyncMock()),
        patch("apps.worker.flow_activities.connection_registry") as registry,
    ):
        registry.cancel_all.return_value = 0
        with pytest.raises(asyncio.CancelledError):
            await execute_step(
                StepInput(
                    run_id="run-1",
                    flow_id="flow-1",
                    step_run_id="sr-1",
                    step_id="s1",
                    name="Step",
                    tags={},
                    handler="test.handler",
                    config={},
                    params={},
                    timeout_seconds=60,
                    target_devices_by_role={},
                )
            )

    assert seen == [
        StepRunBinding(
            run_id="run-1",
            step_run_id="sr-1",
            attempt=3,
            step_id="s1",
            handler="test.handler",
        )
    ]
    registry.cancel_all.assert_called_once_with("sr-1#3")
    # The binding does not outlive the step.
    assert current_step_run() is None
