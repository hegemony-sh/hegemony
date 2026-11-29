# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for core enums module.

Tests cover:
- EventKind enum
- Transport enum
- ArtifactKind enum
- StepKind enum
- StepStatus enum
- RunStatus enum
- EdgeType enum
- MonitorScheduleMode enum
- FlowGraphNodeType enum
- JoinMode enum
- JoinFailurePolicy enum
- JoinCancelPolicy enum
- NotificationEvent enum
- NotificationDestinationType enum
- ApprovalStatus enum
- MonitorStatus enum
- MonitorCheckId enum
- MonitorTargetType enum
- MonitorAddressKind enum
- MonitorAddressFamily enum
"""

from packages.core.enums import (
    ApprovalStatus,
    ArtifactKind,
    EdgeType,
    EventKind,
    FlowGraphNodeType,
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
    NotificationDestinationType,
    NotificationEvent,
    RunStatus,
    ScheduleStatus,
    ScheduleType,
    StepKind,
    StepStatus,
    Transport,
)

# ==============================================================================
# EventKind Tests
# ==============================================================================


class TestEventKind:
    """Tests for EventKind enum."""

    def test_all_values(self):
        """Test all EventKind values."""
        assert EventKind.STAGE_CHANGE.value == "stage_change"
        assert EventKind.LOG.value == "log"
        assert EventKind.ERROR.value == "error"
        assert EventKind.NOTIFICATION.value == "notification"
        assert EventKind.PROGRESS.value == "progress"

    def test_graph_events(self):
        """Test graph-related events."""
        assert EventKind.GRAPH_FORK_SPLIT.value == "graph.fork_split"
        assert EventKind.GRAPH_JOIN_ARRIVAL.value == "graph.join_arrival"
        assert EventKind.GRAPH_JOIN_COMPLETE.value == "graph.join_complete"


# ==============================================================================
# Transport Tests
# ==============================================================================


class TestTransport:
    """Tests for Transport enum."""

    def test_all_values(self):
        """Test all transport values."""
        assert Transport.SSH.value == "ssh"
        assert Transport.NETCONF.value == "netconf"
        assert Transport.GNMI.value == "gnmi"


# ==============================================================================
# ArtifactKind Tests
# ==============================================================================


class TestArtifactKind:
    """Tests for ArtifactKind enum."""

    def test_all_values(self):
        """Test all artifact kinds."""
        assert ArtifactKind.CLI_OUTPUT.value == "cli_output"
        assert ArtifactKind.FACTS_JSON.value == "facts_json"
        assert ArtifactKind.TRANSPORT_META.value == "transport_meta"
        assert ArtifactKind.STEP_RESULT.value == "step_result"
        assert ArtifactKind.POLL_RESULT.value == "poll_result"
        assert ArtifactKind.CONNECTIVITY_MONITOR.value == "connectivity_monitor"
        assert ArtifactKind.COMPARISON_RESULT.value == "comparison_result"


# ==============================================================================
# StepKind Tests
# ==============================================================================


class TestStepKind:
    """Tests for StepKind enum."""

    def test_all_values(self):
        """Test all step kinds."""
        assert StepKind.CHECK.value == "CHECK"
        assert StepKind.ACTION.value == "ACTION"
        assert StepKind.WAIT.value == "WAIT"
        assert StepKind.TRANSFER.value == "TRANSFER"
        assert StepKind.EXECUTE.value == "EXECUTE"


# ==============================================================================
# StepStatus Tests
# ==============================================================================


class TestStepStatus:
    """Tests for StepStatus enum."""

    def test_all_values(self):
        """Test all step status values."""
        assert StepStatus.PENDING.value == "PENDING"
        assert StepStatus.RUNNING.value == "RUNNING"
        assert StepStatus.SUCCESS.value == "SUCCESS"
        assert StepStatus.FAILED.value == "FAILED"
        assert StepStatus.SKIPPED.value == "SKIPPED"
        assert StepStatus.CANCELLED.value == "CANCELLED"

    def test_terminal_statuses(self):
        """Test identifying terminal statuses."""
        terminal = [
            StepStatus.SUCCESS,
            StepStatus.FAILED,
            StepStatus.SKIPPED,
            StepStatus.CANCELLED,
        ]
        non_terminal = [StepStatus.PENDING, StepStatus.RUNNING]

        for status in terminal:
            assert status not in non_terminal
        for status in non_terminal:
            assert status not in terminal


# ==============================================================================
# RunStatus Tests
# ==============================================================================


class TestRunStatus:
    """Tests for RunStatus enum."""

    def test_all_values(self):
        """Test all run status values."""
        assert RunStatus.PENDING.value == "PENDING"
        assert RunStatus.RUNNING.value == "RUNNING"
        assert RunStatus.PAUSED.value == "PAUSED"
        assert RunStatus.WAITING_APPROVAL.value == "WAITING_APPROVAL"
        assert RunStatus.SUCCESS.value == "SUCCESS"
        assert RunStatus.FAILED.value == "FAILED"
        assert RunStatus.CANCELLED.value == "CANCELLED"


class TestMaintenanceJobStatus:
    """Tests for MaintenanceJobStatus enum."""

    def test_all_values(self):
        """Test all maintenance job status values."""
        assert MaintenanceJobStatus.RUNNING.value == "RUNNING"
        assert MaintenanceJobStatus.SUCCESS.value == "SUCCESS"
        assert MaintenanceJobStatus.FAILED.value == "FAILED"


class TestMaintenanceJobHealth:
    """Tests for MaintenanceJobHealth enum."""

    def test_all_values(self):
        """Test all maintenance job health values."""
        assert MaintenanceJobHealth.HEALTHY.value == "healthy"
        assert MaintenanceJobHealth.FAILED.value == "failed"
        assert MaintenanceJobHealth.OVERDUE.value == "overdue"
        assert MaintenanceJobHealth.RUNNING.value == "running"
        assert MaintenanceJobHealth.STALE_RUNNING.value == "stale_running"
        assert MaintenanceJobHealth.DISABLED.value == "disabled"
        assert MaintenanceJobHealth.NEVER_RUN.value == "never_run"


# ==============================================================================
# EdgeType Tests
# ==============================================================================


class TestEdgeType:
    """Tests for EdgeType enum."""

    def test_all_values(self):
        """Test all edge type values."""
        assert EdgeType.EXECUTION.value == "execution"
        assert EdgeType.TERMINATION.value == "termination"


# ==============================================================================
# MonitorScheduleMode Tests
# ==============================================================================


class TestMonitorScheduleMode:
    """Tests for MonitorScheduleMode enum."""

    def test_all_values(self):
        """Test all monitor schedule modes."""
        assert MonitorScheduleMode.COUNT.value == "count"
        assert MonitorScheduleMode.DURATION.value == "duration"
        assert MonitorScheduleMode.UNTIL_JOIN.value == "until_join"


class TestScheduleEnums:
    """Tests for schedule enums."""

    def test_schedule_type_values(self):
        assert ScheduleType.ONE_TIME.value == "one_time"
        assert ScheduleType.RECURRING.value == "recurring"

    def test_schedule_status_values(self):
        assert ScheduleStatus.ACTIVE.value == "active"
        assert ScheduleStatus.DISABLED.value == "disabled"
        assert ScheduleStatus.COMPLETED.value == "completed"


# ==============================================================================
# FlowGraphNodeType Tests
# ==============================================================================


class TestFlowGraphNodeType:
    """Tests for FlowGraphNodeType enum."""

    def test_all_values(self):
        """Test all node type values."""
        assert FlowGraphNodeType.START.value == "start"
        assert FlowGraphNodeType.STEP.value == "step"
        assert FlowGraphNodeType.APPROVAL.value == "approval"
        assert FlowGraphNodeType.TERMINAL.value == "terminal"
        assert FlowGraphNodeType.FORK.value == "fork"
        assert FlowGraphNodeType.JOIN.value == "join"
        assert FlowGraphNodeType.GROUP.value == "group"


# ==============================================================================
# JoinMode Tests
# ==============================================================================


class TestJoinMode:
    """Tests for JoinMode enum."""

    def test_all_values(self):
        """Test all join mode values."""
        assert JoinMode.ALL.value == "all"
        assert JoinMode.ANY.value == "any"


# ==============================================================================
# JoinFailurePolicy Tests
# ==============================================================================


class TestJoinFailurePolicy:
    """Tests for JoinFailurePolicy enum."""

    def test_all_values(self):
        """Test all join failure policy values."""
        assert JoinFailurePolicy.PROPAGATE.value == "propagate"
        assert JoinFailurePolicy.FAIL_FAST.value == "fail_fast"
        assert JoinFailurePolicy.IGNORE_FAILURES.value == "ignore_failures"


# ==============================================================================
# JoinCancelPolicy Tests
# ==============================================================================


class TestJoinCancelPolicy:
    """Tests for JoinCancelPolicy enum."""

    def test_all_values(self):
        """Test all join cancel policy values."""
        assert JoinCancelPolicy.CANCEL_OTHERS.value == "cancel_others"
        assert JoinCancelPolicy.WAIT.value == "wait"


# ==============================================================================
# NotificationEvent Tests
# ==============================================================================


class TestNotificationEvent:
    """Tests for NotificationEvent enum."""

    def test_run_events(self):
        """Test run-related notification events."""
        assert NotificationEvent.RUN_STARTED.value == "run.started"
        assert NotificationEvent.RUN_COMPLETED.value == "run.completed"
        assert NotificationEvent.RUN_FAILED.value == "run.failed"
        assert NotificationEvent.RUN_PAUSED.value == "run.paused"
        assert NotificationEvent.RUN_RESUMED.value == "run.resumed"

    def test_approval_events(self):
        """Test approval-related notification events."""
        assert NotificationEvent.APPROVAL_REQUESTED.value == "approval.requested"
        assert NotificationEvent.APPROVAL_APPROVED.value == "approval.approved"
        assert NotificationEvent.APPROVAL_REJECTED.value == "approval.rejected"
        assert NotificationEvent.APPROVAL_EXPIRED.value == "approval.expired"


# ==============================================================================
# NotificationDestinationType Tests
# ==============================================================================


class TestNotificationDestinationType:
    """Tests for NotificationDestinationType enum."""

    def test_all_values(self):
        """Test all destination type values."""
        assert NotificationDestinationType.EMAIL.value == "email"
        assert NotificationDestinationType.SHOUTRRR.value == "shoutrrr"


# ==============================================================================
# ApprovalStatus Tests
# ==============================================================================


class TestApprovalStatus:
    """Tests for ApprovalStatus enum."""

    def test_all_values(self):
        """Test all approval status values."""
        assert ApprovalStatus.PENDING.value == "PENDING"
        assert ApprovalStatus.APPROVED.value == "APPROVED"
        assert ApprovalStatus.REJECTED.value == "REJECTED"
        assert ApprovalStatus.EXPIRED.value == "EXPIRED"
        assert ApprovalStatus.CANCELLED.value == "CANCELLED"


# ==============================================================================
# MonitorStatus Tests
# ==============================================================================


class TestMonitorStatus:
    """Tests for MonitorStatus enum."""

    def test_all_values(self):
        """Test all monitor status values."""
        assert MonitorStatus.PENDING.value == "pending"
        assert MonitorStatus.RUNNING.value == "running"
        assert MonitorStatus.PAUSED.value == "paused"
        assert MonitorStatus.STOPPED.value == "stopped"
        assert MonitorStatus.COMPLETED.value == "completed"
        assert MonitorStatus.FAILED.value == "failed"


# ==============================================================================
# MonitorCheckId Tests
# ==============================================================================


class TestMonitorCheckId:
    """Tests for MonitorCheckId enum."""

    def test_all_values(self):
        """Test all monitor check ID values."""
        assert MonitorCheckId.ICMP_PING.value == "icmp_ping"
        assert MonitorCheckId.TCP_CONNECT.value == "tcp_connect"


# ==============================================================================
# MonitorTargetType Tests
# ==============================================================================


class TestMonitorTargetType:
    """Tests for MonitorTargetType enum."""

    def test_all_values(self):
        """Test all monitor target type values."""
        assert MonitorTargetType.ROLE.value == "role"
        assert MonitorTargetType.IP.value == "ip"


# ==============================================================================
# MonitorAddressKind Tests
# ==============================================================================


class TestMonitorAddressKind:
    """Tests for MonitorAddressKind enum."""

    def test_all_values(self):
        """Test all monitor address kind values."""
        assert MonitorAddressKind.MGMT.value == "mgmt"
        assert MonitorAddressKind.PRIMARY.value == "primary"
        assert MonitorAddressKind.LOOPBACK.value == "loopback"
        assert MonitorAddressKind.CUSTOM.value == "custom"


# ==============================================================================
# MonitorAddressFamily Tests
# ==============================================================================


class TestMonitorAddressFamily:
    """Tests for MonitorAddressFamily enum."""

    def test_all_values(self):
        """Test all monitor address family values."""
        assert MonitorAddressFamily.AUTO.value == "auto"
        assert MonitorAddressFamily.IPV4.value == "ipv4"
        assert MonitorAddressFamily.IPV6.value == "ipv6"


# ==============================================================================
# String Enum Behavior Tests
# ==============================================================================


class TestStringEnumBehavior:
    """Tests for str enum inheritance behavior."""

    def test_can_use_as_string(self):
        """Test that str enums can be used as strings."""
        assert StepKind.CHECK == "CHECK"
        assert RunStatus.SUCCESS == "SUCCESS"

    def test_string_comparison(self):
        """Test string comparison works."""
        status = "SUCCESS"
        assert status == RunStatus.SUCCESS
        assert status == RunStatus.SUCCESS

    def test_in_list(self):
        """Test enum values can be checked in list."""
        valid_statuses = ["SUCCESS", "FAILED"]
        assert RunStatus.SUCCESS.value in valid_statuses
