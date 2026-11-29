# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Type definitions for the graph execution engine.

Contains immutable context and type aliases used by the engine.
"""

from dataclasses import dataclass, field
from typing import Any

from packages.core.targeting import StepTargetsResolvedByNode

from ..flow_graph_runtime import DEFAULT_MAX_PARALLELISM


@dataclass(frozen=True)
class EngineContext:
    """Immutable execution context passed to the graph engine.

    Contains all static/immutable data needed for graph execution.
    This is populated once by the workflow and passed to the engine.
    """

    # Run identification
    run_id: str
    flow_name: str
    run_name: str = ""

    # Target devices grouped by role: role_name -> list of devices
    target_devices_by_role: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    # Run parameters
    params: dict[str, Any] = field(default_factory=dict)

    # Resolved inputs for templating
    resolved_inputs: dict[str, Any] = field(default_factory=dict)

    # Resolved targets by node_id
    step_targets_resolved: StepTargetsResolvedByNode = field(default_factory=dict)

    # Graph policy limits. The engine reads these off the compiled GraphRuntime,
    # not off this context; the parallelism default is shared with it so the two
    # cannot drift.
    max_total_node_executions: int = 200
    max_parallelism: int = DEFAULT_MAX_PARALLELISM
