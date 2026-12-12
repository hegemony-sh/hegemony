# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step's evidence names what each of its SSH hops agreed on.

``services.connect`` hands transports that advertise
``supports_ssh_algorithm_recorder`` a
:class:`~apps.worker.ssh_algorithms.StepSshAlgorithmRecorder`, and the shell
transport records its own asyncssh sessions with one; ``execute_step`` saves
what they recorded as the step's ``ssh-algorithms`` artifact. The real
transports and the shell transport are dialled against real SSH servers in
``test_connect_host_keys.py`` and ``test_host_key_trust.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.worker import ssh_algorithms
from apps.worker.ssh_algorithms import StepSshAlgorithmRecorder
from apps.worker.step_handlers.services import WorkerHandlerServices
from hegemony_step_sdk import SshAlgorithms

DEVICE = {"id": "dev-1", "name": "r1", "mgmt_host": "10.0.0.1", "mgmt_port": 22}


def agreed(kex: str, mac: str = "") -> SshAlgorithms:
    return SshAlgorithms(
        kex=kex,
        host_key="ssh-ed25519",
        cipher="chacha20-poly1305@openssh.com",
        mac=mac,
        weak_host_key=False,
    )


@pytest.mark.parametrize(
    ("kex", "post_quantum"),
    [
        ("mlkem768x25519-sha256", True),
        ("sntrup761x25519-sha512@openssh.com", True),
        ("curve25519-sha256", False),
        ("ecdh-sha2-nistp256", False),
        ("", False),
    ],
)
def test_a_key_exchange_is_post_quantum_when_it_includes_a_post_quantum_algorithm(
    kex: str, post_quantum: bool
):
    assert ssh_algorithms.is_post_quantum_kex(kex) is post_quantum


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_each_hop_is_recorded_with_the_device_it_served():
    recorder = StepSshAlgorithmRecorder(
        transport_id="netmiko", device=DEVICE, jump_host=("bastion", 2222)
    )

    recorder.record("bastion", 2222, agreed("mlkem768x25519-sha256"))
    recorder.record("10.0.0.1", 22, agreed("curve25519-sha256", mac=""))

    assert ssh_algorithms.current_step_ssh_connections() == [
        {
            "device_id": "dev-1",
            "device_name": "r1",
            "hop": "jump_host",
            "host": "bastion",
            "port": 2222,
            "transport": "netmiko",
            "kex": "mlkem768x25519-sha256",
            "post_quantum_kex": True,
            "host_key": "ssh-ed25519",
            "cipher": "chacha20-poly1305@openssh.com",
            "mac": "",
            "legacy_algorithms": {},
            "weak_host_key": False,
            "legacy_allowed_by_inventory": False,
            "legacy_flag_unneeded": False,
        },
        {
            "device_id": "dev-1",
            "device_name": "r1",
            "hop": "device",
            "host": "10.0.0.1",
            "port": 22,
            "transport": "netmiko",
            "kex": "curve25519-sha256",
            "post_quantum_kex": False,
            "host_key": "ssh-ed25519",
            "cipher": "chacha20-poly1305@openssh.com",
            "mac": "",
            "legacy_algorithms": {},
            "weak_host_key": False,
            "legacy_allowed_by_inventory": False,
            "legacy_flag_unneeded": False,
        },
    ]


@pytest.mark.usefixtures("ssh_algorithm_record")
@pytest.mark.parametrize("transport_id", ["shell", "netconf", "asyncssh", "scrapli"])
def test_a_hop_names_what_only_the_legacy_opt_in_let_through(transport_id: str):
    recorder = StepSshAlgorithmRecorder(transport_id=transport_id, device=DEVICE)

    recorder.record(
        "10.0.0.1",
        22,
        SshAlgorithms(
            kex="diffie-hellman-group14-sha1",
            host_key="ssh-rsa",
            cipher="aes128-ctr",
            mac="hmac-sha1",
        ),
    )

    [entry] = ssh_algorithms.current_step_ssh_connections()
    assert entry["legacy_algorithms"] == {
        "kex": "diffie-hellman-group14-sha1",
        "host_key": "ssh-rsa",
        "mac": "hmac-sha1",
    }
    artifact = ssh_algorithms.current_step_ssh_artifact()
    assert artifact is not None
    assert artifact["legacy_algorithms_used"] is True


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_a_secure_hop_and_an_unknown_transport_name_no_legacy_algorithm():
    secure = SshAlgorithms(
        kex="mlkem768x25519-sha256", host_key="ssh-ed25519", cipher="aes128-ctr", mac=""
    )
    StepSshAlgorithmRecorder(transport_id="netmiko", device=DEVICE).record("10.0.0.1", 22, secure)
    StepSshAlgorithmRecorder(transport_id="no-such-transport", device=DEVICE).record(
        "10.0.0.2", 22, SshAlgorithms(kex="diffie-hellman-group1-sha1")
    )

    entries = ssh_algorithms.current_step_ssh_connections()
    assert [entry["legacy_algorithms"] for entry in entries] == [{}, {}]
    artifact = ssh_algorithms.current_step_ssh_artifact()
    assert artifact is not None
    assert artifact["legacy_algorithms_used"] is False


LEGACY_DEVICE = {
    **DEVICE,
    "access_config": {
        "ssh": {"allow_legacy_ssh": True},
        "jump_host": {"host": "bastion", "port": 2222},
    },
}


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_a_hop_that_did_not_need_its_inventory_flag_is_named_and_warned_about(caplog):
    """The device is allowed legacy SSH but agreed on secure algorithms: the flag can go."""
    recorder = StepSshAlgorithmRecorder(
        transport_id="asyncssh", device=LEGACY_DEVICE, jump_host=("bastion", 2222)
    )

    with caplog.at_level("WARNING", logger=ssh_algorithms.logger.name):
        recorder.record("bastion", 2222, agreed("mlkem768x25519-sha256"))
        recorder.record("10.0.0.1", 22, agreed("mlkem768x25519-sha256"))

    jump, device = ssh_algorithms.current_step_ssh_connections()
    # The device's flag is not the jump host's.
    assert jump["legacy_allowed_by_inventory"] is False
    assert jump["legacy_flag_unneeded"] is False
    assert device["legacy_allowed_by_inventory"] is True
    assert device["legacy_flag_unneeded"] is True
    artifact = ssh_algorithms.current_step_ssh_artifact()
    assert artifact is not None
    assert artifact["legacy_flags_unneeded"] is True
    [warning] = caplog.records
    assert "access_config.ssh.allow_legacy_ssh" in warning.getMessage()
    assert "no longer needed" in warning.getMessage()


@pytest.mark.usefixtures("ssh_algorithm_record")
@pytest.mark.parametrize(
    "algorithms",
    [
        SshAlgorithms(kex="diffie-hellman-group14-sha1", host_key="ssh-ed25519"),
        # A small RSA key signs with a secure algorithm name.
        SshAlgorithms(kex="mlkem768x25519-sha256", host_key="rsa-sha2-256", weak_host_key=True),
    ],
)
def test_a_hop_that_needed_its_inventory_flag_is_not_warned_about(algorithms, caplog):
    """A legacy algorithm or a weak host key means the flag is still needed."""
    recorder = StepSshAlgorithmRecorder(transport_id="asyncssh", device=LEGACY_DEVICE)

    with caplog.at_level("WARNING", logger=ssh_algorithms.logger.name):
        recorder.record("10.0.0.1", 22, algorithms)

    [entry] = ssh_algorithms.current_step_ssh_connections()
    assert entry["legacy_allowed_by_inventory"] is True
    assert entry["legacy_flag_unneeded"] is False
    assert entry["weak_host_key"] is algorithms.weak_host_key
    artifact = ssh_algorithms.current_step_ssh_artifact()
    assert artifact is not None
    assert artifact["legacy_flags_unneeded"] is False
    assert not any("no longer needed" in record.getMessage() for record in caplog.records)


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_a_transport_whose_lists_are_unknown_never_says_the_flag_is_unneeded(caplog):
    """Without the transport's lists, a weak algorithm cannot be told from a secure one."""
    recorder = StepSshAlgorithmRecorder(transport_id="no-such-transport", device=LEGACY_DEVICE)

    with caplog.at_level("WARNING", logger=ssh_algorithms.logger.name):
        recorder.record("10.0.0.1", 22, SshAlgorithms(kex="diffie-hellman-group1-sha1"))

    [entry] = ssh_algorithms.current_step_ssh_connections()
    assert entry["legacy_algorithms"] == {}
    assert entry["legacy_flag_unneeded"] is False
    assert caplog.records == []


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_a_host_key_of_unknown_strength_never_says_the_flag_is_unneeded(caplog):
    """A key the transport could not classify may be a weak one."""
    recorder = StepSshAlgorithmRecorder(transport_id="asyncssh", device=LEGACY_DEVICE)

    with caplog.at_level("WARNING", logger=ssh_algorithms.logger.name):
        recorder.record(
            "10.0.0.1", 22, SshAlgorithms(kex="mlkem768x25519-sha256", host_key="rsa-sha2-256")
        )

    [entry] = ssh_algorithms.current_step_ssh_connections()
    assert entry["weak_host_key"] is None
    assert entry["legacy_flag_unneeded"] is False
    assert caplog.records == []


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_a_jump_host_that_did_not_need_its_own_flag_is_named():
    device = {
        **DEVICE,
        "access_config": {"jump_host": {"host": "bastion", "allow_legacy_ssh": True}},
    }
    recorder = StepSshAlgorithmRecorder(
        transport_id="asyncssh", device=device, jump_host=("bastion", 22)
    )

    recorder.record("bastion", 22, agreed("mlkem768x25519-sha256"))
    recorder.record("10.0.0.1", 22, agreed("mlkem768x25519-sha256"))

    jump, target = ssh_algorithms.current_step_ssh_connections()
    assert jump["legacy_flag_unneeded"] is True
    assert target["legacy_allowed_by_inventory"] is False


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_a_legacy_hop_past_the_cap_still_counts(monkeypatch):
    """A hop left out at the cap is unknown, but its legacy use is not hidden."""
    monkeypatch.setattr(ssh_algorithms, "_MAX_RECORDED", 1)
    recorder = StepSshAlgorithmRecorder(transport_id="asyncssh", device=DEVICE)

    recorder.record("10.0.0.1", 22, agreed("mlkem768x25519-sha256"))
    recorder.record("10.0.0.2", 22, agreed("diffie-hellman-group14-sha1"))

    artifact = ssh_algorithms.current_step_ssh_artifact()
    assert artifact is not None
    assert len(artifact["connections"]) == 1
    assert artifact["truncated"] is True
    assert artifact["legacy_algorithms_used"] is True


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_a_reconnect_that_agrees_on_the_same_adds_nothing():
    recorder = StepSshAlgorithmRecorder(transport_id="asyncssh", device=DEVICE)

    recorder.record("10.0.0.1", 22, agreed("curve25519-sha256"))
    recorder.record("10.0.0.1", 22, agreed("curve25519-sha256"))

    assert len(ssh_algorithms.current_step_ssh_connections()) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("ssh_algorithm_record")
async def test_a_record_from_an_executor_thread_reaches_the_step():
    """netmiko reports from an executor thread, which does not see the context."""
    recorder = StepSshAlgorithmRecorder(transport_id="netmiko", device=DEVICE)

    await asyncio.get_running_loop().run_in_executor(
        None, recorder.record, "10.0.0.1", 22, agreed("curve25519-sha256")
    )

    [entry] = ssh_algorithms.current_step_ssh_connections()
    assert entry["kex"] == "curve25519-sha256"


def test_outside_a_step_nothing_is_recorded():
    recorder = StepSshAlgorithmRecorder(transport_id="asyncssh", device=DEVICE)

    recorder.record("10.0.0.1", 22, agreed("curve25519-sha256"))

    assert ssh_algorithms.current_step_ssh_connections() == []


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_a_connection_that_kept_no_key_exchange_messages_records_nothing():
    recorder = StepSshAlgorithmRecorder(transport_id="shell", device=DEVICE)

    recorder.record_connection("10.0.0.1", 22, SimpleNamespace())

    assert ssh_algorithms.current_step_ssh_connections() == []


def test_the_artifact_says_whether_every_hop_was_post_quantum():
    def entry(kex: str) -> dict[str, Any]:
        return {"kex": kex, "post_quantum_kex": ssh_algorithms.is_post_quantum_kex(kex)}

    mixed = [entry("mlkem768x25519-sha256"), entry("curve25519-sha256")]
    assert ssh_algorithms.ssh_algorithms_artifact(mixed)["post_quantum_kex"] is False
    pq = [entry("mlkem768x25519-sha256")]
    assert ssh_algorithms.ssh_algorithms_artifact(pq) == {
        "connections": pq,
        "post_quantum_kex": True,
        "legacy_algorithms_used": False,
        "legacy_flags_unneeded": False,
        "truncated": False,
    }


@pytest.mark.usefixtures("ssh_algorithm_record")
def test_hops_past_the_cap_mark_the_record_incomplete(monkeypatch):
    """A left-out hop's key exchange is unknown, so the step does not claim post-quantum."""
    monkeypatch.setattr(ssh_algorithms, "_MAX_RECORDED", 1)
    recorder = StepSshAlgorithmRecorder(transport_id="asyncssh", device=DEVICE)

    recorder.record("10.0.0.1", 22, agreed("mlkem768x25519-sha256"))
    recorder.record("10.0.0.2", 22, agreed("mlkem768x25519-sha256"))

    artifact = ssh_algorithms.current_step_ssh_artifact()
    assert artifact is not None
    assert [entry["host"] for entry in artifact["connections"]] == ["10.0.0.1"]
    assert (artifact["truncated"], artifact["post_quantum_kex"]) == (True, False)


# --- what connect() hands the transport --------------------------------------------------


class _Plain:
    # connect() refuses a transport that cannot check SSH host keys.
    supports_host_key_verifier = True
    built: list[dict[str, Any]] = []

    def __init__(self, spec, **kwargs) -> None:
        _Plain.built.append(kwargs)


class _Recording(_Plain):
    supports_ssh_algorithm_recorder = True


@pytest.fixture
def connect_env(monkeypatch, host_key_api):
    monkeypatch.setattr("apps.worker.egress_gate.enforce_worker_dial", lambda *a, **k: None)
    monkeypatch.setattr(
        "apps.worker.template_resolver.get_run_org_context", lambda: ("org", "slug", "")
    )
    monkeypatch.setattr(
        "apps.worker.template_resolver.resolve_template_ref_sync",
        lambda ref, **kwargs: {"user": "admin", "pass": "pass-word"}.get(ref, ""),
    )
    _Plain.built = []


def _device(**access: Any) -> dict[str, Any]:
    return DEVICE | {
        "access_config": {
            "ssh": {"username_ref": "user", "password_ref": "pass", "transport": "custom"},
            **access,
        }
    }


def test_a_transport_that_reports_algorithms_gets_a_recorder(monkeypatch, connect_env):
    monkeypatch.setattr("packages.core.transports.get_transport_class", lambda _: _Recording)
    jump = {"host": "bastion", "port": 2222, "username_ref": "user", "password_ref": "pass"}

    WorkerHandlerServices().connect(_device(jump_host=jump))

    recorder = _Plain.built[-1]["ssh_algorithm_recorder"]
    assert isinstance(recorder, StepSshAlgorithmRecorder)
    assert recorder._jump_host == ("bastion", 2222)
    assert recorder._transport_id == "custom"


def test_an_older_transport_gets_no_recorder(monkeypatch, connect_env):
    monkeypatch.setattr("packages.core.transports.get_transport_class", lambda _: _Plain)

    WorkerHandlerServices().connect(_device())

    assert "ssh_algorithm_recorder" not in _Plain.built[-1]


# --- execute_step saves the record --------------------------------------------------------


def _step_input():
    from apps.worker.flow_activities import StepInput

    return StepInput(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="s1",
        name="Show version",
        tags={"phase": "VERIFY", "kind": "ACTION"},
        handler="fake.ssh",
        config={},
        params={},
        timeout_seconds=60,
        target_devices_by_role={},
    )


async def _execute(
    handler: Any, saved: list[dict[str, Any]] | None = None
) -> tuple[Any, list[dict[str, Any]]]:
    """Run ``execute_step`` with ``handler``; returns its output and the saved artifacts."""
    from apps.worker.flow_activities import execute_step

    saved = [] if saved is None else saved

    async def fake_save_artifact(*, artifact, **kwargs):
        saved.append(artifact)
        return True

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
        patch("apps.worker.flow_activities._save_artifact", new=fake_save_artifact),
        patch("apps.worker.flow_activities._get_http_client", return_value=AsyncMock()),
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
        output = await execute_step(_step_input())
    return output, saved


class _Dialling:
    """A handler whose transport reports one hop, the way netmiko does: from a thread."""

    raw_config_keys = frozenset()

    def __init__(self, *, error: BaseException | None = None) -> None:
        self.error = error

    async def execute(self, ctx):
        recorder = StepSshAlgorithmRecorder(transport_id="netmiko", device=DEVICE)
        await asyncio.get_running_loop().run_in_executor(
            None, recorder.record, "10.0.0.1", 22, agreed("curve25519-sha256", mac="")
        )
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
        )


@pytest.mark.asyncio
async def test_the_step_saves_what_its_hops_agreed_on():
    output, saved = await _execute(_Dialling())

    assert output.success is True
    [artifact] = saved
    assert artifact["kind"] == "transport_meta"
    assert artifact["name"] == "ssh-algorithms"
    assert artifact["content_json"]["post_quantum_kex"] is False
    [entry] = artifact["content_json"]["connections"]
    assert (entry["device_name"], entry["kex"]) == ("r1", "curve25519-sha256")


@pytest.mark.asyncio
async def test_a_step_that_fails_after_connecting_still_saves_the_record():
    output, saved = await _execute(_Dialling(error=RuntimeError("the device closed the session")))

    assert output.success is False
    assert [artifact["name"] for artifact in saved] == ["ssh-algorithms"]


@pytest.mark.asyncio
async def test_a_cancelled_step_still_saves_the_record():
    saved: list[dict[str, Any]] = []

    with pytest.raises(asyncio.CancelledError):
        await _execute(_Dialling(error=asyncio.CancelledError()), saved)

    assert [artifact["name"] for artifact in saved] == ["ssh-algorithms"]


@pytest.mark.asyncio
async def test_a_step_without_ssh_saves_no_record():
    class _Quiet:
        raw_config_keys = frozenset()

        async def execute(self, ctx):
            return SimpleNamespace(
                success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
            )

    _, saved = await _execute(_Quiet())

    assert saved == []
