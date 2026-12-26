# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The step run the current task executes, for host services that need it.

``execute_step`` binds a :class:`StepRunBinding` around the handler's
execution, so ``WorkerHandlerServices`` can tie what a handler opens to the
step run without the handler passing ids: device connections register for
cancellation under the attempt's key, and monitors are keyed and scoped by
the step run and its run, and the secret-store services know which step and
handler call them. Rides a contextvar like the step's egress policy and
secret registry, so ``asyncio.to_thread`` offloads see it too.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass


@dataclass(frozen=True)
class StepRunBinding:
    """One attempt of one step run, as bound by ``execute_step``."""

    run_id: str
    step_run_id: str
    attempt: int
    #: The step's node id and handler id (empty where a caller binds none).
    step_id: str = ""
    handler: str = ""
    #: The run's flow version, for run notifications a handler formats
    #: (None where a caller binds none).
    flow_version: int | None = None
    #: The step's device-transport override (None: each device's own
    #: ``access_config.ssh.transport``, then the platform default).
    transport: str | None = None

    @property
    def cancellation_key(self) -> str:
        """Key the attempt's device connections register under for cancellation.

        Attempt-scoped like the step's egress chains: a Temporal retry gets a
        fresh key, so cancelling (or a late cancellation of) one attempt never
        closes the next attempt's connections.
        """
        return f"{self.step_run_id}#{self.attempt}"


_current_step_run: contextvars.ContextVar[StepRunBinding | None] = contextvars.ContextVar(
    "hegemony_step_run", default=None
)


def bind_step_run(binding: StepRunBinding) -> contextvars.Token[StepRunBinding | None]:
    """Bind the step run for the current context; returns the reset token."""
    return _current_step_run.set(binding)


def reset_step_run(token: contextvars.Token[StepRunBinding | None]) -> None:
    """Unbind the step run (use in the activity's ``finally``)."""
    _current_step_run.reset(token)


def current_step_run() -> StepRunBinding | None:
    """The step run bound for the executing step, or None outside one."""
    return _current_step_run.get()
