# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests to verify schema alignment across Pydantic schemas.

This ensures the data contracts stay consistent across the stack.
These tests focus on Pydantic schemas only (no DB required).
Model-to-schema alignment is verified separately via integration tests.
"""

from apps.api import schemas


def get_schema_fields(schema_class) -> set[str]:
    """Extract field names from Pydantic schema."""
    return set(schema_class.model_fields.keys())


class TestDeviceSchemaAlignment:
    """Verify Device schema structure."""

    def test_device_has_core_fields(self):
        """Device should have essential fields."""
        schema_fields = get_schema_fields(schemas.Device)
        required = {"id", "name", "mgmt_host", "site_id", "created_at"}
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from Device"

    def test_device_create_has_required_fields(self):
        """DeviceCreate should have all required fields for creating a device."""
        required = {"name", "mgmt_host"}  # mgmt_host is the main host field
        schema_fields = get_schema_fields(schemas.DeviceCreate)
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from DeviceCreate"


class TestSiteSchemaAlignment:
    """Verify Site schema structure."""

    def test_site_has_core_fields(self):
        schema_fields = get_schema_fields(schemas.Site)
        required = {"id", "name", "created_at"}
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from Site"


class TestFlowSchemaAlignment:
    """Verify FlowDefinition schema structure."""

    def test_flow_definition_has_core_fields(self):
        schema_fields = get_schema_fields(schemas.FlowDefinition)
        required = {"id", "name", "version", "definition_json", "created_at"}
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from FlowDefinition"


class TestRunSchemaAlignment:
    """Verify Run schema structure."""

    def test_run_has_core_fields(self):
        schema_fields = get_schema_fields(schemas.Run)
        required = {"id", "flow_name", "flow_version", "status", "created_at"}
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from Run"

    def test_run_flow_id_is_optional(self):
        """Run.flow_id should allow null (for deleted flows)."""
        from typing import Union, get_args, get_origin

        field_info = schemas.Run.model_fields.get("flow_id")
        assert field_info is not None, "flow_id field missing from Run"

        # Check if the annotation allows None
        annotation = field_info.annotation
        origin = get_origin(annotation)
        if origin is Union:
            args = get_args(annotation)
            assert type(None) in args, "Run.flow_id should be Optional (allow None)"


class TestRunDetailSchemaAlignment:
    """Verify RunDetail schema structure."""

    def test_run_detail_has_approvals(self):
        """RunDetail should have an approvals field for approval requests."""
        schema_fields = get_schema_fields(schemas.RunDetail)
        assert "approvals" in schema_fields, "RunDetail should have 'approvals' field"

    def test_run_detail_has_all_sections(self):
        """RunDetail should have all required sections."""
        schema_fields = get_schema_fields(schemas.RunDetail)
        required = {"run", "step_runs", "events", "artifacts", "approvals"}
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from RunDetail"


class TestApprovalSchemaAlignment:
    """Verify ApprovalRequest schema structure."""

    def test_approval_request_has_core_fields(self):
        """ApprovalRequest should have essential fields."""
        schema_fields = get_schema_fields(schemas.ApprovalRequest)
        required = {"id", "run_id", "step_id", "title", "status", "requested_at"}
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from ApprovalRequest"

    def test_approval_decision_request_has_decision_field(self):
        """ApprovalDecisionRequest should have decision field."""
        schema_fields = get_schema_fields(schemas.ApprovalDecisionRequest)
        assert "decision" in schema_fields, "ApprovalDecisionRequest should have 'decision' field"


class TestImportExportSchemaAlignment:
    """Verify import/export uses consistent field names."""

    def test_device_create_has_import_fields(self):
        """DeviceCreate should support fields used in YAML import."""
        schema_fields = get_schema_fields(schemas.DeviceCreate)
        # These are the main fields we import
        import_fields = {"name", "mgmt_host", "site_id", "access_config"}
        for field in import_fields:
            assert field in schema_fields, f"DeviceCreate missing import field '{field}'"

    def test_flow_create_has_import_fields(self):
        """FlowDefinitionCreate should support fields used in YAML import."""
        schema_fields = get_schema_fields(schemas.FlowDefinitionCreate)
        # FlowDefinitionCreate takes structured fields, not raw JSON
        # Graph-based flow definition
        required = {"name", "graph", "step_timeout_seconds"}
        for field in required:
            assert field in schema_fields, f"FlowDefinitionCreate missing import field '{field}'"


class TestFlowGraphSchemaAlignment:
    """Verify Flow Graph schema structure."""

    def test_flow_graph_node_has_core_fields(self):
        """FlowGraphNode should have all required fields."""
        schema_fields = get_schema_fields(schemas.FlowGraphNode)
        required = {"id", "type", "name", "position_x", "position_y", "port_anchors"}
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from FlowGraphNode"

    def test_flow_graph_node_has_step_fields(self):
        """FlowGraphNode should have step-related fields for step/approval nodes."""
        schema_fields = get_schema_fields(schemas.FlowGraphNode)
        step_fields = {"tags", "handler", "config", "params", "policy"}
        for field in step_fields:
            assert field in schema_fields, f"Step field '{field}' missing from FlowGraphNode"

    def test_flow_graph_edge_has_core_fields(self):
        """FlowGraphEdge should have all required fields."""
        schema_fields = get_schema_fields(schemas.FlowGraphEdge)
        required = {"source", "source_outcome", "target", "type", "label", "waypoints"}
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from FlowGraphEdge"

    def test_flow_graph_edge_has_no_id(self):
        """Edges are identified by (source, outcome, target, type) — no id field."""
        schema_fields = get_schema_fields(schemas.FlowGraphEdge)
        assert "id" not in schema_fields, (
            "FlowGraphEdge must not declare an 'id' field; edge identity is the "
            "(source, source_outcome, target, type) quadruple"
        )

    def test_flow_graph_definition_has_core_fields(self):
        """FlowGraphDefinition should have all required fields."""
        schema_fields = get_schema_fields(schemas.FlowGraphDefinition)
        required = {"nodes", "edges"}
        for field in required:
            assert field in schema_fields, (
                f"Required field '{field}' missing from FlowGraphDefinition"
            )

    def test_flow_graph_stats_has_core_fields(self):
        """FlowGraphStats should have all stat fields."""
        schema_fields = get_schema_fields(schemas.FlowGraphStats)
        required = {"node_count", "edge_count", "has_cycle", "has_unreachable_nodes"}
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from FlowGraphStats"

    def test_flow_validation_uses_graph_based_validation(self):
        """FlowValidation should have validation fields for flows."""
        schema_fields = get_schema_fields(schemas.FlowValidation)
        # Validation uses step_count (from graph nodes) and other fields
        assert "valid" in schema_fields, "FlowValidation should have 'valid' field"
        assert "errors" in schema_fields, "FlowValidation should have 'errors' field"

    def test_flow_definition_create_supports_v2_graph(self):
        """FlowDefinitionCreate should support graph-based flows."""
        schema_fields = get_schema_fields(schemas.FlowDefinitionCreate)
        assert "graph" in schema_fields, "FlowDefinitionCreate should have 'graph' for v2"
        # V1 steps removed
        assert "steps" not in schema_fields, (
            "FlowDefinitionCreate should not have 'steps' (v1 removed)"
        )
        assert "schema_version" not in schema_fields, (
            "FlowDefinitionCreate should not have 'schema_version' (v1 removed)"
        )


class TestImportExportBundleSchemaAlignment:
    """Verify import/export bundle schemas are properly typed."""

    def test_import_bundle_has_all_sections(self):
        """ImportBundle should have all entity sections + import-only secrets."""
        from apps.api.schemas_config_exchange import ImportBundle

        fields = get_schema_fields(ImportBundle)
        required = {
            "schema_version",
            "secrets",
            "sites",
            "devices",
            "flows",
            "notification_destinations",
            "flow_subscriptions",
            "variables",
            "schedules",
            "webhooks",
            "flow_attachments",
            "git_repositories",
        }
        for field in required:
            assert field in fields, f"ImportBundle missing section '{field}'"

    def test_export_bundle_matches_import_bundle(self):
        """ExportBundle has every ImportBundle section, secrets included (no values)."""
        from apps.api.schemas_config_exchange import ExportBundle, ImportBundle

        import_fields = get_schema_fields(ImportBundle)
        export_fields = get_schema_fields(ExportBundle)
        assert export_fields == import_fields
        assert "secrets" in export_fields

    def test_import_result_has_all_sections(self):
        """ImportResult should have all entity summaries + warnings."""
        from apps.api.schemas_config_exchange import ImportResult

        fields = get_schema_fields(ImportResult)
        required = {
            "success",
            "dry_run",
            "secrets",
            "sites",
            "devices",
            "flows",
            "notification_destinations",
            "flow_subscriptions",
            "variables",
            "schedules",
            "webhooks",
            "flow_attachments",
            "warnings",
        }
        for field in required:
            assert field in fields, f"ImportResult missing field '{field}'"

    def test_git_repository_bundle_has_core_fields(self):
        """GitRepositoryBundle should have name, url, branch, and secret ref fields."""
        from apps.api.schemas_config_exchange import GitRepositoryBundle

        fields = get_schema_fields(GitRepositoryBundle)
        required = {"name", "url", "branch", "auth_secret_ref", "ssh_key_secret_ref"}
        for field in required:
            assert field in fields, f"GitRepositoryBundle missing field '{field}'"

    def test_device_bundle_has_reference_fields(self):
        """DeviceBundle should expose site path + access_config refs."""
        from apps.api.schemas_config_exchange import DeviceBundle

        fields = get_schema_fields(DeviceBundle)
        # Uses 'site' (path) and access_config object, not FK IDs.
        assert "site" in fields, "DeviceBundle should have 'site' path reference"
        assert "access_config" in fields, "DeviceBundle should include access_config refs"
        assert "site_id" not in fields, "DeviceBundle should use 'site' path, not 'site_id'"
        assert "credential_id" not in fields, (
            "DeviceBundle should not include removed credential FK"
        )

    def test_site_bundle_has_parent_path(self):
        """SiteBundle should use parent path, not parent_id."""
        from apps.api.schemas_config_exchange import SiteBundle

        fields = get_schema_fields(SiteBundle)
        assert "parent" in fields, "SiteBundle should have 'parent' path reference"
        assert "parent_id" not in fields, "SiteBundle should use 'parent' path, not 'parent_id'"

    def test_flow_bundle_has_definition(self):
        """FlowBundle should have definition field for flow JSON."""
        from apps.api.schemas_config_exchange import FlowBundle

        fields = get_schema_fields(FlowBundle)
        required = {"name", "definition"}
        for field in required:
            assert field in fields, f"FlowBundle missing field '{field}'"

    def test_variable_bundle_has_core_fields(self):
        """VariableBundle should have name, value, and description."""
        from apps.api.schemas_config_exchange import VariableBundle

        fields = get_schema_fields(VariableBundle)
        required = {"name", "value", "description"}
        for field in required:
            assert field in fields, f"VariableBundle missing field '{field}'"

    def test_schedule_bundle_has_core_fields(self):
        """ScheduleBundle should have scheduling fields."""
        from apps.api.schemas_config_exchange import ScheduleBundle

        fields = get_schema_fields(ScheduleBundle)
        required = {
            "name",
            "flow",
            "schedule_type",
            "run_at",
            "cron_expression",
            "interval_seconds",
            "timezone",
        }
        for field in required:
            assert field in fields, f"ScheduleBundle missing field '{field}'"

    def test_webhook_bundle_has_core_fields(self):
        """WebhookEndpointBundle should have webhook fields, not secrets."""
        from apps.api.schemas_config_exchange import WebhookEndpointBundle

        fields = get_schema_fields(WebhookEndpointBundle)
        required = {"name", "flow", "auth_mode", "enabled"}
        for field in required:
            assert field in fields, f"WebhookEndpointBundle missing field '{field}'"
        assert "secret_id" not in fields, "WebhookEndpointBundle should not export secret_id"
        assert "path_token" not in fields, "WebhookEndpointBundle should not export path_token"
        # An endpoint targets exactly one flow; the plural field is accepted only
        # as a legacy input shim and must never reappear on the model itself.
        assert "flows" not in fields, "WebhookEndpointBundle must not expose legacy flows"

    def test_flow_attachment_bundle_has_core_fields(self):
        """FlowAttachmentBundle should have content fields."""
        from apps.api.schemas_config_exchange import FlowAttachmentBundle

        fields = get_schema_fields(FlowAttachmentBundle)
        required = {"flow", "filename", "content"}
        for field in required:
            assert field in fields, f"FlowAttachmentBundle missing field '{field}'"


class TestNotificationSchemaAlignment:
    """Verify Notification schema structure."""

    def test_notification_destination_has_core_fields(self):
        """NotificationDestination should have essential fields."""
        schema_fields = get_schema_fields(schemas.NotificationDestination)
        required = {"id", "name", "type", "enabled", "config_json", "created_at"}
        for field in required:
            assert field in schema_fields, (
                f"Required field '{field}' missing from NotificationDestination"
            )

    def test_notification_destination_create_has_required_fields(self):
        """NotificationDestinationCreate should have all required fields."""
        required = {"name", "type"}
        schema_fields = get_schema_fields(schemas.NotificationDestinationCreate)
        for field in required:
            assert field in schema_fields, (
                f"Required field '{field}' missing from NotificationDestinationCreate"
            )

    def test_flow_notification_subscription_has_core_fields(self):
        """FlowNotificationSubscription should have essential fields."""
        schema_fields = get_schema_fields(schemas.FlowNotificationSubscription)
        required = {"id", "flow_id", "destination_id", "event", "enabled", "created_at"}
        for field in required:
            assert field in schema_fields, (
                f"Required field '{field}' missing from FlowNotificationSubscription"
            )

    def test_notification_test_result_has_ok_field(self):
        """NotificationTestResult should have ok and error fields."""
        schema_fields = get_schema_fields(schemas.NotificationTestResult)
        assert "ok" in schema_fields, "NotificationTestResult should have 'ok' field"
        assert "error" in schema_fields, "NotificationTestResult should have 'error' field"


class TestGitRepositorySchemaAlignment:
    """Verify Git Repository schema structure."""

    def test_git_repository_create_has_core_fields(self):
        required = {"name", "url", "branch"}
        schema_fields = get_schema_fields(schemas.GitRepositoryCreate)
        for field in required:
            assert field in schema_fields, (
                f"Required field '{field}' missing from GitRepositoryCreate"
            )

    def test_git_repository_read_has_core_fields(self):
        required = {"id", "name", "url", "branch", "auth_secret_ref_set"}
        schema_fields = get_schema_fields(schemas.GitRepositoryRead)
        for field in required:
            assert field in schema_fields, (
                f"Required field '{field}' missing from GitRepositoryRead"
            )

    def test_git_tree_entry_has_core_fields(self):
        required = {"name", "path", "type"}
        schema_fields = get_schema_fields(schemas.GitTreeEntry)
        for field in required:
            assert field in schema_fields, f"Required field '{field}' missing from GitTreeEntry"

    def test_flow_git_config_update_has_core_fields(self):
        required = {"git_repo_id", "git_path", "git_branch", "sync_mode", "auto_commit"}
        schema_fields = get_schema_fields(schemas.FlowGitConfigUpdate)
        for field in required:
            assert field in schema_fields, (
                f"Required field '{field}' missing from FlowGitConfigUpdate"
            )
