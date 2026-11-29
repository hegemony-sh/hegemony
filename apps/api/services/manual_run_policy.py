# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Admission control for runs a person starts by hand.

A flow can refuse to be started by hand (``flow_definitions.manual_runs_enabled``,
toggled from the Manual card on the flow's Start node). Schedules, webhooks and a
parent flow's ``flow.run`` step are unaffected, which is the point: a subflow or
an automation-only flow keeps running the way it is meant to and stops being an
entry point anyone can push.

The check lives here rather than in a router because *every* trigger arrives
through :func:`apps.api.services.runs.create_run_from_request`, which is the one
place it is called from -- the same reason
:mod:`apps.api.services.run_limits` is its own module.

Deliberate scoping decisions:

* **Only ``manual`` is gated.** A schedule's "Run now"
  (:attr:`~packages.core.enums.RunTriggerSource.RUN_NOW`) is a person pressing a
  button, but it is still the schedule's own trigger -- the schedule vouches for
  the run, and blocking it would leave no one-click way to try a flow that
  otherwise runs fine on its cadence.
* **Nested runs are exempt.** A ``flow.run`` step creates a child run through
  the worker-facing ``/internal`` API, which is guarded by the shared internal
  token rather than by RBAC. Anything holding that token can already execute
  arbitrary flows, so exempting child runs adds no exposure -- and gating them
  would break the very case this feature exists to protect.
* **The switch applies to every version.** Unlike the limits in
  ``definition_json``, it is not versioned, so a manual run that pins an older
  committed version is refused too.
* **The override is resolved by the caller.** This function takes a plain
  boolean, not a principal: the admin check belongs with the route that has one
  (see ``create_run`` in :mod:`apps.api.routers.runs`), and keeps auth types out
  of the service layer.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from fastapi import HTTPException

from packages.core.enums import RunTriggerSource

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..models import FlowDefinition

logger = logging.getLogger(__name__)


def enforce_manual_run_allowed(
    flow: FlowDefinition,
    *,
    trigger_source: RunTriggerSource,
    override: bool = False,
) -> None:
    """Reject a hand-started run of a flow that does not allow them.

    Args:
        flow: The flow the run would execute.
        trigger_source: What is starting the run. Anything other than
            :attr:`~packages.core.enums.RunTriggerSource.MANUAL` returns
            immediately.
        override: True when an admin asked to start the run anyway. The caller
            is responsible for having checked that they may (see the module
            docstring).

    Raises:
        HTTPException: 409 when the flow refuses manual runs and no override
            applies.
    """
    if trigger_source is not RunTriggerSource.MANUAL:
        return
    if flow.manual_runs_enabled:
        return

    if override:
        # Worth a line in the log on its own: the audit entry for the run
        # records the override too, but this keeps it visible to whoever is
        # reading logs rather than querying the audit table.
        logger.info(
            json.dumps(
                {
                    "action": "manual_run_override",
                    "flow_id": str(flow.id),
                    "flow_name": flow.name,
                }
            )
        )
        return

    logger.info(
        json.dumps(
            {
                "action": "manual_run_rejected",
                "flow_id": str(flow.id),
                "flow_name": flow.name,
            }
        )
    )
    # 409, not 403: the caller may well hold run:trigger, and the payload is
    # fine -- it is this flow's configuration that conflicts with starting it by
    # hand. Keeping 403 for RBACMiddleware lets the UI tell the two apart, and
    # 409 is already what the other create-time conflicts in this path raise
    # (see _ensure_nested_run_allowed). Not 429 either: schedules treat that as
    # "at capacity, skip this occurrence".
    raise HTTPException(
        status_code=409,
        detail=(
            f"Flow '{flow.name}' does not allow runs started by hand. It can still be "
            "started by a schedule, a webhook, or another flow's Run Flow step. Turn "
            "manual runs back on from the Manual card on the flow's Start node."
        ),
    )
