# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for API schemas.

Tests cover:
- EnvVarName validation
- DateTimeUTC serialization
- Device schemas
- Flow graph schemas
- Target selectors
"""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from apps.api.schemas import (
    DeviceCreate,
    FlowAttachmentUpdate,
    FlowDefinitionCreate,
    FlowGraphEdge,
    FlowGraphNode,
    IpTargetSelector,
    RoleTargetSelector,
    RunCreate,
    ScheduleCreate,
    SiteCreate,
    SiteUpdate,
    StepDefinition,
    StepPolicy,
    _serialize_datetime_utc,
)
from packages.core.enums import FlowGraphNodeType, ScheduleType

# ==============================================================================
# DateTimeUTC Serialization Tests
# ==============================================================================


class TestDateTimeUTCSerialization:
    """Tests for _serialize_datetime_utc function."""

    def test_utc_datetime(self):
        """Test serializing UTC datetime."""
        dt = datetime(2024, 1, 15, 10, 30, 45, 123456, tzinfo=UTC)
        result = _serialize_datetime_utc(dt)
        assert result == "2024-01-15T10:30:45.123Z"

    def test_naive_datetime(self):
        """Test serializing naive datetime (assumes UTC)."""
        dt = datetime(2024, 1, 15, 10, 30, 45, 123456)
        result = _serialize_datetime_utc(dt)
        assert result == "2024-01-15T10:30:45.123Z"

    def test_ends_with_z(self):
        """Test that result ends with Z suffix."""
        dt = datetime.now(UTC)
        result = _serialize_datetime_utc(dt)
        assert result.endswith("Z")

    def test_iso_format(self):
        """Test that result is ISO 8601 format."""
        dt = datetime(2024, 6, 20, 14, 25, 30, 500000, tzinfo=UTC)
        result = _serialize_datetime_utc(dt)
        # Should be YYYY-MM-DDTHH:MM:SS.mmmZ
        assert result == "2024-06-20T14:25:30.500Z"


# ==============================================================================
# Site Schema Tests
# ==============================================================================


class TestSiteSchemas:
    """Tests for Site schemas."""

    def test_site_create_minimal(self):
        """Test minimal site creation."""
        site = SiteCreate(name="Site A")
        assert site.name == "Site A"
        assert site.tags == {}

    def test_site_create_with_tags(self):
        """Test site creation with tags."""
        site = SiteCreate(
            name="Prague DC",
            tags={"env": "production", "region": "eu"},
        )
        assert len(site.tags) == 2

    def test_site_update_partial(self):
        """Test partial site update."""
        update = SiteUpdate(description="Updated description")
        assert update.name is None
        assert update.description == "Updated description"


class TestScheduleSchemas:
    """Tests for schedule request validation."""

    def test_schedule_create_one_time_requires_run_at(self):
        with pytest.raises(ValidationError):
            ScheduleCreate(
                name="One-time",
                flow_id=UUID("11111111-1111-1111-1111-111111111111"),
                schedule_type=ScheduleType.ONE_TIME,
            )

    def test_schedule_create_recurring_requires_cadence(self):
        with pytest.raises(ValidationError):
            ScheduleCreate(
                name="Recurring",
                flow_id=UUID("11111111-1111-1111-1111-111111111111"),
                schedule_type=ScheduleType.RECURRING,
            )

    def test_schedule_create_accepts_interval(self):
        schedule = ScheduleCreate(
            name="Interval",
            flow_id=UUID("11111111-1111-1111-1111-111111111111"),
            schedule_type=ScheduleType.RECURRING,
            interval_seconds=300,
        )
        assert schedule.interval_seconds == 300


# ==============================================================================
# Device Schema Tests
# ==============================================================================


class TestDeviceSchemas:
    """Tests for Device schemas."""

    def test_device_create_minimal(self):
        """Test minimal device creation."""
        device = DeviceCreate(name="router-1", mgmt_host="192.168.1.1")
        assert device.name == "router-1"
        assert device.mgmt_port == 22

    def test_device_create_full(self):
        """Test device creation with all fields."""
        device = DeviceCreate(
            name="core-router",
            hostname="core.example.com",
            mgmt_host="10.0.0.1",
            mgmt_port=2222,
            attributes={"vendor": "Cisco", "model": "C9500"},
            platform="cisco-ios",
        )
        assert device.mgmt_port == 2222
        assert device.platform == "cisco-ios"

    def test_device_invalid_port(self):
        """Test device with invalid port."""
        with pytest.raises(ValidationError):
            DeviceCreate(name="test", mgmt_host="10.0.0.1", mgmt_port=70000)


# ==============================================================================
# Target Selector Tests
# ==============================================================================


class TestTargetSelectors:
    """Tests for target selector schemas."""

    def test_role_selector(self):
        """Test role selector."""
        selector = RoleTargetSelector(type="role", role="primary")
        assert selector.type == "role"
        assert selector.role == "primary"

    def test_ip_selector(self):
        """Test direct IP selector."""
        selector = IpTargetSelector(type="ip", addresses=["192.0.2.10", "2001:db8::1"])
        assert selector.type == "ip"
        assert selector.addresses == ["192.0.2.10", "2001:db8::1"]

    def test_ip_selector_rejects_invalid_address(self):
        """Malformed direct IP selectors fail schema validation."""
        with pytest.raises(ValidationError):
            IpTargetSelector(type="ip", addresses=["not-an-ip"])


# ==============================================================================
# Step Policy Tests
# ==============================================================================


class TestStepPolicy:
    """Tests for StepPolicy schema."""

    def test_default_policy(self):
        """Test default policy values."""
        policy = StepPolicy()
        assert policy.timeout_sec is None
        assert policy.retries == 0
        assert policy.on_failure == "FAIL_RUN"

    def test_custom_policy(self):
        """Test custom policy values."""
        policy = StepPolicy(
            timeout_sec=600,
            retries=3,
            on_failure="CONTINUE",
            evidence_required=False,
        )
        assert policy.timeout_sec == 600
        assert policy.retries == 3

    def test_legacy_compensate_policy_coerced_to_fail_run(self):
        """Test removed compensation policy values are accepted for legacy flows."""
        policy = StepPolicy(on_failure="COMPENSATE")
        assert policy.on_failure == "FAIL_RUN"

    def test_invalid_on_failure_rejected(self):
        """Test invalid on_failure value is rejected."""
        with pytest.raises(ValidationError):
            StepPolicy(on_failure="INVALID")


# ==============================================================================
# Step Definition Tests
# ==============================================================================


class TestStepDefinition:
    """Tests for StepDefinition schema."""

    def test_minimal_step(self):
        """Test minimal step definition."""
        step = StepDefinition(
            step_id="check-connectivity",
            name="Check Connectivity",
            tags={"phase": "PREPARE", "kind": "CHECK"},
            handler="probe.connectivity",
        )
        assert step.step_id == "check-connectivity"
        assert step.tags == {"phase": "PREPARE", "kind": "CHECK"}

    def test_step_with_policy(self):
        """Test step with custom policy."""
        step = StepDefinition(
            step_id="long-transfer",
            name="Transfer Image",
            tags={"phase": "IMPLEMENTATION", "kind": "TRANSFER"},
            handler="container.run",
            policy=StepPolicy(timeout_sec=1800),
        )
        assert step.policy.timeout_sec == 1800

    def test_rejects_malformed_target_selector(self):
        """Step target_selectors reject unknown selector shapes."""
        with pytest.raises(ValidationError):
            StepDefinition.model_validate(
                {
                    "step_id": "bad-targeting",
                    "name": "Bad Targeting",
                    "tags": {"phase": "PREPARE", "kind": "CHECK"},
                    "handler": "probe.connectivity",
                    "target_selectors": [{"type": "role"}],
                }
            )


# ==============================================================================
# Flow Graph UI Metadata Tests
# ==============================================================================


class TestFlowGraphUIMetadata:
    """Tests for flow graph node width/height and promoted graph fields."""

    def test_node_defaults(self):
        """Test default width/height values are None."""
        node = FlowGraphNode(id="n1", type=FlowGraphNodeType.STEP, name="test")
        assert node.width is None
        assert node.height is None

    def test_node_custom_dimensions(self):
        """Test custom width/height values."""
        node = FlowGraphNode(
            id="n1", type=FlowGraphNodeType.STEP, name="test", width=200, height=80
        )
        assert node.width == 200
        assert node.height == 80

    def test_node_position_defaults(self):
        """Test position_x/position_y default to 0."""
        node = FlowGraphNode(id="n1", type=FlowGraphNodeType.STEP, name="test")
        assert node.position_x == 0
        assert node.position_y == 0

    def test_node_custom_position(self):
        """Test custom position_x/position_y values."""
        node = FlowGraphNode(
            id="n1", type=FlowGraphNodeType.STEP, name="test", position_x=150.5, position_y=200.0
        )
        assert node.position_x == 150.5
        assert node.position_y == 200.0

    def test_edge_type_defaults_to_execution(self):
        """Test edge type defaults to execution."""
        from packages.core.enums import EdgeType

        edge = FlowGraphEdge(source="a", source_outcome="success", target="b")
        assert edge.type == EdgeType.EXECUTION

    def test_edge_termination_type(self):
        """Test edge with termination type."""
        from packages.core.enums import EdgeType

        edge = FlowGraphEdge(
            source="a", source_outcome="joined", target="b", type=EdgeType.TERMINATION
        )
        assert edge.type == EdgeType.TERMINATION

    def test_edge_label(self):
        """Test edge label field."""
        edge = FlowGraphEdge(source="a", source_outcome="success", target="b", label="my label")
        assert edge.label == "my label"


class TestFlowDefinitionCreate:
    """Tests for graph-level flow validation."""

    def test_allows_roleless_flow_when_nodes_do_not_reference_roles(self):
        flow = FlowDefinitionCreate.model_validate(
            {
                "name": "Roleless Flow",
                "graph": {
                    "nodes": [
                        {"id": "start", "type": "start", "name": "Start"},
                        {
                            "id": "step-1",
                            "type": "step",
                            "name": "Check Connectivity",
                            "tags": {"phase": "PREPARE", "kind": "CHECK"},
                            "handler": "probe.connectivity",
                        },
                        {
                            "id": "end",
                            "type": "terminal",
                            "name": "Success",
                            "terminal_status": "success",
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "start",
                            "source_outcome": "start",
                            "target": "step-1",
                        },
                        {
                            "id": "e2",
                            "source": "step-1",
                            "source_outcome": "success",
                            "target": "end",
                        },
                    ],
                },
            }
        )

        assert flow.name == "Roleless Flow"

    def test_allows_graph_backed_role_selectors(self):
        flow = FlowDefinitionCreate.model_validate(
            {
                "name": "Roleful Flow",
                "form": {
                    "nodes": [
                        {
                            "id": "device",
                            "kind": "field",
                            "position_x": 0,
                            "position_y": 0,
                            "data": {
                                "field_id": "device",
                                "field_type": "inventory.device",
                                "label": "Device",
                                "config": {"role": "primary"},
                            },
                        }
                    ],
                    "edges": [],
                },
                "graph": {
                    "nodes": [
                        {"id": "start", "type": "start", "name": "Start"},
                        {
                            "id": "step-1",
                            "type": "step",
                            "name": "Check Connectivity",
                            "tags": {"phase": "PREPARE", "kind": "CHECK"},
                            "handler": "probe.connectivity",
                            "target_selectors": [{"type": "role", "role": "primary"}],
                        },
                        {
                            "id": "end",
                            "type": "terminal",
                            "name": "Success",
                            "terminal_status": "success",
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "start",
                            "source_outcome": "start",
                            "target": "step-1",
                        },
                        {
                            "id": "e2",
                            "source": "step-1",
                            "source_outcome": "success",
                            "target": "end",
                        },
                    ],
                },
            }
        )

        selector = flow.graph.nodes[1].target_selectors[0]
        assert isinstance(selector, RoleTargetSelector)

    def test_rejects_undefined_role_selector(self):
        with pytest.raises(ValidationError) as exc_info:
            FlowDefinitionCreate.model_validate(
                {
                    "name": "Invalid Flow",
                    "graph": {
                        "nodes": [
                            {"id": "start", "type": "start", "name": "Start"},
                            {
                                "id": "step-1",
                                "type": "step",
                                "name": "Check Connectivity",
                                "tags": {"phase": "PREPARE", "kind": "CHECK"},
                                "handler": "probe.connectivity",
                                "target_selectors": [{"type": "role", "role": "primary"}],
                            },
                            {
                                "id": "end",
                                "type": "terminal",
                                "name": "Success",
                                "terminal_status": "success",
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "start",
                                "source_outcome": "start",
                                "target": "step-1",
                            },
                            {
                                "id": "e2",
                                "source": "step-1",
                                "source_outcome": "success",
                                "target": "end",
                            },
                        ],
                    },
                }
            )

        message = str(exc_info.value).lower()
        assert "undefined target role" in message
        assert "primary" in message

    def test_rejects_unknown_target_selector_type(self):
        with pytest.raises(ValidationError):
            FlowDefinitionCreate.model_validate(
                {
                    "name": "Invalid Selector Flow",
                    "graph": {
                        "nodes": [
                            {"id": "start", "type": "start", "name": "Start"},
                            {
                                "id": "step-1",
                                "type": "step",
                                "name": "Check Connectivity",
                                "tags": {"phase": "PREPARE", "kind": "CHECK"},
                                "handler": "probe.connectivity",
                                "target_selectors": [{"type": "unknown", "role": "primary"}],
                            },
                            {
                                "id": "end",
                                "type": "terminal",
                                "name": "Success",
                                "terminal_status": "success",
                            },
                        ],
                        "edges": [],
                    },
                }
            )

    def test_rejects_nested_undefined_role_selector(self):
        with pytest.raises(ValidationError) as exc_info:
            FlowDefinitionCreate.model_validate(
                {
                    "name": "Invalid Nested Flow",
                    "graph": {
                        "nodes": [
                            {"id": "start", "type": "start", "name": "Start"},
                            {
                                "id": "step-1",
                                "type": "step",
                                "name": "Check Connectivity",
                                "tags": {"phase": "PREPARE", "kind": "CHECK"},
                                "handler": "probe.connectivity",
                                "target_selectors": [
                                    {"type": "role", "role": "primary"},
                                ],
                            },
                            {
                                "id": "end",
                                "type": "terminal",
                                "name": "Success",
                                "terminal_status": "success",
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "start",
                                "source_outcome": "start",
                                "target": "step-1",
                            },
                            {
                                "id": "e2",
                                "source": "step-1",
                                "source_outcome": "success",
                                "target": "end",
                            },
                        ],
                    },
                }
            )

        message = str(exc_info.value).lower()
        assert "undefined target role" in message
        assert "primary" in message

    def test_rejects_duplicate_graph_node_ids(self):
        with pytest.raises(ValidationError) as exc_info:
            FlowDefinitionCreate.model_validate(
                {
                    "name": "Duplicate IDs",
                    "graph": {
                        "nodes": [
                            {"id": "start", "type": "start", "name": "Start"},
                            {
                                "id": "check-step",
                                "type": "step",
                                "name": "Check Connectivity",
                                "tags": {"phase": "PREPARE", "kind": "CHECK"},
                                "handler": "probe.connectivity",
                            },
                            {
                                "id": "check-step",
                                "type": "step",
                                "name": "Duplicate Step",
                                "tags": {"phase": "VERIFY", "kind": "CHECK"},
                                "handler": "probe.connectivity",
                            },
                            {
                                "id": "end",
                                "type": "terminal",
                                "name": "Success",
                                "terminal_status": "success",
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "start",
                                "source_outcome": "start",
                                "target": "check-step",
                            },
                            {
                                "id": "e2",
                                "source": "check-step",
                                "source_outcome": "success",
                                "target": "end",
                            },
                        ],
                    },
                }
            )

        assert "duplicate node id" in str(exc_info.value).lower()

    def test_rejects_edges_pointing_to_unknown_nodes(self):
        with pytest.raises(ValidationError) as exc_info:
            FlowDefinitionCreate.model_validate(
                {
                    "name": "Broken Edge",
                    "graph": {
                        "nodes": [
                            {"id": "start", "type": "start", "name": "Start"},
                            {
                                "id": "step-1",
                                "type": "step",
                                "name": "Check Connectivity",
                                "tags": {"phase": "PREPARE", "kind": "CHECK"},
                                "handler": "probe.connectivity",
                            },
                            {
                                "id": "end",
                                "type": "terminal",
                                "name": "Success",
                                "terminal_status": "success",
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "start",
                                "source_outcome": "start",
                                "target": "missing-step",
                            },
                            {
                                "id": "e2",
                                "source": "step-1",
                                "source_outcome": "success",
                                "target": "end",
                            },
                        ],
                    },
                }
            )

        message = str(exc_info.value).lower()
        assert "unknown target node" in message
        assert "missing-step" in message

    def test_rejects_edges_with_unknown_source_nodes(self):
        with pytest.raises(ValidationError) as exc_info:
            FlowDefinitionCreate.model_validate(
                {
                    "name": "Broken Source Edge",
                    "graph": {
                        "nodes": [
                            {"id": "start", "type": "start", "name": "Start"},
                            {
                                "id": "step-1",
                                "type": "step",
                                "name": "Check Connectivity",
                                "tags": {"phase": "PREPARE", "kind": "CHECK"},
                                "handler": "probe.connectivity",
                            },
                            {
                                "id": "end",
                                "type": "terminal",
                                "name": "Success",
                                "terminal_status": "success",
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "missing-step",
                                "source_outcome": "success",
                                "target": "step-1",
                            },
                            {
                                "id": "e2",
                                "source": "step-1",
                                "source_outcome": "success",
                                "target": "end",
                            },
                        ],
                    },
                }
            )

        message = str(exc_info.value).lower()
        assert "unknown source node" in message
        assert "missing-step" in message


class TestFlowExecutionAffinity:
    """Tests for flow/step execution-affinity validation."""

    @staticmethod
    def _flow(graph_overrides: dict | None = None, **flow_overrides):
        node = {
            "id": "step-1",
            "type": "step",
            "name": "Build",
            "tags": {"phase": "PREPARE", "kind": "ACTION"},
            "handler": "container.run",
        }
        node.update(graph_overrides or {})
        payload = {
            "name": "Affinity Flow",
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    node,
                    {
                        "id": "end",
                        "type": "terminal",
                        "name": "Success",
                        "terminal_status": "success",
                    },
                ],
                "edges": [
                    {"id": "e1", "source": "start", "source_outcome": "start", "target": "step-1"},
                    {"id": "e2", "source": "step-1", "source_outcome": "success", "target": "end"},
                ],
            },
        }
        payload.update(flow_overrides)
        return payload

    def test_defaults_to_distributed(self):
        flow = FlowDefinitionCreate.model_validate(self._flow())
        assert flow.execution_affinity.value == "distributed"

    def test_accepts_shared_flow_default(self):
        flow = FlowDefinitionCreate.model_validate(self._flow(execution_affinity="shared"))
        assert flow.execution_affinity.value == "shared"

    def test_explicit_flow_requires_worker(self):
        with pytest.raises(ValidationError) as exc_info:
            FlowDefinitionCreate.model_validate(self._flow(execution_affinity="explicit"))
        assert "execution_worker" in str(exc_info.value).lower()

    def test_explicit_flow_with_worker_ok(self):
        flow = FlowDefinitionCreate.model_validate(
            self._flow(execution_affinity="explicit", execution_worker="worker-a")
        )
        assert flow.execution_worker == "worker-a"

    def test_worker_without_explicit_affinity_rejected(self):
        with pytest.raises(ValidationError) as exc_info:
            FlowDefinitionCreate.model_validate(self._flow(execution_worker="worker-a"))
        assert "execution_worker may only be set" in str(exc_info.value).lower()

    def test_step_explicit_requires_worker(self):
        with pytest.raises(ValidationError) as exc_info:
            FlowDefinitionCreate.model_validate(
                self._flow(graph_overrides={"execution_affinity": "explicit"})
            )
        assert "execution_worker" in str(exc_info.value).lower()

    def test_step_override_shared_ok(self):
        flow = FlowDefinitionCreate.model_validate(
            self._flow(graph_overrides={"execution_affinity": "shared"})
        )
        node_affinity = flow.graph.nodes[1].execution_affinity
        assert node_affinity is not None
        assert node_affinity.value == "shared"

    def test_accepts_flow_step_timeout_default(self):
        flow = FlowDefinitionCreate.model_validate(self._flow(step_timeout_seconds=900))
        assert flow.step_timeout_seconds == 900

    def test_rejects_nonpositive_flow_step_timeout_default(self):
        with pytest.raises(ValidationError):
            FlowDefinitionCreate.model_validate(self._flow(step_timeout_seconds=0))
        with pytest.raises(ValidationError):
            FlowDefinitionCreate.model_validate(self._flow(step_timeout_seconds=-1))


class TestAttachmentSchemas:
    """Tests for attachment-related API schema constraints."""

    @staticmethod
    def _openapi(monkeypatch):
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_ISSUER", "http://keycloak:8081/realms/test")
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_AUDIENCE", "hegemony-api")
        monkeypatch.setenv("HEGEMONY_AUTH_DISABLED", "true")

        import packages.core.settings

        monkeypatch.setattr(packages.core.settings, "_settings", None)

        from apps.api.main import app

        monkeypatch.setattr(app, "openapi_schema", None)
        return app.openapi()

    def test_flow_attachment_update_requires_field(self):
        """FlowAttachmentUpdate rejects empty PATCH payloads."""
        with pytest.raises(ValidationError):
            FlowAttachmentUpdate()

    def test_flow_attachment_update_openapi_uses_patch(self, monkeypatch):
        """Flow attachment updates should be documented as PATCH, not PUT."""
        operation = self._openapi(monkeypatch)["paths"][
            "/flows/{flow_id}/attachments/{attachment_id}"
        ]

        assert "patch" in operation
        assert "put" not in operation

    def test_flow_attachment_archive_openapi_uses_zip_content(self, monkeypatch):
        """Attachment archive downloads should advertise ZIP binary content."""
        operation = self._openapi(monkeypatch)["paths"]["/flows/{flow_id}/attachments/archive"]

        assert "application/zip" in operation["get"]["responses"]["200"]["content"]

    def test_flow_attachment_download_openapi_uses_octet_stream_content(self, monkeypatch):
        """Single attachment downloads should advertise binary octet-stream content."""
        operation = self._openapi(monkeypatch)["paths"][
            "/flows/{flow_id}/attachments/{attachment_id}/download"
        ]

        assert "application/octet-stream" in operation["get"]["responses"]["200"]["content"]

    def test_flow_git_sync_history_openapi_documents_404(self, monkeypatch):
        """Flow git sync history should document its not-found error shape."""
        operation = self._openapi(monkeypatch)["paths"]["/flows/{flow_id}/git-sync-history"]

        response_404 = operation["get"]["responses"]["404"]
        assert response_404["description"] == "Flow not found"
        assert response_404["content"]["application/json"]["schema"]["$ref"] == (
            "#/components/schemas/ErrorDetail"
        )

    def test_run_create_rejects_legacy_attachments_field(self):
        """RunCreate rejects the removed legacy attachments payload."""
        with pytest.raises(ValidationError):
            RunCreate.model_validate(
                {
                    "flow_id": "11111111-1111-1111-1111-111111111111",
                    "attachments": [{"filename": "legacy.txt", "content": "x"}],
                }
            )
