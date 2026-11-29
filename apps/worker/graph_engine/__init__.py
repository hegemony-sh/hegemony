# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Graph execution engine module.

This module provides the core graph execution engine for flow orchestration:
- GraphExecutionState: Runtime state for graph execution
- GraphExecutionEngine: Graph scheduler and node execution logic
- EngineContext: Immutable context for engine execution
"""

from .engine import GraphExecutionEngine
from .state import GraphExecutionState, JoinStateTracker, PendingActivity, PendingApproval
from .types import EngineContext

__all__ = [
    "GraphExecutionEngine",
    "GraphExecutionState",
    "EngineContext",
    "JoinStateTracker",
    "PendingActivity",
    "PendingApproval",
]
