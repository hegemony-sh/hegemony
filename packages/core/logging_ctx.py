# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# packages/core/logging_ctx.py
"""Context variables for log correlation.

Provides run/step/device correlation across async contexts.
Works with FastAPI + Temporal activities.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass

run_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("run_id", default=None)
step_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("step_id", default=None)
step_run_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "step_run_id", default=None
)
device_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "device_id", default=None
)


@dataclass(frozen=True)
class LogContext:
    """Immutable snapshot of current logging context."""

    run_id: str | None = None
    step_id: str | None = None
    step_run_id: str | None = None
    device_id: str | None = None


class bind_log_context:
    """
    Context manager to bind correlation ids for logs.
    Works in async contexts.

    Usage:
        with bind_log_context(run_id="abc", step_id="step1"):
            logger.info("This log will have run_id and step_id")
    """

    def __init__(
        self,
        *,
        run_id: str | None = None,
        step_id: str | None = None,
        step_run_id: str | None = None,
        device_id: str | None = None,
    ):
        self.tokens: list[tuple[contextvars.ContextVar, contextvars.Token]] = []
        self.values = {
            "run_id": run_id,
            "step_id": step_id,
            "step_run_id": step_run_id,
            "device_id": device_id,
        }

    def __enter__(self) -> bind_log_context:
        if self.values["run_id"] is not None:
            self.tokens.append((run_id_var, run_id_var.set(self.values["run_id"])))
        if self.values["step_id"] is not None:
            self.tokens.append((step_id_var, step_id_var.set(self.values["step_id"])))
        if self.values["step_run_id"] is not None:
            self.tokens.append((step_run_id_var, step_run_id_var.set(self.values["step_run_id"])))
        if self.values["device_id"] is not None:
            self.tokens.append((device_id_var, device_id_var.set(self.values["device_id"])))
        return self

    def __exit__(self, exc_type, exc, tb):
        for var, token in reversed(self.tokens):
            var.reset(token)

    async def __aenter__(self) -> bind_log_context:
        return self.__enter__()

    async def __aexit__(self, exc_type, exc, tb):
        self.__exit__(exc_type, exc, tb)


def current_log_context() -> LogContext:
    """Get snapshot of current logging context."""
    return LogContext(
        run_id=run_id_var.get(),
        step_id=step_id_var.get(),
        step_run_id=step_run_id_var.get(),
        device_id=device_id_var.get(),
    )
