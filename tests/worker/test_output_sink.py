# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Phase B transport output sink: batching, sanitization, and injection.

Pins the live-streaming bridge from device transports to the Logs tab:
the sink's flush behavior (bytes/interval/hard-split), its sanitization
(ANSI, CRLF, credential redaction), the thread-marshalling path netmiko
uses, and the host-side feature-detected injection into transports and the
shell transport's streaming execution path.
"""

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from apps.worker.output_sink import (
    FLUSH_BYTES,
    FLUSH_INTERVAL_SECONDS,
    HARD_SPLIT_BYTES,
    TransportOutputSink,
    build_output_sink,
    reset_step_emit_progress,
    set_step_emit_progress,
)
from apps.worker.shell_transport import AsyncSSHShellTransport

DEVICE_UUID = str(uuid4())


class _Recorder:
    def __init__(self):
        self.events: list[tuple[str, str | None, dict[str, Any] | None]] = []

    async def __call__(self, message, device_id, attrs):
        self.events.append((message, device_id, attrs))
        return True


@pytest.fixture
def recorder():
    return _Recorder()


@pytest.fixture
def bound_emit(recorder):
    token = set_step_emit_progress(recorder)
    yield recorder
    reset_step_emit_progress(token)


class TestSinkBatching:
    async def test_small_push_flushes_after_interval(self, recorder):
        sink = TransportOutputSink(recorder, device_name="sw1")
        await sink.push("hello\n")
        assert recorder.events == []
        await asyncio.sleep(0.7)
        assert len(recorder.events) == 1
        message, _, attrs = recorder.events[0]
        assert message == "hello\n"
        assert attrs == {"milestone": "output", "stream": "stdout", "device_name": "sw1"}

    async def test_large_push_flushes_immediately(self, recorder):
        sink = TransportOutputSink(recorder)
        await sink.push("x" * FLUSH_BYTES)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(recorder.events) == 1

    async def test_flush_drains_pending(self, recorder):
        sink = TransportOutputSink(recorder)
        await sink.push("partial")
        await sink.flush()
        assert [e[0] for e in recorder.events] == ["partial"]

    async def test_streams_batch_independently(self, recorder):
        sink = TransportOutputSink(recorder)
        await sink.push("out", stream="stdout")
        await sink.push("err", stream="stderr")
        await sink.flush()
        assert {(e[0], e[2]["stream"]) for e in recorder.events} == {
            ("out", "stdout"),
            ("err", "stderr"),
        }

    async def test_hard_split_on_oversized_batch(self, recorder):
        sink = TransportOutputSink(recorder)
        await sink.push("y" * (HARD_SPLIT_BYTES + 100))
        await sink.flush()
        assert [len(e[0]) for e in recorder.events] == [HARD_SPLIT_BYTES, 100]

    async def test_push_from_thread_marshals_to_loop(self, recorder):
        sink = TransportOutputSink(recorder)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, sink.push_from_thread, "from-thread\n")
        await loop.run_in_executor(None, sink.flush_from_thread)
        assert [e[0] for e in recorder.events] == ["from-thread\n"]

    async def test_emit_failure_never_raises(self):
        async def _boom(message, device_id, attrs):
            raise RuntimeError("emit failed")

        sink = TransportOutputSink(_boom)
        await sink.push("text")
        await sink.flush()  # must not raise

    async def test_inflight_batch_is_never_overtaken(self):
        """A slow in-flight emission must not be passed by a later batch,
        and flush() must join it before draining the rest."""
        order: list[str] = []
        gate = asyncio.Event()
        blocked_once = False

        async def _emit(message, device_id, attrs):
            nonlocal blocked_once
            if not blocked_once:
                blocked_once = True
                await gate.wait()
            order.append(message)
            return True

        sink = TransportOutputSink(_emit)
        await sink.push("A" * FLUSH_BYTES)  # size flush: task pops A, blocks in emit
        await asyncio.sleep(0)
        await sink.push("B" * FLUSH_BYTES)  # second flush queues behind A's lock
        flush_task = asyncio.create_task(sink.flush())
        await asyncio.sleep(0)
        assert order == []  # nothing emitted while A is blocked
        assert not flush_task.done()  # flush waits for the in-flight batch
        gate.set()
        await flush_task
        assert order == ["A" * FLUSH_BYTES, "B" * FLUSH_BYTES]


class TestSinkSanitization:
    async def test_ansi_and_crlf_normalized(self, recorder):
        sink = TransportOutputSink(recorder)
        await sink.push("\x1b[31mred\x1b[0m line\r\nnext\rlast")
        await sink.flush()
        assert recorder.events[0][0] == "red line\nnext\nlast"

    async def test_credentials_redacted(self, recorder):
        sink = TransportOutputSink(recorder, redact_values=("hunter2", "s3cretkey"))
        await sink.push("password hunter2 and key s3cretkey end")
        await sink.flush()
        assert recorder.events[0][0] == "password [redacted] and key [redacted] end"

    async def test_multi_line_credential_redacted_line_by_line(self, recorder):
        """A private key the device echoes reformatted (other line endings,
        indentation) is masked line by line, not only when it is whole."""
        key = "-----BEGIN KEY-----\nAAAAB3NzaC1yc2EAAAADAQAB\nZm9vYmFyYmF6cXV4\n-----END KEY-----"
        sink = TransportOutputSink(recorder, redact_values=(key,))
        await sink.push("key:\r\n  AAAAB3NzaC1yc2EAAAADAQAB\r\n  Zm9vYmFyYmF6cXV4\r\n")
        await sink.flush()
        streamed = recorder.events[0][0]
        assert "AAAAB3NzaC1yc2EAAAADAQAB" not in streamed
        assert "Zm9vYmFyYmF6cXV4" not in streamed

    async def test_short_values_not_redacted_but_warned(self, recorder, caplog):
        """Sub-REDACT_MIN_CHARS values would shred ordinary output — they are
        never redacted, but dropping one must be operationally visible."""
        with caplog.at_level(logging.WARNING, logger="apps.worker.output_sink"):
            sink = TransportOutputSink(recorder, redact_values=("a", ""))
        assert any("will not be redacted" in r.getMessage() for r in caplog.records)
        await sink.push("a normal line")
        await sink.flush()
        assert recorder.events[0][0] == "a normal line"

    async def test_secret_split_across_flush_boundary_still_redacted(self, recorder):
        """A credential straddling a non-final flush must not leak in halves:
        the sink withholds a tail so the secret is whole in some window."""
        sink = TransportOutputSink(recorder, redact_values=("hunter2",))
        head = "x" * FLUSH_BYTES + " password hun"
        await sink.push(head)  # size flush (non-final) ends mid-secret
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert recorder.events  # the first batch was emitted before the tail
        await sink.push("ter2 done")
        await sink.flush()
        combined = "".join(e[0] for e in recorder.events)
        assert "hunter2" not in combined
        assert combined == ("x" * FLUSH_BYTES) + " password [redacted] done"

    async def test_secret_registered_after_construction_redacts_split_flushes(self, recorder):
        """A secret resolved after the sink was built (a later device's
        credentials, a mid-step secret()) must still redact: the sink
        snapshots the live registry at every flush — holdback included — so
        the value cannot leak even when split across two batches."""
        from apps.worker.secret_registry import (
            bind_step_secrets,
            current_step_secrets,
            register_step_secrets,
            reset_step_secrets,
        )

        token = bind_step_secrets()
        try:
            sink = TransportOutputSink(recorder, registry=current_step_secrets())
            register_step_secrets("late-secret-value")
            head = "x" * FLUSH_BYTES + " password late-secr"
            await sink.push(head)  # size flush (non-final) ends mid-secret
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert recorder.events  # the first batch was emitted before the tail
            await sink.push("et-value done")
            await sink.flush()
        finally:
            reset_step_secrets(token)

        combined = "".join(e[0] for e in recorder.events)
        assert "late-secret-value" not in combined
        assert combined == ("x" * FLUSH_BYTES) + " password [redacted] done"

    @staticmethod
    def _assert_no_fragment(events: list[str], secret: str) -> None:
        """No event carries the secret or a 2+ char head/tail split of it."""
        for message in events:
            assert secret not in message
        for i in range(2, len(secret) - 1):
            head, tail = secret[:i], secret[i:]
            for first, second in zip(events, events[1:], strict=False):
                assert not (first.endswith(head) and second.startswith(tail))

    async def test_secret_ending_at_batch_end_redacted_whole(self, recorder):
        """A complete credential that ends exactly where a size flush fires
        is held back whole, not split between the batch and its tail."""
        sink = TransportOutputSink(recorder, redact_values=("hunter2-secret",))
        await sink.push("x" * FLUSH_BYTES + "hunter2-secret")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert recorder.events  # the size flush emitted a first batch
        await sink.flush()
        messages = [e[0] for e in recorder.events]
        self._assert_no_fragment(messages, "hunter2-secret")
        assert "".join(messages) == "x" * FLUSH_BYTES + "[redacted]"

    async def test_secret_at_end_of_interval_flush_redacted_whole(self, recorder):
        """The interval flush of a short echoed command line keeps a
        credential at its end intact for redaction."""
        sink = TransportOutputSink(recorder, redact_values=("hunter2-secret",))
        await sink.push("$ login --pass hunter2-secret\n")
        await asyncio.sleep(FLUSH_INTERVAL_SECONDS + 0.2)
        await sink.flush()
        messages = [e[0] for e in recorder.events]
        self._assert_no_fragment(messages, "hunter2-secret")
        assert "".join(messages) == "$ login --pass [redacted]\n"

    async def test_secrets_of_different_lengths_near_boundary(self, recorder):
        """Several credentials around the cut all redact, including a short
        one inside the tail of a longer, still incomplete one."""
        secrets = ("short-key", "a-much-longer-secret-value")
        sink = TransportOutputSink(recorder, redact_values=secrets)
        await sink.push("x" * (FLUSH_BYTES - 12) + "short-key " + "a-much-longer-sec")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await sink.push("ret-value short-key done")
        await sink.flush()
        messages = [e[0] for e in recorder.events]
        for secret in secrets:
            self._assert_no_fragment(messages, secret)
        assert "".join(messages) == (
            "x" * (FLUSH_BYTES - 12) + "[redacted] [redacted] [redacted] done"
        )

    async def test_short_secret_inside_an_incomplete_longer_one(self, recorder):
        """A batch that ends right after a short credential embedded in a
        longer, still incomplete one keeps the longer one whole."""
        secrets = ("short-key", "token-short-key-tail")
        sink = TransportOutputSink(recorder, redact_values=secrets)
        await sink.push("x" * FLUSH_BYTES + "token-short-key")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await sink.push("-tail done")
        await sink.flush()
        messages = [e[0] for e in recorder.events]
        for secret in secrets:
            self._assert_no_fragment(messages, secret)
        assert "".join(messages) == "x" * FLUSH_BYTES + "[redacted] done"

    async def test_repeated_characters_keep_the_holdback_bounded(self, recorder):
        """Output that is one long run of a credential's own characters still
        streams, and the retained tail stays bounded."""
        sink = TransportOutputSink(recorder, redact_values=("aaaa",))
        for _ in range(8):
            await sink.push("a" * FLUSH_BYTES)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert max(sink._buffer_sizes.values()) < FLUSH_BYTES
        assert recorder.events, "nothing streamed before the final flush"
        await sink.flush()
        assert "".join(e[0] for e in recorder.events) == "[redacted]" * (8 * FLUSH_BYTES // 4)

    async def test_secret_at_every_offset_around_flush_size(self):
        """Sweep the credential's position across the size-flush boundary:
        the joined output never contains it, whole or split."""
        secret = "hunter2-secret"
        for offset in range(FLUSH_BYTES - 2 * len(secret), FLUSH_BYTES + 2):
            recorder = _Recorder()
            sink = TransportOutputSink(recorder, redact_values=(secret,))
            await sink.push("x" * offset + secret + " tail")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await sink.push(" more")
            await sink.flush()
            messages = [e[0] for e in recorder.events]
            self._assert_no_fragment(messages, secret)
            assert "".join(messages) == "x" * offset + "[redacted] tail more", offset

    async def test_plain_output_still_emits_before_tail(self, recorder):
        """Without a credential near the cut, the size flush emits all but
        the holdback tail."""
        sink = TransportOutputSink(recorder, redact_values=("hunter2-secret",))
        await sink.push("y" * (FLUSH_BYTES + 20))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert [e[0] for e in recorder.events] == ["y" * (FLUSH_BYTES + 20 - 13)]
        await sink.flush()
        assert "".join(e[0] for e in recorder.events) == "y" * (FLUSH_BYTES + 20)


class TestBuildOutputSink:
    async def test_returns_none_without_step_binding(self):
        assert build_output_sink(device_id=DEVICE_UUID) is None

    async def test_uuid_device_id_forwarded(self, bound_emit):
        sink = build_output_sink(device_id=DEVICE_UUID, device_name="sw1")
        assert sink is not None
        await sink.push("line")
        await sink.flush()
        assert bound_emit.events[0][1] == DEVICE_UUID

    async def test_worker_thread_builds_working_sink(self, recorder):
        """asyncio.to_thread propagates the contextvars but has no running
        loop — the sink must still build (from the loop captured at bind
        time, as in _execute_step_scoped) and work."""
        tokens = set_step_emit_progress(recorder)
        try:
            sink = await asyncio.to_thread(build_output_sink, device_id=DEVICE_UUID)
            assert sink is not None
            await sink.push("from-thread")
            await sink.flush()
            assert [e[0] for e in recorder.events] == ["from-thread"]
        finally:
            reset_step_emit_progress(tokens)

    async def test_non_uuid_device_id_withheld(self, bound_emit):
        """The event endpoint 400s non-UUID device ids — never forward one."""
        sink = build_output_sink(device_id="192.0.2.1", device_name="sw1")
        assert sink is not None
        await sink.push("line")
        await sink.flush()
        message, device_id, attrs = bound_emit.events[0]
        assert device_id is None
        assert attrs["device_name"] == "sw1"


@pytest.mark.usefixtures("host_key_api")
class TestConnectInjection:
    """connect() passes a sink only to transports that advertise support.

    Every fake says it checks SSH host keys: connect() refuses one that cannot.
    """

    def _connect(self, monkeypatch, transport_cls, bound: bool):
        from apps.worker.step_handlers.services import WorkerHandlerServices

        monkeypatch.setattr(
            "packages.core.transports.get_transport_class", lambda _tid: transport_cls
        )
        monkeypatch.setattr(
            "apps.worker.template_resolver.resolve_template_ref_sync",
            lambda ref, **kw: "resolved",
        )
        monkeypatch.setattr(
            "apps.worker.template_resolver.get_run_org_context", lambda: (None, None, None)
        )
        monkeypatch.setattr("apps.worker.egress_gate.enforce_worker_dial", lambda *a, **k: None)

        device = {
            "id": DEVICE_UUID,
            "name": "sw1",
            "mgmt_host": "192.0.2.9",
            # A transport from another plugin; the fakes say they check host keys.
            "access_config": {
                "ssh": {"username_ref": "u", "password_ref": "p", "transport": "fake"}
            },
        }
        recorder = _Recorder()
        token = set_step_emit_progress(recorder) if bound else None
        try:
            return WorkerHandlerServices().connect(device)
        finally:
            if token is not None:
                reset_step_emit_progress(token)

    async def test_supporting_transport_receives_sink(self, monkeypatch):
        class _Transport:
            supports_host_key_verifier = True
            supports_output_sink = True

            def __init__(
                self,
                spec,
                *,
                cancellation_registry=None,
                step_run_id=None,
                host_key_verifier=None,
                output_sink=None,
            ):
                self.host_key_verifier = host_key_verifier
                self.output_sink = output_sink

        transport = self._connect(monkeypatch, _Transport, bound=True)
        assert transport.output_sink is not None

    async def test_legacy_transport_gets_no_sink_kwarg(self, monkeypatch):
        class _Legacy:
            supports_host_key_verifier = True

            def __init__(
                self, spec, *, cancellation_registry=None, step_run_id=None, host_key_verifier=None
            ):
                self.host_key_verifier = host_key_verifier

        transport = self._connect(monkeypatch, _Legacy, bound=True)
        assert transport.host_key_verifier is not None

    async def test_no_step_binding_means_no_sink(self, monkeypatch):
        class _Transport:
            supports_host_key_verifier = True
            supports_output_sink = True

            def __init__(
                self,
                spec,
                *,
                cancellation_registry=None,
                step_run_id=None,
                host_key_verifier=None,
                output_sink=None,
            ):
                self.host_key_verifier = host_key_verifier
                self.output_sink = output_sink

        transport = self._connect(monkeypatch, _Transport, bound=False)
        assert transport.output_sink is None


class _FakeReader:
    def __init__(self, chunks: list[str]):
        self._chunks = list(chunks)

    async def read(self, _n: int) -> str:
        return self._chunks.pop(0) if self._chunks else ""


class _HangingReader:
    async def read(self, _n: int) -> str:
        await asyncio.sleep(3600)
        return ""


class _FakeProcess:
    """Process double with the async-context surface _run_streaming relies on."""

    def __init__(self, stdout: Any, stderr: Any, exit_status: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.wait = AsyncMock(return_value=SimpleNamespace(exit_status=exit_status))
        self.kill = MagicMock()
        self.closed = False

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


class TestShellStreaming:
    async def test_streams_chunks_and_captures_result(self, recorder):
        sink = TransportOutputSink(recorder)
        process = _FakeProcess(
            stdout=_FakeReader(["chunk-1 ", "chunk-2"]),
            stderr=_FakeReader(["warn"]),
        )
        connection = MagicMock()
        connection.create_process = AsyncMock(return_value=process)

        transport = AsyncSSHShellTransport(connection, host="h", output_sink=sink)
        assert transport.streams_exec_output is True

        result = await transport.run("ls /var", timeout=5)

        assert result.stdout == "chunk-1 chunk-2"
        assert result.stderr == "warn"
        assert result.exit_code == 0
        # The run flushed the sink: marker + chunks reached the recorder.
        stdout_text = "".join(e[0] for e in recorder.events if e[2]["stream"] == "stdout")
        assert stdout_text.startswith("$ ls /var\n")
        assert "chunk-1 chunk-2" in stdout_text
        assert [e[0] for e in recorder.events if e[2]["stream"] == "stderr"] == ["warn"]
        # The process channel was closed via its async context manager.
        assert process.closed is True

    async def test_timeout_kills_process_and_closes_channel(self, recorder):
        """The failure path must not leak the remote command or its channel:
        a timeout kills the process AND exits the async context (close +
        wait_closed) before the TimeoutError reaches the caller."""
        sink = TransportOutputSink(recorder)
        process = _FakeProcess(stdout=_HangingReader(), stderr=_FakeReader([]))
        connection = MagicMock()
        connection.create_process = AsyncMock(return_value=process)
        transport = AsyncSSHShellTransport(connection, host="h", output_sink=sink)

        with pytest.raises(TimeoutError, match="timed out"):
            await transport.run("sleep 999", timeout=0.05)

        process.kill.assert_called_once()
        assert process.closed is True

    async def test_open_shell_redacts_all_resolved_credentials(
        self, monkeypatch, bound_emit, host_key_api
    ):
        """The shell sink's redaction set must carry every credential the
        session resolved: device password, enable secret, bastion password
        and key — none may leak through streamed output."""
        from apps.worker.shell_transport import open_shell_transport

        host_key_api.mode = "off"  # host keys are not what this test is about

        secrets = {
            "user-ref": "deploy-user",
            "pass-ref": "device-pass",
            "enable-ref": "enable-pass",
            "jump-user-ref": "jump-user",
            "jump-pass-ref": "bastion-pass",
            "jump-key-ref": "bastion-private-key-pem",
        }

        async def fake_connect(host, **kwargs):
            connection = MagicMock()
            connection.close = MagicMock()
            connection.wait_closed = AsyncMock()
            return connection

        async def fake_resolve(ref, *, source):
            return secrets[ref]

        monkeypatch.setattr("asyncssh.connect", fake_connect)
        monkeypatch.setattr("asyncssh.import_private_key", MagicMock(return_value=MagicMock()))
        monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)
        monkeypatch.setattr(
            "apps.worker.egress_gate.enforce_worker_dial_async", AsyncMock(return_value=None)
        )

        device = {
            "id": DEVICE_UUID,
            "name": "srv1",
            "mgmt_host": "192.0.2.10",
            "access_config": {
                "ssh": {"username_ref": "user-ref", "password_ref": "pass-ref"},
                "enable": {"password_ref": "enable-ref"},
                "jump_host": {
                    "host": "bastion",
                    "username_ref": "jump-user-ref",
                    "password_ref": "jump-pass-ref",
                    "private_key_ref": "jump-key-ref",
                },
            },
        }
        transport = await open_shell_transport(device, connect_timeout=7)
        sink = transport._output_sink
        assert sink is not None
        assert set(sink._merged_secrets()) == {
            "device-pass",
            "enable-pass",
            "bastion-pass",
            "bastion-private-key-pem",
        }

    async def test_without_sink_uses_buffered_exec(self):
        connection = MagicMock()
        connection.run = AsyncMock(
            return_value=SimpleNamespace(exit_status=0, stdout="out", stderr="")
        )
        transport = AsyncSSHShellTransport(connection, host="h")
        assert transport.streams_exec_output is False

        result = await transport.run("uname -a")
        assert result.stdout == "out"
        connection.run.assert_awaited_once()
        connection.create_process.assert_not_called()
