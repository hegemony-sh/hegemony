# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for import/export bundle schemas.

Tests cover:
- SiteBundle validation
- DeviceBundle validation
- FlowBundle validation
- NotificationDestinationBundle validation
- FlowNotificationSubscriptionBundle validation
- ImportBundle and ExportBundle
- ImportSummary and ImportResult
"""

from datetime import UTC

import pytest
from pydantic import ValidationError

from apps.api.schemas_config_exchange import (
    CURRENT_SCHEMA_VERSION,
    SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES,
    SINGLE_YAML_OMITTED_FAMILIES,
    SINGLE_YAML_SECTION_FAMILIES,
    ConfigExchangeEnvelope,
    ConfigExchangeOperationRequest,
    DeviceBundle,
    ExportBundle,
    FlowAttachmentBundle,
    FlowBundle,
    FlowNotificationSubscriptionBundle,
    ImportBundle,
    ImportRequest,
    ImportResult,
    ImportSummary,
    NotificationDestinationBundle,
    PlatformSyncProfileBundle,
    ScheduleBundle,
    SecretBundle,
    SiteBundle,
    VariableBundle,
    WebhookEndpointBundle,
    get_config_exchange_envelope_model,
)
from packages.core.enums import (
    NotificationDestinationType,
    NotificationEvent,
    ScheduleType,
    WebhookAuthMode,
)
from packages.core.flow_definition import MAX_GRAPH_NODES

# ==============================================================================
# SiteBundle Tests
# ==============================================================================


class TestSiteBundle:
    """Tests for SiteBundle schema."""

    def test_minimal_valid(self):
        """Test minimal valid site."""
        site = SiteBundle(name="Site A")

        assert site.name == "Site A"
        assert site.description is None
        assert site.parent is None

    def test_full_site(self):
        """Test site with all fields."""
        site = SiteBundle(
            name="Prague DC",
            description="Prague data center",
            location="Prague, CZ",
            tags={"env": "production"},
            parent="Global/Europe",
        )

        assert site.location == "Prague, CZ"
        assert site.parent == "Global/Europe"
        assert site.tags == {"env": "production"}


# ==============================================================================
# DeviceBundle Tests
# ==============================================================================


class TestDeviceBundle:
    """Tests for DeviceBundle schema."""

    def test_minimal_valid(self):
        """Test minimal valid device."""
        device = DeviceBundle(name="router-1", mgmt_host="192.168.1.1")

        assert device.name == "router-1"
        assert device.mgmt_host == "192.168.1.1"
        assert device.mgmt_port == 22  # default

    def test_full_device(self):
        """Test device with all fields."""
        device = DeviceBundle(
            name="core-router",
            hostname="core-router.example.com",
            mgmt_host="10.0.0.1",
            mgmt_port=2222,
            site="Global/US/NYC",
            access_config={
                "ssh": {
                    "username_ref": "{{ env('SSH_USER') }}",
                    "password_ref": "{{ env('SSH_PASS') }}",
                },
                "enable": {
                    "password_ref": "{{ env('ENABLE_PASS') }}",
                },
            },
            platform="cisco-ios",
            attributes={"vendor": "Cisco", "model": "C9500", "current_version": "17.9.4"},
            tags={"role": "core"},
        )

        assert device.hostname == "core-router.example.com"
        assert device.mgmt_port == 2222
        assert device.platform == "cisco-ios"

    def test_invalid_port_low(self):
        """Test port below minimum is rejected."""
        with pytest.raises(ValidationError):
            DeviceBundle(name="test", mgmt_host="10.0.0.1", mgmt_port=0)

    def test_invalid_port_high(self):
        """Test port above maximum is rejected."""
        with pytest.raises(ValidationError):
            DeviceBundle(name="test", mgmt_host="10.0.0.1", mgmt_port=65536)

    def test_missing_mgmt_host(self):
        """Test that mgmt_host is required."""
        with pytest.raises(ValidationError):
            DeviceBundle(name="test")


# ==============================================================================
# FlowBundle Tests
# ==============================================================================


class TestFlowBundle:
    """Tests for FlowBundle schema."""

    def test_minimal_valid(self):
        """Test minimal valid flow."""
        flow = FlowBundle(
            name="upgrade-flow",
            definition={"nodes": [], "edges": []},
        )

        assert flow.name == "upgrade-flow"
        assert flow.definition == {"nodes": [], "edges": []}

    def test_with_description(self):
        """Test flow with description."""
        flow = FlowBundle(
            name="backup-flow",
            description="Backup configuration workflow",
            definition={"version": "2.0"},
        )

        assert flow.description == "Backup configuration workflow"

    def test_missing_definition(self):
        """Test that definition is required."""
        with pytest.raises(ValidationError):
            FlowBundle.model_validate({"name": "incomplete"})

    def test_graph_over_node_limit_rejected(self):
        """A graph with more nodes than allowed does not import."""
        nodes = [{"id": f"n{i}", "type": "step"} for i in range(MAX_GRAPH_NODES + 1)]
        with pytest.raises(ValidationError, match="the limit is"):
            FlowBundle(name="huge", definition={"graph": {"nodes": nodes, "edges": []}})

    def test_flat_layout_graph_over_node_limit_rejected(self):
        """Nodes and edges at the top level of the definition are counted too."""
        nodes = [{"id": f"n{i}", "type": "step"} for i in range(MAX_GRAPH_NODES + 1)]
        with pytest.raises(ValidationError, match="the limit is"):
            FlowBundle(name="huge-flat", definition={"nodes": nodes, "edges": []})

    def test_graph_at_node_limit_accepted(self):
        nodes = [{"id": f"n{i}", "type": "step"} for i in range(MAX_GRAPH_NODES)]
        flow = FlowBundle(name="large", definition={"graph": {"nodes": nodes, "edges": []}})

        assert len(flow.definition["graph"]["nodes"]) == MAX_GRAPH_NODES


# ==============================================================================
# NotificationDestinationBundle Tests
# ==============================================================================


class TestNotificationDestinationBundle:
    """Tests for NotificationDestinationBundle schema."""

    def test_email_destination(self):
        """Test email destination."""
        dest = NotificationDestinationBundle(
            name="ops-email",
            type=NotificationDestinationType.EMAIL,
            config_json={
                "to": ["ops@example.com"],
                "smtp_host_ref": "{{ env('HEGEMONY_SMTP_HOST_PRIMARY') }}",
            },
        )

        assert dest.name == "ops-email"
        assert dest.type == NotificationDestinationType.EMAIL
        assert dest.enabled is True  # default

    def test_shoutrrr_destination(self):
        """Test shoutrrr destination."""
        dest = NotificationDestinationBundle(
            name="slack-alerts",
            type=NotificationDestinationType.SHOUTRRR,
            enabled=True,
            config_json={"url_secret": "SLACK_WEBHOOK_URL"},
        )

        assert dest.type == NotificationDestinationType.SHOUTRRR

    def test_disabled_destination(self):
        """Test disabled destination."""
        dest = NotificationDestinationBundle(
            name="disabled-dest",
            type=NotificationDestinationType.EMAIL,
            enabled=False,
            config_json={},
        )

        assert dest.enabled is False


# ==============================================================================
# FlowNotificationSubscriptionBundle Tests
# ==============================================================================


class TestFlowNotificationSubscriptionBundle:
    """Tests for FlowNotificationSubscriptionBundle schema."""

    def test_minimal_valid(self):
        """Test minimal valid subscription."""
        sub = FlowNotificationSubscriptionBundle(
            flow="upgrade-flow",
            destination="ops-email",
            event=NotificationEvent.RUN_COMPLETED,
        )

        assert sub.flow == "upgrade-flow"
        assert sub.destination == "ops-email"
        assert sub.enabled is True

    def test_with_filters(self):
        """Test subscription with filters."""
        sub = FlowNotificationSubscriptionBundle(
            flow="my-flow",
            destination="my-dest",
            event=NotificationEvent.RUN_FAILED,
            enabled=True,
            filters_json={"status": ["failed", "error"]},
        )

        assert sub.filters_json == {"status": ["failed", "error"]}

    def test_disabled_subscription(self):
        """Test disabled subscription."""
        sub = FlowNotificationSubscriptionBundle(
            flow="my-flow",
            destination="my-dest",
            event=NotificationEvent.RUN_STARTED,
            enabled=False,
        )

        assert sub.enabled is False

    def test_unknown_event_rejected(self):
        """Test that unknown event strings are rejected by enum validation."""
        with pytest.raises(ValidationError):
            FlowNotificationSubscriptionBundle.model_validate(
                {
                    "flow": "my-flow",
                    "destination": "my-dest",
                    "event": "run.finished.eventually",
                }
            )


# ==============================================================================
# VariableBundle Tests
# ==============================================================================


class TestVariableBundle:
    """Tests for VariableBundle schema."""

    def test_minimal_valid(self):
        """Test minimal valid variable."""
        var = VariableBundle(name="my_var", value="hello")

        assert var.name == "my_var"
        assert var.value == "hello"
        assert var.description is None

    def test_full_variable(self):
        """Test variable with all fields."""
        var = VariableBundle(name="timeout_seconds", value=30, description="SSH timeout")

        assert var.value == 30
        assert var.description == "SSH timeout"

    def test_complex_value(self):
        """Test variable with dict/list value."""
        var = VariableBundle(name="ntp_servers", value=["10.0.0.1", "10.0.0.2"])

        assert var.value == ["10.0.0.1", "10.0.0.2"]

    def test_empty_name_rejected(self):
        """Test that empty name is rejected."""
        with pytest.raises(ValidationError):
            VariableBundle(name="", value="x")

    def test_invalid_name_rejected(self):
        """Test that names with invalid characters are rejected."""
        with pytest.raises(ValidationError):
            VariableBundle(name="my-var", value="x")  # hyphens not allowed

    def test_name_starting_with_digit_rejected(self):
        """Test that names starting with a digit are rejected."""
        with pytest.raises(ValidationError):
            VariableBundle(name="1var", value="x")


# ==============================================================================
# ScheduleBundle Tests
# ==============================================================================


class TestScheduleBundle:
    """Tests for ScheduleBundle schema."""

    def test_minimal_recurring(self):
        """Test minimal recurring schedule."""
        sched = ScheduleBundle(
            name="hourly-backup",
            flow="backup-flow",
            schedule_type=ScheduleType.RECURRING,
            cron_expression="0 * * * *",
        )

        assert sched.name == "hourly-backup"
        assert sched.flow == "backup-flow"
        assert sched.schedule_type == ScheduleType.RECURRING
        assert sched.timezone == "UTC"  # default

    def test_one_time_schedule(self):
        """Test one-time schedule with run_at."""
        from datetime import datetime

        sched = ScheduleBundle(
            name="one-shot",
            flow="upgrade-flow",
            schedule_type=ScheduleType.ONE_TIME,
            run_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
        )

        assert sched.run_at is not None

    def test_with_params(self):
        """Test schedule with run params."""
        sched = ScheduleBundle(
            name="param-sched",
            flow="my-flow",
            schedule_type=ScheduleType.RECURRING,
            interval_seconds=3600,
            params={"dry_run": True},
        )

        assert sched.interval_seconds == 3600
        assert sched.params == {"dry_run": True}

    def test_interval_too_short(self):
        """Test that interval_seconds below 60 is rejected."""
        with pytest.raises(ValidationError):
            ScheduleBundle.model_validate(
                {
                    "name": "fast",
                    "flow": "f",
                    "schedule_type": "recurring",
                    "interval_seconds": 10,
                }
            )

    def test_enabled_default(self):
        """Test that enabled defaults to True."""
        sched = ScheduleBundle(name="s", flow="f", schedule_type=ScheduleType.RECURRING)
        assert sched.enabled is True

    def test_unknown_schedule_type_rejected(self):
        """Test that unknown schedule_type strings are rejected."""
        with pytest.raises(ValidationError):
            ScheduleBundle.model_validate({"name": "s", "flow": "f", "schedule_type": "eventually"})


# ==============================================================================
# WebhookEndpointBundle Tests
# ==============================================================================


class TestWebhookEndpointBundle:
    """Tests for WebhookEndpointBundle schema."""

    def test_minimal_valid(self):
        """Test minimal valid webhook."""
        wh = WebhookEndpointBundle(name="deploy-hook", flow="deploy-flow")

        assert wh.name == "deploy-hook"
        assert wh.flow == "deploy-flow"
        assert wh.auth_mode == WebhookAuthMode.HMAC_SHA256
        assert wh.replay_window_seconds == 300
        assert wh.rate_limit_per_minute == 60

    def test_full_webhook(self):
        """Test webhook with all fields."""
        wh = WebhookEndpointBundle(
            name="ci-hook",
            description="CI/CD trigger",
            flow="build-flow",
            auth_mode=WebhookAuthMode.BEARER,
            secret_ref="ci-bearer-token",
            replay_window_seconds=60,
            rate_limit_per_minute=10,
            flow_version=3,
            allowed_source_ips=["10.0.0.0/8"],
            payload_mapping={"branch": "$.ref"},
            enabled=False,
        )

        assert wh.flow == "build-flow"
        assert wh.flow_version == 3
        assert wh.enabled is False
        assert wh.secret_ref == "ci-bearer-token"

    def test_secret_ref_defaults_to_none(self):
        """An endpoint may omit the secret; auth is then unconfigured."""
        wh = WebhookEndpointBundle(name="deploy-hook", flow="deploy-flow")

        assert wh.secret_ref is None

    def test_hmac_sha512_is_accepted(self):
        """NetBox's own signature mode imports by its name."""
        wh = WebhookEndpointBundle.model_validate(
            {"name": "netbox-hook", "flow": "deploy-flow", "auth_mode": "hmac_sha512"}
        )

        assert wh.auth_mode == WebhookAuthMode.HMAC_SHA512

    def test_unknown_auth_mode_rejected(self):
        """Test that unknown auth_mode strings are rejected."""
        with pytest.raises(ValidationError):
            WebhookEndpointBundle.model_validate(
                {
                    "name": "bad-hook",
                    "flow": "deploy-flow",
                    "auth_mode": "totally-unknown",
                }
            )

    def test_legacy_single_entry_flows_accepted(self):
        """A legacy single-entry ``flows`` list maps onto ``flow``."""
        wh = WebhookEndpointBundle.model_validate({"name": "legacy-hook", "flows": ["x"]})

        assert wh.flow == "x"

    def test_legacy_multi_entry_flows_rejected(self):
        """A legacy multi-entry ``flows`` list is rejected with guidance."""
        with pytest.raises(ValidationError, match="multi-flow webhooks are no longer supported"):
            WebhookEndpointBundle.model_validate({"name": "legacy-hook", "flows": ["a", "b"]})

    def test_legacy_empty_flows_rejected(self):
        """A legacy empty ``flows`` list is rejected."""
        with pytest.raises(ValidationError):
            WebhookEndpointBundle.model_validate({"name": "bad", "flows": []})

    def test_missing_flow_rejected(self):
        """Test that flow is required."""
        with pytest.raises(ValidationError):
            WebhookEndpointBundle.model_validate({"name": "bad"})

    def test_empty_flow_rejected(self):
        """Test that an empty flow name is rejected."""
        with pytest.raises(ValidationError):
            WebhookEndpointBundle(name="bad", flow="")

    def test_replay_window_limits(self):
        """Test replay_window_seconds validation."""
        with pytest.raises(ValidationError):
            WebhookEndpointBundle(name="bad", flow="f", replay_window_seconds=9999)


# ==============================================================================
# FlowAttachmentBundle Tests
# ==============================================================================


class TestFlowAttachmentBundle:
    """Tests for FlowAttachmentBundle schema."""

    def test_minimal_valid(self):
        """Test minimal valid attachment."""
        att = FlowAttachmentBundle(
            flow="my-flow",
            filename="config.yaml",
            content="key: value\n",
        )

        assert att.flow == "my-flow"
        assert att.filename == "config.yaml"

    def test_empty_filename_rejected(self):
        """Test that empty filename is rejected."""
        with pytest.raises(ValidationError):
            FlowAttachmentBundle(flow="f", filename="", content="x")

    def test_missing_content(self):
        """Test that content is required."""
        with pytest.raises(ValidationError):
            FlowAttachmentBundle.model_validate({"flow": "f", "filename": "f.txt"})


# ==============================================================================
# ImportBundle Tests
# ==============================================================================


class TestImportBundle:
    """Tests for ImportBundle schema."""

    def test_empty_bundle(self):
        """Test empty import bundle."""
        bundle = ImportBundle()

        assert bundle.schema_version == CURRENT_SCHEMA_VERSION
        assert bundle.sites == []
        assert bundle.devices == []
        assert bundle.flows == []
        assert bundle.variables == []
        assert bundle.schedules == []
        assert bundle.webhooks == []
        assert bundle.flow_attachments == []
        assert bundle.secrets == []

    def test_partial_bundle(self):
        """Test bundle with some items."""
        bundle = ImportBundle(
            sites=[SiteBundle(name="site1")],
        )

        assert len(bundle.sites) == 1
        assert len(bundle.devices) == 0
        assert len(bundle.variables) == 0

    def test_full_bundle(self):
        """Test bundle with all item types."""
        bundle = ImportBundle(
            schema_version=2,
            secrets=[SecretBundle(name="secret1", values={"token": "s3cr3t"})],
            sites=[SiteBundle(name="site1")],
            devices=[DeviceBundle(name="dev1", mgmt_host="10.0.0.1")],
            flows=[FlowBundle(name="flow1", definition={})],
            notification_destinations=[
                NotificationDestinationBundle(
                    name="dest1",
                    type=NotificationDestinationType.EMAIL,
                    config_json={},
                )
            ],
            flow_subscriptions=[
                FlowNotificationSubscriptionBundle(
                    flow="flow1",
                    destination="dest1",
                    event=NotificationEvent.RUN_COMPLETED,
                )
            ],
            variables=[VariableBundle(name="my_var", value="test")],
            schedules=[
                ScheduleBundle(name="s1", flow="flow1", schedule_type=ScheduleType.RECURRING)
            ],
            webhooks=[WebhookEndpointBundle(name="wh1", flow="flow1")],
            flow_attachments=[FlowAttachmentBundle(flow="flow1", filename="f.txt", content="data")],
        )

        assert len(bundle.flows) == 1
        assert len(bundle.secrets) == 1
        assert len(bundle.notification_destinations) == 1
        assert len(bundle.variables) == 1
        assert len(bundle.schedules) == 1
        assert len(bundle.webhooks) == 1
        assert len(bundle.flow_attachments) == 1

    def test_v1_bundle_rejected(self):
        """Single-YAML imports now advertise and accept only schema version 2."""
        with pytest.raises(ValidationError, match="Input should be 2"):
            ImportBundle(
                schema_version=1,
                sites=[SiteBundle(name="site1")],
            )


class TestDynamicEnvelope:
    """Tests for adapter-driven dynamic envelope construction."""

    def test_public_config_exchange_envelope_binding_matches_bundle_shapes(self):
        """Public envelope binding should be available and shape-compatible."""
        envelope_fields = set(ConfigExchangeEnvelope.model_fields.keys())
        import_fields = set(ImportBundle.model_fields.keys())
        export_fields = set(ExportBundle.model_fields.keys())

        assert envelope_fields == import_fields
        assert export_fields == import_fields

    def test_cached_dynamic_model_is_stable(self):
        """Repeated envelope model requests should return the cached model class."""
        first = get_config_exchange_envelope_model("ImportBundle")
        second = get_config_exchange_envelope_model("ImportBundle")

        assert first is second

    def test_single_yaml_section_map_has_canonical_sections(self):
        """Canonical single-YAML section names should stay pinned."""
        assert set(SINGLE_YAML_SECTION_FAMILIES.keys()) == {
            "sites",
            "devices",
            "flows",
            "notification_destinations",
            "flow_subscriptions",
            "variables",
            "schedules",
            "webhooks",
            "git_repositories",
            "inventory_providers",
            "secret_backends",
            "secrets",
            "file_repositories",
            "registry_credentials",
            "permission_overrides",
            "permission_action_overrides",
            "permission_step_up_overrides",
            "platform_settings",
            "platform_sync_profiles",
        }

    def test_single_yaml_import_only_section_map_is_empty(self):
        """Secrets are exported (key names, never values), so nothing is import-only."""
        assert SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES == {}

    def test_single_yaml_omitted_family_set_is_explicit(self):
        """Families with no single-YAML sections should be explicit."""
        assert set() == SINGLE_YAML_OMITTED_FAMILIES


# ==============================================================================
# ExportBundle Tests
# ==============================================================================


class TestExportBundle:
    """Tests for ExportBundle schema."""

    def test_empty_bundle(self):
        """Test empty export bundle."""
        bundle = ExportBundle()

        assert bundle.schema_version == CURRENT_SCHEMA_VERSION

    def test_export_has_secrets_section(self):
        """ExportBundle carries every import section, secrets included."""
        import_fields = set(ImportBundle.model_fields.keys())
        export_fields = set(ExportBundle.model_fields.keys())

        assert export_fields == import_fields
        assert "secrets" in export_fields

    def test_secret_bundle_keys_without_values(self):
        """An exported secret lists key names and holds no values."""
        secret = SecretBundle(name="api-token", backend_ref="vault", keys=["token"])
        assert secret.values is None
        assert secret.keys == ["token"]

    def test_secret_bundle_keeps_backend_key_names_but_rejects_bad_values(self):
        """Exported key names are whatever the backend holds; values keep the API's rules."""
        assert SecretBundle(name="s", keys=["api-key", "client.secret"]).keys == [
            "api-key",
            "client.secret",
        ]
        with pytest.raises(ValidationError):
            SecretBundle(name="s", keys=[""])
        with pytest.raises(ValidationError):
            SecretBundle(name="s", values={"1bad": "x"})
        with pytest.raises(ValidationError):
            SecretBundle(name="s", values={})
        with pytest.raises(ValidationError):
            SecretBundle(name="s", values={"token": ""})

    def test_all_v2_sections_present(self):
        """Test that ExportBundle has all v2 sections."""
        fields = set(ExportBundle.model_fields.keys())
        v2_sections = {"variables", "schedules", "webhooks", "flow_attachments"}
        for section in v2_sections:
            assert section in fields, f"ExportBundle missing v2 section '{section}'"


# ==============================================================================
# ImportSummary Tests
# ==============================================================================


class TestImportSummary:
    """Tests for ImportSummary schema."""

    def test_default_values(self):
        """Test default values."""
        summary = ImportSummary()

        assert summary.created == 0
        assert summary.updated == 0
        assert summary.skipped == 0
        assert summary.errors == []

    def test_with_values(self):
        """Test with values."""
        summary = ImportSummary(
            created=5,
            updated=3,
            skipped=2,
            errors=["Error 1", "Error 2"],
        )

        assert summary.created == 5
        assert len(summary.errors) == 2


# ==============================================================================
# ImportResult Tests
# ==============================================================================


class TestImportResult:
    """Tests for ImportResult schema."""

    def test_success_result(self):
        """Test successful import result."""
        result = ImportResult(
            success=True,
            devices=ImportSummary(created=5),
        )

        assert result.success is True
        assert result.devices.created == 5

    def test_failure_result(self):
        """Test failed import result."""
        result = ImportResult(
            success=False,
            devices=ImportSummary(errors=["Device not found"]),
        )

        assert result.success is False
        assert len(result.devices.errors) == 1

    def test_all_sections_present(self):
        """Test that ImportResult has all entity sections."""
        result = ImportResult(success=True)

        assert isinstance(result.secrets, ImportSummary)
        assert isinstance(result.sites, ImportSummary)
        assert isinstance(result.devices, ImportSummary)
        assert isinstance(result.flows, ImportSummary)
        assert isinstance(result.notification_destinations, ImportSummary)
        assert isinstance(result.flow_subscriptions, ImportSummary)
        assert isinstance(result.variables, ImportSummary)
        assert isinstance(result.schedules, ImportSummary)
        assert isinstance(result.webhooks, ImportSummary)
        assert isinstance(result.flow_attachments, ImportSummary)

        # Every section should expose a diffs list
        assert result.flows.diffs == []

    def test_warnings_field(self):
        """Test warnings field."""
        result = ImportResult(
            success=True,
            warnings=["Webhook 'ci-hook': secret auto-generated"],
        )

        assert len(result.warnings) == 1
        assert "secret" in result.warnings[0]

    def test_warnings_default_empty(self):
        """Test that warnings defaults to empty list."""
        result = ImportResult(success=True)
        assert result.warnings == []


# ==============================================================================
# ImportRequest Tests
# ==============================================================================


class TestImportRequest:
    """Tests for ImportRequest schema."""

    def test_valid_request(self):
        """Test valid import request."""
        req = ImportRequest(yaml_content="schema_version: 2\nsites: []\ndevices: []")

        assert "schema_version" in req.yaml_content

    def test_missing_content(self):
        """Test that yaml_content is required."""
        with pytest.raises(ValidationError):
            ImportRequest.model_validate({})


class TestConfigExchangeOperationRequest:
    """Tests for generic Configuration Exchange operation request schema."""

    def test_extra_fields_rejected(self):
        """Test that undeclared fields are rejected instead of silently ignored."""
        with pytest.raises(ValidationError):
            ConfigExchangeOperationRequest.model_validate(
                {
                    "operation": "export",
                    "transport": "download",
                    "layout": "single_yaml",
                    "unexpected": "nope",
                }
            )


class TestPlatformSyncProfileBundle:
    """A profile written while profiles had a mode still gets every other check."""

    PROFILE = {
        "name": "legacy-backup",
        "git_repository": "platform-backups",
        "branch": "main",
        "base_path": "platform/legacy",
    }

    def test_legacy_keys_do_not_excuse_a_misspelled_key(self):
        """Dropping the old keys must not loosen the strict schema for the rest."""
        with pytest.raises(ValidationError) as exc_info:
            PlatformSyncProfileBundle.model_validate(
                {
                    **self.PROFILE,
                    "mode": "backup",
                    "destructive_policy": "block",
                    "included_familes": ["variable"],
                }
            )
        (error,) = exc_info.value.errors()
        assert error["type"] == "extra_forbidden"
        assert error["loc"] == ("included_familes",)

    def test_an_empty_mode_is_ignored_like_a_missing_one(self):
        """A blanked ``mode:`` line names no mode, so it is not refused as one."""
        bundle = PlatformSyncProfileBundle.model_validate({**self.PROFILE, "mode": None})
        assert bundle.name == "legacy-backup"
        assert "mode" not in bundle.model_dump()
