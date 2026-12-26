# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Framework-agnostic domain types shared by every Hegemony service.

The API, worker, and scheduler all import from here and never from each other:
the enums, settings, targeting contracts, logging, and tracing setup below are
the vocabulary they agree on. Nothing here may depend on FastAPI, Temporal, or
a database session.
"""

from .enums import (
    ApprovalStatus,
    ArtifactKind,
    EventKind,
    FlowGraphNodeType,
    FlowGraphOutcome,
    JoinCancelPolicy,
    JoinFailurePolicy,
    JoinMode,
    MaintenanceJobHealth,
    MaintenanceJobStatus,
    MonitorAddressFamily,
    MonitorAddressKind,
    MonitorCheckId,
    MonitorScheduleMode,
    MonitorStatus,
    MonitorTargetType,
    RunStatus,
    ScheduleStatus,
    ScheduleType,
    StepKind,
    StepStatus,
    Transport,
)
from .logging_ctx import LogContext, bind_log_context, current_log_context
from .logging_setup import setup_logging
from .otel import add_context_to_span, get_tracer, setup_metrics, setup_tracing
from .settings import Settings, get_settings, reset_settings
from .targeting import StepTargetResolution, StepTargetsResolvedByNode
from .version import HEGEMONY_VERSION, BuildInfo, __version__, get_build_info

__all__ = [
    # Version
    "HEGEMONY_VERSION",
    "BuildInfo",
    "__version__",
    "get_build_info",
    # Enums
    "ApprovalStatus",
    "ArtifactKind",
    "EventKind",
    "FlowGraphNodeType",
    "FlowGraphOutcome",
    "JoinCancelPolicy",
    "JoinFailurePolicy",
    "JoinMode",
    "MaintenanceJobHealth",
    "MaintenanceJobStatus",
    "MonitorAddressFamily",
    "MonitorAddressKind",
    "MonitorCheckId",
    "MonitorScheduleMode",
    "MonitorStatus",
    "MonitorTargetType",
    "RunStatus",
    "ScheduleStatus",
    "ScheduleType",
    "StepKind",
    "StepStatus",
    "Transport",
    # Targeting contracts
    "StepTargetResolution",
    "StepTargetsResolvedByNode",
    # Settings
    "Settings",
    "get_settings",
    "reset_settings",
    # Logging
    "LogContext",
    "bind_log_context",
    "current_log_context",
    "setup_logging",
    # Tracing
    "setup_metrics",
    "setup_tracing",
    "get_tracer",
    "add_context_to_span",
]
