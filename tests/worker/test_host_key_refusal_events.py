# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step says on the run which hosts it refused for their SSH host key.

A network-CLI handler folds a refused connection into its per-device result
("Failed on: r1, r2"), so the run's events named the devices but not why.
Each refusal is now kept for the step that made it, and ``execute_step``
emits one event per refused host when the step ends. The internal API is in
memory (``host_key_api``); refusals come through the same verifier the
transports call, from a fresh context the way netmiko's executor thread does.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import asyncssh
import pytest

from apps.worker import host_key_trust
from apps.worker.host_key_trust import (
    HostKeyNotTrustedError,
    HostKeyRefusal,
    StepHostKeyVerifier,
    current_step_refusals,
    refusal_events,
)
from apps.worker.step_run_context import StepRunBinding


def _line(key: asyncssh.SSHKey) -> str:
    return " ".join(key.export_public_key("openssh").decode().split()[:2])


def _fingerprint(key: asyncssh.SSHKey) -> str:
    return key.get_fingerprint("sha256")


async def _from_a_thread(coroutine: Any) -> Any:
    """Await ``coroutine`` outside the step's context, as netmiko's executor thread does."""
    return await asyncio.create_task(coroutine, context=contextvars.Context())


@pytest.fixture
def step(host_key_api) -> Iterator[StepRunBinding]:
    """The running step, keeping what it refuses."""
    bound = host_key_trust.current_step_run()
    assert bound is not None
    host_key_trust.begin_step_refusal_recording(bound)
    try:
        yield bound
    finally:
        host_key_trust.end_step_refusal_recording(bound)


# --- what a step keeps -------------------------------------------------------------------


async def test_a_jump_host_refused_for_every_device_is_kept_once(host_key_api, step):
    trusted = asyncssh.generate_private_key("ssh-ed25519")
    presented = asyncssh.generate_private_key("ssh-ed25519")
    host_key_api.keys[("dind", 2222)] = [_line(trusted)]

    # connect() builds one verifier per device; all four reach the device
    # through the same jump host, which now presents another key.
    for _ in range(4):
        verifier = StepHostKeyVerifier()
        await _from_a_thread(verifier.trusted_keys("dind", 2222))
        error = await _from_a_thread(verifier.rejected("dind", 2222, _line(presented)))
        assert isinstance(error, HostKeyNotTrustedError)

    [refusal] = current_step_refusals(step)[0]
    assert (refusal.host, refusal.port, refusal.connections) == ("dind", 2222, 4)
    assert refusal.detail == "The SSH host key of dind:2222 does not match"
    assert refusal.trusted_fingerprints == (_fingerprint(trusted),)
    assert refusal.presented_fingerprint == _fingerprint(presented)


async def test_strict_and_a_lost_first_contact_are_kept_too(host_key_api, step):
    host_key_api.mode = "strict"
    with pytest.raises(HostKeyNotTrustedError):
        await StepHostKeyVerifier().trusted_keys("r1", 22)

    host_key_api.mode = "accept_new"
    host_key_api.keys[("r2", 22)] = [_line(asyncssh.generate_private_key("ssh-ed25519"))]
    late = asyncssh.generate_private_key("ssh-ed25519")
    with pytest.raises(HostKeyNotTrustedError):
        await StepHostKeyVerifier().learn("r2", 22, _line(late))

    strict, raced = current_step_refusals(step)[0]
    assert (strict.host, strict.presented_fingerprint) == ("r1", None)
    assert "connects only to hosts with a trusted key (strict)" in strict.detail
    assert (raced.host, raced.detail) == ("r2", "r2:22 trusts another key")
    assert raced.presented_fingerprint == _fingerprint(late)


async def test_a_refusal_cancelled_while_reported_is_kept_once(host_key_api, step, monkeypatch):
    trusted = asyncssh.generate_private_key("ssh-ed25519")
    presented = asyncssh.generate_private_key("ssh-ed25519")
    host_key_api.keys[("r1", 22)] = [_line(trusted)]
    trust = await host_key_trust.fetch_trust("r1", 22)
    reporting = asyncio.Event()

    async def slow_mismatch(operation, bound, body):
        reporting.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(host_key_trust, "_call", slow_mismatch)

    # The step is cancelled while the refusal is reported to the API.
    task = asyncio.create_task(host_key_trust.refuse(trust, presented))
    await reporting.wait()
    task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()

    [refusal] = current_step_refusals(step)[0]
    assert (refusal.host, refusal.connections) == ("r1", 1)
    assert refusal.detail.startswith("The SSH host key of r1:22 does not match the trusted key")
    assert refusal.presented_fingerprint == _fingerprint(presented)


async def test_two_spellings_of_one_host_are_one_host(host_key_api, step):
    host_key_api.mode = "strict"

    # Devices may name their shared jump host differently; the API stores
    # keys under one form, and so does the record.
    for host in ("dind", "DIND", "dind.", "2001:DB8::1", "[2001:db8:0::1]"):
        with pytest.raises(HostKeyNotTrustedError):
            await StepHostKeyVerifier().trusted_keys(host, 2222)

    kept, _more_hosts = current_step_refusals(step)
    assert [(refusal.host, refusal.connections) for refusal in kept] == [
        ("dind", 3),
        ("2001:DB8::1", 2),
    ]


async def test_a_step_that_keeps_no_record_notes_nothing(host_key_api):
    host_key_api.mode = "strict"
    bound = host_key_trust.current_step_run()
    assert bound is not None

    with pytest.raises(HostKeyNotTrustedError):
        await StepHostKeyVerifier().trusted_keys("r1", 22)

    assert current_step_refusals(bound) == ([], 0)


async def test_hosts_past_the_cap_are_counted_not_kept(host_key_api, step, monkeypatch):
    monkeypatch.setattr(host_key_trust, "_MAX_RECORDED_HOSTS", 2)
    host_key_api.mode = "strict"

    for host in ("r1", "r2", "r3", "r3", "r4"):
        with pytest.raises(HostKeyNotTrustedError):
            await StepHostKeyVerifier().trusted_keys(host, 22)

    kept, more_hosts = current_step_refusals(step)
    assert [refusal.host for refusal in kept] == ["r1", "r2"]
    assert more_hosts == 2


async def test_the_record_ends_with_the_step(host_key_api, step):
    host_key_api.mode = "strict"
    with pytest.raises(HostKeyNotTrustedError):
        await StepHostKeyVerifier().trusted_keys("r1", 22)

    host_key_trust.end_step_refusal_recording(step)

    assert current_step_refusals(step) == ([], 0)
    assert step.cancellation_key not in host_key_trust._step_refusals


# --- the events --------------------------------------------------------------------------


def test_each_refused_host_gets_an_event_with_its_message():
    [(message, attrs)] = refusal_events(
        [
            HostKeyRefusal(
                host="dind",
                port=2222,
                detail="The SSH host key of dind:2222 does not match (SHA256:old).",
                trusted_fingerprints=("SHA256:old",),
                presented_fingerprint="SHA256:new",
                connections=4,
            )
        ]
    )

    assert message == (
        "SSH host key check refused dind:2222 (4 connections): "
        "The SSH host key of dind:2222 does not match (SHA256:old)."
    )
    assert attrs == {
        "milestone": "host_key_refused",
        "host": "dind",
        "port": 2222,
        "connections": 4,
        "trusted_fingerprints": ["SHA256:old"],
        "presented_fingerprint": "SHA256:new",
    }


def test_one_connection_is_said_in_the_singular():
    [(message, _attrs)] = refusal_events([HostKeyRefusal(host="r1", port=22, detail="refused")])

    assert message == "SSH host key check refused r1:22 (1 connection): refused"


def test_hosts_past_the_first_ten_share_one_event():
    refusals = [
        HostKeyRefusal(host=f"10.0.0.{index}", port=22, detail="refused") for index in range(35)
    ]

    events = refusal_events(refusals, more_hosts=5)

    assert len(events) == 11
    message, attrs = events[-1]
    named = ", ".join(f"10.0.0.{index}:22" for index in range(10, 30))
    assert message == f"SSH host key check refused 30 more hosts: {named}, +10 more."
    assert attrs["milestone"] == "host_key_refused"
    assert attrs["more_hosts"] == 30
    assert len(attrs["hosts"]) == 20


def test_no_refusal_no_event():
    assert refusal_events([]) == []


# --- execute_step emits them -------------------------------------------------------------


def _step_input():
    from apps.worker.flow_activities import StepInput

    return StepInput(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="collect",
        name="Collect OSPF neighbors",
        tags={"phase": "VERIFY", "kind": "ACTION"},
        handler="fake.netcli",
        config={},
        params={},
        timeout_seconds=60,
        target_devices_by_role={},
    )


async def _execute(handler: Any, client: AsyncMock) -> Any:
    """Run ``execute_step`` with ``handler``; the run's events are posted to ``client``."""
    from apps.worker.flow_activities import execute_step

    fake_activity = MagicMock()
    fake_activity.info.return_value = MagicMock(attempt=1)
    with (
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch(
            "apps.worker.template_resolver.resolve_step_templates",
            new=AsyncMock(return_value=({}, {})),
        ),
        patch("apps.worker.flow_activities._save_artifact", new=AsyncMock(return_value=True)),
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
            new=AsyncMock(return_value=None),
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
        return await execute_step(_step_input())


def _refusal_events_posted(client: AsyncMock) -> list[dict[str, Any]]:
    posted = [call.kwargs["json"] for call in client.post.call_args_list]
    return [event for event in posted if event["attrs"].get("milestone") == "host_key_refused"]


class _RefusedThroughTheJumpHost:
    """Two devices behind a jump host whose key changed, reported as netcli reports them."""

    raw_config_keys = frozenset()

    def __init__(self, presented: asyncssh.SSHKey, *, error: BaseException | None = None):
        self.presented = presented
        self.error = error
        self.bound: StepRunBinding | None = None

    async def execute(self, ctx):
        self.bound = host_key_trust.current_step_run()
        for _ in ("r1", "r2"):
            verifier = StepHostKeyVerifier()
            await _from_a_thread(verifier.trusted_keys("dind", 2222))
            await _from_a_thread(verifier.rejected("dind", 2222, _line(self.presented)))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            success=False,
            summary="Evidence collected from 0/2 devices",
            error="Failed on: r1, r2",
            metrics={},
            evidence=[],
            output=None,
        )


@pytest.mark.parametrize(
    "error", [None, HostKeyNotTrustedError("The SSH host key of dind:2222 does not match")]
)
async def test_the_step_says_which_host_it_refused(host_key_api, error):
    host_key_api.keys[("dind", 2222)] = [_line(asyncssh.generate_private_key("ssh-ed25519"))]
    presented = asyncssh.generate_private_key("ssh-ed25519")
    handler = _RefusedThroughTheJumpHost(presented, error=error)
    client = AsyncMock()

    output = await _execute(handler, client)

    assert output.success is False
    [event] = _refusal_events_posted(client)
    assert event["kind"] == "progress"
    assert (event["step_run_id"], event["step_id"]) == ("step-run-1", "collect")
    assert event["message"] == (
        "SSH host key check refused dind:2222 (2 connections): "
        "The SSH host key of dind:2222 does not match"
    )
    assert event["attrs"]["presented_fingerprint"] == _fingerprint(presented)
    # The step's record goes with it.
    assert handler.bound is not None
    assert handler.bound.cancellation_key not in host_key_trust._step_refusals


async def test_a_cancelled_step_says_which_host_it_refused(host_key_api):
    host_key_api.keys[("dind", 2222)] = [_line(asyncssh.generate_private_key("ssh-ed25519"))]
    handler = _RefusedThroughTheJumpHost(
        asyncssh.generate_private_key("ssh-ed25519"), error=asyncio.CancelledError()
    )
    client = AsyncMock()

    with pytest.raises(asyncio.CancelledError):
        await _execute(handler, client)

    [event] = _refusal_events_posted(client)
    assert event["attrs"]["host"] == "dind"


async def test_a_slow_api_cannot_hold_the_step_up(host_key_api, step, monkeypatch, caplog):
    from apps.worker import flow_activities

    monkeypatch.setattr(flow_activities, "_HOST_KEY_REFUSALS_TIMEOUT_SECONDS", 0.05)
    host_key_api.mode = "strict"
    for host in ("r1", "r2", "r3"):
        with pytest.raises(HostKeyNotTrustedError):
            await StepHostKeyVerifier().trusted_keys(host, 22)
    sent: list[str] = []

    async def slow_after_the_first(message, device_id, attrs):
        if sent:
            await asyncio.sleep(60)
        sent.append(attrs["host"])
        return True

    await asyncio.wait_for(
        flow_activities._emit_host_key_refusals(step, slow_after_the_first), timeout=5
    )

    assert sent == ["r1"]
    assert "2 of 3 event(s) not sent" in caplog.text


async def test_a_step_that_refused_nothing_says_nothing(host_key_api):
    class _Connects:
        raw_config_keys = frozenset()

        async def execute(self, ctx):
            return SimpleNamespace(
                success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
            )

    client = AsyncMock()

    await _execute(_Connects(), client)

    assert _refusal_events_posted(client) == []
