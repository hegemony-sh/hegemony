# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Transport output sink: live terminal streaming for device I/O.

See ``docs/architecture/output-streaming.md``. The host builds one
sink per ``connect()``/``open_shell()`` call and hands it to transports that
advertise ``supports_output_sink``. Transports push raw session chunks; the
sink batches, sanitizes, and emits them as ``kind=progress`` run events with
``attrs={"milestone": "output", "stream": ...}`` — the shape the UI's Logs
tab streams — via the step's bound ``emit_progress`` callback.

Design points:

- **Batching**: flush at ``FLUSH_BYTES`` or after ``FLUSH_INTERVAL_SECONDS``
  since the first buffered chunk, whichever comes first; oversized batches
  are hard-split at ``HARD_SPLIT_BYTES``. Every emitted event is one HTTP
  POST plus one row-locked insert host-side, so chunk cadence (2-2.5 s
  timing-mode polls) usually maps to one event per poll.
- **Sanitization**: ANSI/VT100 escapes are stripped (the asyncssh timing PTY
  is vt100), CRLF is normalized, and every resolved credential value the
  host knows for this connection (device password, enable secret, bastion
  credentials) is redacted before anything leaves the worker.
- **Thread safety**: netmiko streams from a ``run_in_executor`` thread;
  ``push_from_thread`` marshals chunks onto the owning event loop.
- **Best-effort**: like ``emit_progress`` itself, the sink never raises into
  the transport; a failed emit is dropped (evidence artifacts remain the
  durable record).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
from collections.abc import Awaitable, Callable, Collection
from typing import Any

# Redaction floor and marker are owned by the step-scoped secret registry
# (see its docstrings for the rationale); REDACT_MIN_CHARS stays re-exported
# here as the documented streaming-redaction contract.
from .secret_registry import (
    REDACT_MIN_CHARS,
    REDACTED as _REDACTED,
    current_step_secrets,
    secret_lines,
)

logger = logging.getLogger(__name__)

# Emission callback signature bound by execute_step:
# async (message, device_id, attrs) -> bool
EmitProgress = Callable[[str, str | None, dict[str, Any] | None], Awaitable[bool]]

#: Step-scoped emit_progress binding. Set around ``handler.execute`` so
#: host-side connection factories (``connect()``, ``open_shell()``) can build
#: sinks without widening the SDK ``HandlerServices`` signature.
_current_emit_progress: contextvars.ContextVar[EmitProgress | None] = contextvars.ContextVar(
    "hegemony_step_emit_progress", default=None
)

#: The event loop owning the step's emit_progress, captured at bind time.
#: ``asyncio.to_thread`` propagates contextvars but not a running loop, so a
#: handler calling ``services.connect`` from a worker thread still needs the
#: loop to build a working sink.
_current_loop: contextvars.ContextVar[asyncio.AbstractEventLoop | None] = contextvars.ContextVar(
    "hegemony_step_loop", default=None
)

FLUSH_BYTES = 1024
FLUSH_INTERVAL_SECONDS = 0.5
HARD_SPLIT_BYTES = 16_384

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]")


def set_step_emit_progress(
    callback: EmitProgress,
) -> tuple[contextvars.Token, contextvars.Token]:
    """Bind the step's emit_progress for sink construction; returns reset tokens.

    When called on the event loop (the production path), the loop is captured
    alongside the callback so ``build_output_sink`` works even when a handler
    reaches ``services.connect`` from a worker thread. Callers without a
    running loop still bind — sinks then require one at build time.
    """
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    return (
        _current_emit_progress.set(callback),
        _current_loop.set(loop),
    )


def reset_step_emit_progress(tokens: tuple[contextvars.Token, contextvars.Token]) -> None:
    """Unbind the step's emit_progress binding."""
    emit_token, loop_token = tokens
    _current_emit_progress.reset(emit_token)
    _current_loop.reset(loop_token)


def get_step_emit_progress() -> EmitProgress | None:
    """The emit_progress bound for the currently executing step, if any."""
    return _current_emit_progress.get()


def _sanitize(text: str, secrets: tuple[str, ...]) -> str:
    """Strip terminal escapes, normalize newlines, redact known credentials."""
    text = _ANSI_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for secret in secrets:
        text = text.replace(secret, _REDACTED)
    return text


# Passes over the secret set when one secret's move uncovers another's
# straddling match; bounds how far the cut can travel for any output.
_CUT_PASSES = 3


def _cut_outside_secrets(raw: str, cut: int, secrets: tuple[str, ...]) -> int:
    """Move ``cut`` left of any secret match in ``raw`` that crosses it.

    A whole secret straddling the cut would otherwise reach two batches in
    halves that neither batch can redact; starting the tail at the match
    keeps it whole for the next flush. Matches are taken the way
    :func:`_sanitize` replaces them -- left to right, never overlapping -- so
    a run of repeated characters moves the cut by at most one secret length
    per pass rather than to the start of the run.
    """
    for _ in range(_CUT_PASSES):
        moved = False
        for secret in secrets:
            pos = raw.find(secret)
            while pos != -1 and pos < cut:
                end = pos + len(secret)
                if end > cut:
                    cut = pos
                    moved = True
                    break
                pos = raw.find(secret, end)
        if not moved:
            break
    return cut


class TransportOutputSink:
    """Batching bridge from transport session chunks to run output events.

    Satisfies the duck-typed sink contract transports consume
    (``hegemony_step_sdk.TransportOutputSink``): ``push``, ``push_from_thread``,
    and ``flush``.
    """

    def __init__(
        self,
        emit_progress: EmitProgress,
        *,
        device_id: str | None = None,
        device_name: str | None = None,
        redact_values: tuple[str, ...] = (),
        registry: Collection[str] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._emit = emit_progress
        self._device_id = device_id
        self._device_name = device_name
        self._static_values = tuple(redact_values)
        # The live step-secret registry (shared set) — secrets the step
        # resolves after this sink is built (a later device's credentials,
        # mid-step secret()/file() values) must still redact, so the merged
        # redaction set is recomputed from it at every flush rather than
        # snapshotted once here.
        self._registry = registry
        # The REDACT_MIN_CHARS floor is a documented trade-off (see the
        # constant). Every connection path refuses a credential below it
        # (require_credential_length), so this warning firing means a caller
        # skipped that check. Registry values are pre-filtered (and warned
        # about) by register_step_secrets.
        dropped = len({s for s in redact_values if s and len(s) < REDACT_MIN_CHARS})
        if dropped:
            logger.warning(
                "output sink: %d resolved credential value(s) shorter than %d chars "
                "will not be redacted from streamed output; use longer credentials "
                "for devices whose steps stream to the Logs tab",
                dropped,
                REDACT_MIN_CHARS,
            )
        self._loop = loop if loop is not None else asyncio.get_running_loop()
        self._buffers: dict[str, list[str]] = {}
        self._buffer_sizes: dict[str, int] = {}
        self._flush_handles: dict[str, asyncio.TimerHandle] = {}
        # Per-stream emission locks: batches must reach the event endpoint in
        # push order, so every flush pops and emits under its stream's lock
        # (asyncio.Lock wakes waiters FIFO). flush() rides the same lock to
        # join any in-flight batch before draining the remainder.
        self._flush_locks: dict[str, asyncio.Lock] = {}

    # ── producer API (duck-typed transport contract) ─────────────────────────

    async def push(self, text: str, *, stream: str = "stdout") -> None:
        """Buffer a session chunk from event-loop code; never raises."""
        try:
            self._buffer(text, stream)
        except Exception:  # noqa: BLE001 - streaming must never fail the transport
            logger.debug("output sink push failed", exc_info=True)

    def push_from_thread(self, text: str, *, stream: str = "stdout") -> None:
        """Buffer a session chunk from an executor thread; never raises."""
        try:
            self._loop.call_soon_threadsafe(self._buffer_safe, text, stream)
        except RuntimeError:
            # Loop already closed (worker shutdown) — drop silently.
            logger.debug("output sink thread push after loop close", exc_info=True)

    async def flush(self) -> None:
        """Emit all buffered output and join in-flight flushes (end of command).

        Returns only when nothing remains buffered or mid-emission for any
        stream, so a transport's ``finally: await sink.flush()`` guarantees
        the full session output is persisted before the command returns.
        """
        streams = set(self._buffers) | set(self._flush_handles) | set(self._flush_locks)
        for stream in streams:
            self._cancel_timer(stream)
            await self._flush_stream(stream, final=True)

    def flush_from_thread(self, timeout: float = 5.0) -> None:
        """Blocking flush for executor-thread producers; never raises."""
        try:
            future = asyncio.run_coroutine_threadsafe(self.flush(), self._loop)
            future.result(timeout=timeout)
        except Exception:  # noqa: BLE001 - best-effort tail flush
            logger.debug("output sink thread flush failed", exc_info=True)

    # ── internals ────────────────────────────────────────────────────────────

    def _buffer_safe(self, text: str, stream: str) -> None:
        try:
            self._buffer(text, stream)
        except Exception:  # noqa: BLE001 - loop-callback context, keep silent
            logger.debug("output sink buffer failed", exc_info=True)

    def _buffer(self, text: str, stream: str) -> None:
        if not text:
            return
        self._buffers.setdefault(stream, []).append(text)
        self._buffer_sizes[stream] = self._buffer_sizes.get(stream, 0) + len(text)

        if self._buffer_sizes[stream] >= FLUSH_BYTES:
            self._cancel_timer(stream)
            self._spawn_flush(stream)
        elif stream not in self._flush_handles:
            self._flush_handles[stream] = self._loop.call_later(
                FLUSH_INTERVAL_SECONDS, self._spawn_flush, stream
            )

    def _spawn_flush(self, stream: str) -> None:
        self._cancel_timer(stream)
        task = self._loop.create_task(self._flush_stream(stream))
        # Surface nothing: emit failures are logged inside _flush_stream.
        task.add_done_callback(lambda t: t.exception())

    def _cancel_timer(self, stream: str) -> None:
        handle = self._flush_handles.pop(stream, None)
        if handle is not None:
            handle.cancel()

    def _lock_for(self, stream: str) -> asyncio.Lock:
        lock = self._flush_locks.get(stream)
        if lock is None:
            lock = self._flush_locks[stream] = asyncio.Lock()
        return lock

    def _merged_secrets(self) -> tuple[str, ...]:
        """The redaction set at this moment, longest-first.

        Snapshots the live registry on every call so secrets registered after
        sink construction redact from all subsequently flushed batches
        (overlapping secrets redact deterministically longest-first).
        """
        values: set[str] = set(self._static_values)
        # A multi-line credential (a private key) also masks line by line, as
        # the registry does for the values registered there.
        for value in self._static_values:
            if value:
                values.update(secret_lines(value))
        if self._registry is not None:
            values.update(self._registry)
        return tuple(
            sorted(
                {s for s in values if s and len(s) >= REDACT_MIN_CHARS},
                key=lambda value: -len(value),
            )
        )

    async def _flush_stream(self, stream: str, *, final: bool = False) -> None:
        async with self._lock_for(stream):
            self._cancel_timer(stream)
            parts = self._buffers.pop(stream, None)
            self._buffer_sizes.pop(stream, None)
            if not parts:
                return
            raw = "".join(parts)
            secrets = self._merged_secrets()
            # Tail withheld from non-final flushes: one char shorter than the
            # longest secret, so a credential still incomplete at the end of
            # the buffer is whole inside some sanitize window. The cut is then
            # moved left of any complete credential crossing it, so every
            # occurrence in the buffer is redacted within a single batch.
            # Recomputed per flush, like the secret set itself.
            holdback_chars = max((len(s) for s in secrets), default=1) - 1
            if not final and holdback_chars:
                # Withhold the tail and re-buffer it in front of the next
                # batch (no await between pop and re-insert, so pushes cannot
                # interleave); the final flush drains it.
                cut = _cut_outside_secrets(raw, len(raw) - holdback_chars, secrets)
                if cut <= 0:
                    self._buffers[stream] = [raw]
                    self._buffer_sizes[stream] = len(raw)
                    return
                held = raw[cut:]
                raw = raw[:cut]
                self._buffers[stream] = [held]
                self._buffer_sizes[stream] = len(held)
            text = _sanitize(raw, secrets)
            if not text:
                return
            attrs: dict[str, Any] = {"milestone": "output", "stream": stream}
            if self._device_name:
                attrs["device_name"] = self._device_name
            for start in range(0, len(text), HARD_SPLIT_BYTES):
                piece = text[start : start + HARD_SPLIT_BYTES]
                try:
                    await self._emit(piece, self._device_id, dict(attrs))
                except Exception:  # noqa: BLE001 - best-effort emission
                    logger.debug("output sink emit failed", exc_info=True)


def build_output_sink(
    *,
    device_id: Any = None,
    device_name: str | None = None,
    redact_values: tuple[str, ...] = (),
) -> TransportOutputSink | None:
    """Build a sink bound to the current step's emit_progress, if one is set.

    ``device_id`` is forwarded only when it is a valid UUID — the event
    endpoint rejects the whole event otherwise (handlers commonly fall back
    to ``mgmt_host`` for artifact ids; that must never reach ``device_id``).
    """
    emit = get_step_emit_progress()
    if emit is None:
        return None

    # Handlers may call connect() from a worker thread (asyncio.to_thread
    # propagates the contextvars but no loop runs there) — use the loop
    # captured at bind time, falling back to the running loop, and degrade
    # to no streaming rather than raising if neither exists.
    loop = _current_loop.get()
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

    from uuid import UUID

    forwarded_id: str | None
    try:
        forwarded_id = str(UUID(str(device_id)))
    except (ValueError, TypeError, AttributeError):
        forwarded_id = None

    # Hand the sink the live step-secret registry — template secret()/file()
    # values and other devices' credentials, including ones resolved after
    # this connection opens. The sink snapshots it at every flush and redacts
    # with its batch-boundary holdback, ahead of the emit callback's
    # per-event redaction.
    return TransportOutputSink(
        emit,
        device_id=forwarded_id,
        device_name=device_name,
        redact_values=tuple(redact_values),
        registry=current_step_secrets(),
        loop=loop,
    )
