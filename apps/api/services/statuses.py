# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared lifecycle status sets for API reconciliation code."""

from packages.core.enums import MonitorStatus, RunStatus

SYNCABLE_RUN_STATUSES = frozenset(
    {
        RunStatus.PENDING,
        RunStatus.RUNNING,
        RunStatus.PAUSED,
        RunStatus.WAITING_APPROVAL,
        RunStatus.WAITING_WINDOW,
    }
)

TERMINAL_RUN_STATUSES = frozenset(
    {
        RunStatus.SUCCESS,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
    }
)

NON_TERMINAL_MONITOR_STATUSES = frozenset(
    {
        MonitorStatus.PENDING,
        MonitorStatus.RUNNING,
        MonitorStatus.PAUSED,
    }
)

TERMINAL_MONITOR_STATUSES = frozenset(
    {
        MonitorStatus.STOPPED,
        MonitorStatus.COMPLETED,
        MonitorStatus.FAILED,
    }
)
