# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""How a run step is named, and when a run's end stops its step tokens.

A run can be marked over (cancelled, failed) while one of its steps is still
running: the worker notices a cancel only at the step's next heartbeat, and
the step's container needs a moment more to stop. Revoking the step's token
at that point would make it lose what it was about to save (a managed state's
last write), and freeing what the token holds (a state's lock) would let
another run work alongside it.

So a run step's token lives on after its run ends: it is revoked when the
worker reports the step's container gone, and a run's end shortens it to a
grace period (``HEGEMONY_RUN_TOKEN_END_GRACE_SECONDS``), which bounds a worker
that died and never reports. Once that token is dead the step can no longer
act, and what it held is released (at step end) or taken over. Each attempt
of a step has its own token, so one attempt's end never frees another's.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from packages.core.enums import RunStatus

from ..statuses import TERMINAL_RUN_STATUSES

#: Default for ``HEGEMONY_RUN_TOKEN_END_GRACE_SECONDS`` (the setting's own default).
DEFAULT_GRACE_SECONDS = 600
_RUN_STEP_REF_RE = re.compile(
    r"^run:(?P<run>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/(?P<step>.+)$"
)


def run_step_ref(run_id: object, step_id: str) -> str:
    """How a run step appears as a lock holder and in the audit log."""
    return f"run:{run_id}/{step_id}"


def parse_run_step_ref(ref: str | None) -> tuple[UUID, str] | None:
    """The (run id, step id) of a run step holder, or None for anyone else."""
    match = _RUN_STEP_REF_RE.match(ref or "")
    return (UUID(match["run"]), match["step"]) if match else None


def run_end_grace_passed(
    status: RunStatus | str,
    finished_at: datetime | None,
    grace_seconds: int,
    *,
    now: datetime | None = None,
) -> bool:
    """True once a run ended longer ago than the grace period.

    A backstop for a run that reached its end without its tokens being
    shortened; an end time that was never recorded leaves it to the tokens.
    """
    if status not in TERMINAL_RUN_STATUSES or finished_at is None:
        return False
    if finished_at.tzinfo is None:
        finished_at = finished_at.replace(tzinfo=UTC)
    return finished_at + timedelta(seconds=grace_seconds) <= (now or datetime.now(UTC))
