# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Round-trip integration tests for import/export v2 (sanity patch).

Tests exercise the actual import endpoint logic against a SQLite test DB
to verify create, upsert, skip, error, and round-trip semantics for all
10 entity types.
"""

import hashlib
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import yaml
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    Device,
    FlowAttachment,
    FlowDefinition,
    FlowNotificationSubscription,
    Schedule,
    Secret,
    SecretBackend,
    Site,
    Variable,
    WebhookEndpoint,
)
from apps.api.schemas_config_exchange import (
    CURRENT_SCHEMA_VERSION,
    ImportRequest,
)
from apps.api.services import secret_clients
from apps.api.services.sync.serialization.layouts.single_yaml import (
    export_single_yaml,
    import_single_yaml,
    secret_backend_change_routes,
)
from packages.core.enums import ScheduleStatus

# ============================================================
# Helpers
# ============================================================


async def import_yaml(body: ImportRequest, _request, db: AsyncSession):
    return await import_single_yaml(body, db, created_by=None)


async def export_yaml(_request, db: AsyncSession) -> Response:
    yaml_content = await export_single_yaml(db)
    return Response(
        content=yaml_content,
        media_type="application/x-yaml",
        headers={"Content-Disposition": "attachment; filename=hegemony-export.yaml"},
    )


def _make_yaml(**sections: list) -> str:
    """Build YAML string from keyword sections."""
    data: dict = {"schema_version": CURRENT_SCHEMA_VERSION}
    data.update(sections)
    return yaml.dump(data, default_flow_style=False)


FULL_YAML = _make_yaml(
    sites=[
        {"name": "Global"},
        {"name": "US", "parent": "Global", "location": "United States"},
    ],
    devices=[
        {
            "name": "router-01",
            "mgmt_host": "10.0.0.1",
            "site": "Global/US",
            "access_config": {
                "ssh": {
                    "username_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_USER') }}",
                    "password_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_PASS') }}",
                },
                "enable": {
                    "password_ref": "{{ secret('vault://orgs/default/secrets/refs/ENABLE_PASS') }}",
                },
            },
            "platform": "ios-xe",
            "attributes": {"vendor": "Cisco"},
        },
    ],
    flows=[
        {
            "name": "test-flow",
            "description": "A test flow",
            "definition": {"nodes": [], "edges": []},
        },
    ],
    variables=[
        {"name": "ntp_server", "value": "10.0.0.253", "description": "NTP server"},
    ],
    flow_attachments=[
        {
            "flow": "test-flow",
            "filename": "config.yaml",
            "content": "key: value\n",
        },
    ],
    notification_destinations=[
        {
            "name": "ops-email",
            "type": "email",
            "config_json": {"to": ["ops@example.com"]},
        },
    ],
    schedules=[
        {
            "name": "nightly-check",
            "flow": "test-flow",
            "schedule_type": "recurring",
            "cron_expression": "0 2 * * *",
            "timezone": "UTC",
        },
    ],
    webhooks=[
        {
            "name": "ci-hook",
            "flow": "test-flow",
            "auth_mode": "hmac_sha256",
        },
    ],
    flow_subscriptions=[
        {
            "flow": "test-flow",
            "destination": "ops-email",
            "event": "run.completed",
        },
    ],
)


# ============================================================
# Create (happy-path) Tests
# ============================================================


class TestImportCreate:
    """Import into an empty DB creates all entities."""

    @pytest.mark.asyncio
    async def test_full_import_creates_all(self, db_session: AsyncSession):
        """All current entity sections are created from full YAML."""
        req = ImportRequest(yaml_content=FULL_YAML)
        result = await import_yaml(req, None, db_session)

        assert result.success is True
        assert result.sites.created == 2
        assert result.devices.created == 1
        assert result.flows.created == 1
        assert result.variables.created == 1
        assert result.flow_attachments.created == 1
        assert result.notification_destinations.created == 1
        assert result.schedules.created == 1
        assert result.webhooks.created == 1
        assert result.flow_subscriptions.created == 1

    @pytest.mark.asyncio
    async def test_device_access_config_persisted(self, db_session: AsyncSession):
        """Device access_config is stored correctly."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        device = (await db_session.execute(select(Device))).scalar_one()
        assert device.access_config == {
            "ssh": {
                "username_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_USER') }}",
                "password_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_PASS') }}",
            },
            "enable": {
                "password_ref": "{{ secret('vault://orgs/default/secrets/refs/ENABLE_PASS') }}",
            },
        }

    @pytest.mark.asyncio
    async def test_site_hierarchy(self, db_session: AsyncSession):
        """Sites with parent references form a hierarchy."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        us = (await db_session.execute(select(Site).where(Site.name == "US"))).scalar_one()
        parent = (await db_session.execute(select(Site).where(Site.name == "Global"))).scalar_one()
        assert us.parent_id == parent.id

    @pytest.mark.asyncio
    async def test_device_references_resolved(self, db_session: AsyncSession):
        """Device site references are resolved and access_config retained."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        device = (await db_session.execute(select(Device))).scalar_one()
        assert device.site_id is not None
        assert (
            device.access_config["ssh"]["username_ref"]
            == "{{ secret('vault://orgs/default/secrets/refs/SSH_USER') }}"
        )
        assert device.platform == "ios-xe"

    @pytest.mark.asyncio
    async def test_flow_attachment_hash(self, db_session: AsyncSession):
        """Flow attachment content hash is computed on import."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        att = (await db_session.execute(select(FlowAttachment))).scalar_one()
        expected_hash = hashlib.sha256(b"key: value\n").hexdigest()
        assert att.content_hash == expected_hash
        assert att.filename == "config.yaml"

    @pytest.mark.asyncio
    async def test_schedule_always_disabled(self, db_session: AsyncSession):
        """Imported schedules must always start DISABLED."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        sched = (await db_session.execute(select(Schedule))).scalar_one()
        assert sched.status == ScheduleStatus.DISABLED

    @pytest.mark.asyncio
    async def test_webhook_generates_path_token(self, db_session: AsyncSession):
        """Webhook import auto-generates a path_token."""
        req = ImportRequest(yaml_content=FULL_YAML)
        result = await import_yaml(req, None, db_session)

        wh = (await db_session.execute(select(WebhookEndpoint))).scalar_one()
        assert wh.path_token is not None
        assert len(wh.path_token) > 16
        # Warning should mention manual auth setup
        assert any("secret" in w.lower() or "auth" in w.lower() for w in result.warnings)

    @pytest.mark.asyncio
    async def test_reimport_keeps_the_webhook_path_token(self, db_session: AsyncSession):
        """Updating an endpoint from a bundle must not change the URL callers use."""

        def bundle(description: str) -> str:
            """The same endpoint twice; only the description differs between imports."""
            return _make_yaml(
                flows=[{"name": "test-flow", "definition": {"graph": {"nodes": [], "edges": []}}}],
                webhooks=[{"name": "ci-hook", "flow": "test-flow", "description": description}],
            )

        await import_yaml(ImportRequest(yaml_content=bundle("v1")), None, db_session)
        wh = (await db_session.execute(select(WebhookEndpoint))).scalar_one()
        first_token = wh.path_token
        assert first_token

        result = await import_yaml(ImportRequest(yaml_content=bundle("v2")), None, db_session)

        assert result.webhooks.errors == []
        assert result.webhooks.updated == 1
        await db_session.refresh(wh)
        assert wh.description == "v2"
        assert wh.path_token == first_token
        # The update still lacks a secret, and says the token was kept, not minted.
        assert any(
            "no secret_ref" in warning and "path token is kept" in warning
            for warning in result.warnings
        ), result.warnings

    @pytest.mark.asyncio
    async def test_reimport_with_a_secret_needs_no_operator_action(self, db_session: AsyncSession):
        """An update that names a secret keeps its token: nothing to warn about."""
        db_session.add(Secret(id=uuid4(), name="ci-hmac", folder="orgs/default/secrets/ci/hmac"))
        await db_session.commit()

        def bundle(description: str) -> str:
            """The same endpoint with a secret; only the description differs."""
            return _make_yaml(
                flows=[{"name": "test-flow", "definition": {"graph": {"nodes": [], "edges": []}}}],
                webhooks=[
                    {
                        "name": "ci-hook",
                        "flow": "test-flow",
                        "secret_ref": "ci-hmac",
                        "description": description,
                    }
                ],
            )

        first = await import_yaml(ImportRequest(yaml_content=bundle("v1")), None, db_session)
        assert any("path token assigned on import" in w for w in first.warnings), first.warnings

        second = await import_yaml(ImportRequest(yaml_content=bundle("v2")), None, db_session)

        assert second.webhooks.errors == []
        assert second.webhooks.updated == 1
        assert not any("Webhook 'ci-hook'" in w for w in second.warnings), second.warnings

    @pytest.mark.asyncio
    async def test_webhook_secret_ref_links_the_secret(self, db_session: AsyncSession):
        """A bundle wires webhook auth by naming a secret, never by carrying it."""
        db_session.add(
            Secret(
                id=uuid4(),
                name="ci-hmac",
                folder="orgs/default/secrets/ci/hmac",
            )
        )
        await db_session.commit()

        yaml_content = _make_yaml(
            flows=[
                {
                    "name": "test-flow",
                    "definition": {"graph": {"nodes": [], "edges": []}},
                }
            ],
            webhooks=[
                {
                    "name": "ci-hook",
                    "flow": "test-flow",
                    "auth_mode": "hmac_sha256",
                    "secret_ref": "ci-hmac",
                }
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.webhooks.errors == []
        secret = (
            await db_session.execute(select(Secret).where(Secret.name == "ci-hmac"))
        ).scalar_one()
        wh = (await db_session.execute(select(WebhookEndpoint))).scalar_one()
        assert wh.secret_id == secret.id
        # A wired endpoint is not warned about as unconfigured.
        assert not any("no secret_ref" in warning for warning in result.warnings)

        # The name round-trips; the value never enters the bundle.
        exported = yaml.safe_load(await export_single_yaml(db_session))
        assert exported["webhooks"][0]["secret_ref"] == "ci-hmac"
        assert "demo-secret" not in str(exported)

    @pytest.mark.asyncio
    async def test_webhook_without_secret_ref_is_warned_about(self, db_session: AsyncSession):
        """An endpoint with no secret rejects every delivery; say so on import."""
        req = ImportRequest(yaml_content=FULL_YAML)
        result = await import_yaml(req, None, db_session)

        assert any("no secret_ref" in warning for warning in result.warnings)

    @pytest.mark.asyncio
    async def test_webhook_flow_linked(self, db_session: AsyncSession):
        """Webhook import links the endpoint to the referenced flow."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        wh = (await db_session.execute(select(WebhookEndpoint))).scalar_one()
        flow = (
            await db_session.execute(
                select(FlowDefinition).where(FlowDefinition.name == "test-flow")
            )
        ).scalar_one()
        assert wh.flow_id == flow.id

    @pytest.mark.asyncio
    async def test_export_fails_on_webhook_without_a_linked_flow(self, db_session: AsyncSession):
        """An unlinked endpoint blocks the export rather than vanishing from it.

        ``webhook_endpoints.flow_id`` is ON DELETE SET NULL, so a purged flow can
        leave an endpoint with nothing to name in the bundle. Dropping it would
        make the export silently lossy.
        """
        from apps.api.services.sync.operations.errors import ExportBlockedError
        from apps.api.services.sync.serialization.layouts.single_yaml import export_single_yaml

        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        wh = (await db_session.execute(select(WebhookEndpoint))).scalar_one()
        wh.flow_id = None
        await db_session.commit()

        with pytest.raises(ExportBlockedError) as excinfo:
            await export_single_yaml(db_session)
        assert wh.name in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_flow_subscription_created(self, db_session: AsyncSession):
        """Flow notification subscription references are resolved."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        sub = (await db_session.execute(select(FlowNotificationSubscription))).scalar_one()
        assert sub.event == "run.completed"
        assert sub.enabled is True


# ============================================================
# Upsert / Skip Tests
# ============================================================


class TestImportUpsert:
    """Re-importing same data should skip; changed data should update."""

    @pytest.mark.asyncio
    async def test_double_import_skips(self, db_session: AsyncSession):
        """Second identical import counts everything as skipped."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)  # first run

        result = await import_yaml(req, None, db_session)  # second run

        assert result.success is True
        assert result.sites.skipped == 2
        assert result.devices.skipped == 1
        assert result.flows.skipped == 1
        assert result.variables.skipped == 1
        assert result.flow_attachments.skipped == 1
        assert result.notification_destinations.skipped == 1
        assert result.schedules.skipped == 1
        assert result.webhooks.created == 0
        assert result.webhooks.errors == []
        assert result.webhooks.skipped == 1
        assert result.flow_subscriptions.skipped == 1

    @pytest.mark.asyncio
    async def test_reimporting_one_section_alone_skips(self, db_session: AsyncSession):
        """An import loads only the live state its sections need: each must have all of it."""
        await import_yaml(ImportRequest(yaml_content=FULL_YAML), None, db_session)
        exported = yaml.safe_load(await export_single_yaml(db_session))
        sections = [name for name in yaml.safe_load(FULL_YAML) if name != "schema_version"]
        assert "flow_attachments" in sections

        for section in sections:
            bundle = _make_yaml(
                **{section: exported[section], "flow_defaults": exported["flow_defaults"]}
            )
            result = await import_yaml(ImportRequest(yaml_content=bundle), None, db_session)
            summary = getattr(result, section)
            assert (summary.errors, summary.created, summary.updated) == ([], 0, 0), section
            assert summary.skipped == len(exported[section]), section

    @pytest.mark.asyncio
    async def test_a_text_yaml_changes_on_reading_is_no_change(self, db_session: AsyncSession):
        """YAML reads U+0085 back as a newline, so the bundle can never hold it."""
        stored = "first\nsecond\x85third"
        db_session.add(Variable(id=uuid4(), name="motd", value="x", description=stored))
        await db_session.commit()
        exported = await export_single_yaml(db_session)
        assert yaml.safe_load(exported)["variables"][0]["description"] != stored

        result = await import_yaml(ImportRequest(yaml_content=exported), None, db_session)
        assert (result.variables.updated, result.variables.skipped) == (0, 1)

    @pytest.mark.asyncio
    async def test_import_reads_only_the_secrets_it_names(
        self, db_session: AsyncSession, monkeypatch
    ):
        """Comparing a secret costs a read from its backend, which logs each one."""
        reads: list[str] = []

        class Backend:
            def read(self, path: str) -> dict[str, str]:
                reads.append(path)
                return {"token": "x"}

        monkeypatch.setattr(secret_clients, "get_backend_client", lambda *_a, **_kw: Backend())
        backend = SecretBackend(
            id=uuid4(), tag="bao", scheme="bao", name="Bao", type="vault", enabled=True, config={}
        )
        db_session.add(backend)
        for name in ("one", "two"):
            db_session.add(Secret(id=uuid4(), name=name, folder=f"f/{name}", backend_id=backend.id))
        await db_session.commit()
        exported = yaml.safe_load(await export_single_yaml(db_session))
        assert reads == ["f/one", "f/two"]
        reads.clear()

        backends = _make_yaml(secret_backends=exported["secret_backends"])
        assert await secret_backend_change_routes(db_session, backends) == []
        for bundle in (FULL_YAML, backends):
            result = await import_yaml(ImportRequest(yaml_content=bundle), None, db_session)
            assert result.success is True
        assert reads == []

        one = _make_yaml(secrets=[s for s in exported["secrets"] if s["name"] == "one"])
        result = await import_yaml(ImportRequest(yaml_content=one), None, db_session)
        assert (result.secrets.skipped, result.secrets.errors) == (1, [])
        assert reads == ["f/one"]

    @pytest.mark.asyncio
    async def test_device_access_config_update(self, db_session: AsyncSession):
        """Changed device access_config field is updated."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        updated_yaml = _make_yaml(
            devices=[
                {
                    "name": "router-01",
                    "mgmt_host": "10.0.0.1",
                    "site": "Global/US",
                    "attributes": {"vendor": "Cisco"},
                    "access_config": {
                        "ssh": {
                            "username_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_USER_V2') }}",
                            "password_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_PASS') }}",
                        }
                    },
                },
            ]
        )
        result = await import_yaml(ImportRequest(yaml_content=updated_yaml), None, db_session)

        assert result.devices.updated == 1
        device = (await db_session.execute(select(Device))).scalar_one()
        assert (
            device.access_config["ssh"]["username_ref"]
            == "{{ secret('vault://orgs/default/secrets/refs/SSH_USER_V2') }}"
        )

    @pytest.mark.asyncio
    async def test_variable_update(self, db_session: AsyncSession):
        """Changed variable value is updated."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        updated_yaml = _make_yaml(variables=[{"name": "ntp_server", "value": "10.0.0.254"}])
        result = await import_yaml(ImportRequest(yaml_content=updated_yaml), None, db_session)

        assert result.variables.updated == 1
        var = (await db_session.execute(select(Variable))).scalar_one()
        assert var.value == "10.0.0.254"

    @pytest.mark.asyncio
    async def test_flow_update_bumps_version(self, db_session: AsyncSession):
        """Updating a flow definition bumps its version."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        updated_yaml = _make_yaml(
            flows=[
                {
                    "name": "test-flow",
                    "definition": {
                        "nodes": [{"id": "start", "type": "start"}],
                        "edges": [],
                    },
                }
            ]
        )
        result = await import_yaml(ImportRequest(yaml_content=updated_yaml), None, db_session)
        assert result.flows.updated == 1

        flow = (await db_session.execute(select(FlowDefinition))).scalar_one()
        assert flow.version == 2

    @pytest.mark.asyncio
    async def test_device_update_can_clear_site_and_access_config(self, db_session: AsyncSession):
        """Explicit nulls clear existing site/access_config on device updates."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        updated_yaml = _make_yaml(
            devices=[
                {
                    "name": "router-01",
                    "mgmt_host": "10.0.0.1",
                    "site": None,
                    "access_config": None,
                }
            ]
        )
        result = await import_yaml(ImportRequest(yaml_content=updated_yaml), None, db_session)

        assert result.devices.updated == 1
        device = (await db_session.execute(select(Device))).scalar_one()
        assert device.site_id is None
        assert device.access_config == {}


# ============================================================
# Partial Import Tests
# ============================================================


class TestPartialImport:
    """Importing a subset of sections only touches those sections."""

    @pytest.mark.asyncio
    async def test_devices_only(self, db_session: AsyncSession):
        """Import only devices."""
        yaml_content = _make_yaml(devices=[{"name": "dev-only", "mgmt_host": "10.0.0.2"}])
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is True
        assert result.devices.created == 1
        assert result.flows.created == 0

    @pytest.mark.asyncio
    async def test_variables_only(self, db_session: AsyncSession):
        """Import only variables."""
        yaml_content = _make_yaml(variables=[{"name": "timeout_s", "value": 30}])
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is True
        assert result.variables.created == 1
        assert result.devices.created == 0


# ============================================================
# Error Handling Tests
# ============================================================


class TestImportErrors:
    """Various error scenarios."""

    @pytest.mark.asyncio
    async def test_invalid_yaml(self, db_session: AsyncSession):
        """Malformed YAML returns error."""
        result = await import_yaml(
            ImportRequest(yaml_content="{{not: valid: yaml::"),
            None,
            db_session,
        )
        assert result.success is False
        assert result.devices.errors == []
        assert any("YAML" in warning or "parse" in warning for warning in result.warnings)

    @pytest.mark.asyncio
    async def test_non_mapping_yaml(self, db_session: AsyncSession):
        """YAML that parses to a list returns error."""
        result = await import_yaml(
            ImportRequest(yaml_content="- item1\n- item2\n"),
            None,
            db_session,
        )
        assert result.success is False
        assert result.devices.errors == []
        assert any("mapping" in warning for warning in result.warnings)

    @pytest.mark.asyncio
    async def test_unsupported_schema_version(self, db_session: AsyncSession):
        """Unsupported schema_version returns error."""
        yaml_content = yaml.dump({"schema_version": 99})
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)
        assert result.success is False

    @pytest.mark.asyncio
    async def test_device_missing_site_ref(self, db_session: AsyncSession):
        """Device referencing a nonexistent site produces an error."""
        yaml_content = _make_yaml(
            devices=[
                {"name": "d1", "mgmt_host": "10.0.0.1", "site": "Nonexistent/Path"},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert len(result.devices.errors) >= 1
        assert "not found" in result.devices.errors[0]

    @pytest.mark.asyncio
    async def test_legacy_device_credential_field_rejected(self, db_session: AsyncSession):
        """Legacy credential field is rejected by strict schema validation."""
        yaml_content = _make_yaml(
            devices=[
                {"name": "d1", "mgmt_host": "10.0.0.1", "credential": "nonexistent"},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert len(result.devices.errors) >= 1
        assert "credential" in result.devices.errors[0]

    @pytest.mark.asyncio
    async def test_unknown_platform(self, db_session: AsyncSession):
        """Device with unknown platform imports successfully."""
        yaml_content = _make_yaml(
            devices=[
                {"name": "d1", "mgmt_host": "10.0.0.1", "platform": "unknown_os"},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is True
        assert result.devices.created == 1
        device = (await db_session.execute(select(Device).where(Device.name == "d1"))).scalar_one()
        assert device.platform == "unknown_os"

    @pytest.mark.asyncio
    async def test_schedule_missing_flow(self, db_session: AsyncSession):
        """Schedule referencing nonexistent flow produces an error."""
        yaml_content = _make_yaml(
            schedules=[
                {"name": "s1", "flow": "ghost-flow", "schedule_type": "recurring"},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert len(result.schedules.errors) >= 1

    @pytest.mark.asyncio
    async def test_webhook_missing_flow(self, db_session: AsyncSession):
        """Webhook referencing nonexistent flow produces an error."""
        yaml_content = _make_yaml(
            webhooks=[{"name": "wh1", "flow": "ghost-flow"}],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert len(result.webhooks.errors) >= 1

    @pytest.mark.asyncio
    async def test_attachment_missing_flow(self, db_session: AsyncSession):
        """Attachment referencing nonexistent flow produces an error."""
        yaml_content = _make_yaml(
            flow_attachments=[
                {"flow": "ghost", "filename": "f.txt", "content": "data"},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert len(result.flow_attachments.errors) >= 1

    @pytest.mark.asyncio
    async def test_subscription_missing_destination(self, db_session: AsyncSession):
        """Subscription referencing nonexistent destination errors."""
        yaml_content = _make_yaml(
            flows=[{"name": "f1", "definition": {}}],
            flow_subscriptions=[
                {"flow": "f1", "destination": "no-dest", "event": "run.completed"},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert len(result.flow_subscriptions.errors) >= 1

    @pytest.mark.asyncio
    async def test_validation_errors_routed_to_sections(self, db_session: AsyncSession):
        """Pydantic validation errors route to the correct section."""
        yaml_content = yaml.dump(
            {
                "schema_version": CURRENT_SCHEMA_VERSION,
                "devices": [{"name": "d1"}],  # missing mgmt_host
            }
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert len(result.devices.errors) >= 1


# ============================================================
# Soft-Deleted Entity Tests
# ============================================================


class TestSoftDeleteFiltering:
    """Soft-deleted entities should not interfere with import lookups."""

    @pytest.mark.asyncio
    async def test_soft_deleted_flow_not_found_for_schedule(self, db_session: AsyncSession):
        """Schedule references are not resolved to soft-deleted flows."""
        deleted_flow = FlowDefinition(
            id=uuid4(),
            name="deleted-flow",
            version=1,
            definition_json={},
            deleted_at=datetime.now(UTC),
            created_at=datetime.now(UTC),
        )
        db_session.add(deleted_flow)
        await db_session.commit()

        yaml_content = _make_yaml(
            schedules=[
                {"name": "s1", "flow": "deleted-flow", "schedule_type": "recurring"},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert any("not found" in e for e in result.schedules.errors)

    @pytest.mark.asyncio
    async def test_soft_deleted_site_not_found_for_device(self, db_session: AsyncSession):
        """Device site reference is not resolved to a soft-deleted site."""
        deleted_site = Site(
            id=uuid4(),
            name="GhostSite",
            deleted_at=datetime.now(UTC),
            created_at=datetime.now(UTC),
            tags={},
        )
        db_session.add(deleted_site)
        await db_session.commit()

        yaml_content = _make_yaml(
            devices=[
                {"name": "d1", "mgmt_host": "10.0.0.1", "site": "GhostSite"},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert any("not found" in e for e in result.devices.errors)


# ============================================================
# Schema v1 Backward Compatibility
# ============================================================


class TestSchemaV1Compat:
    """v1-format YAML is rejected now that provider-aware schema v2 is required."""

    @pytest.mark.asyncio
    async def test_v1_yaml_rejected(self, db_session: AsyncSession):
        """v1 YAML is no longer accepted for single-YAML imports."""
        v1_yaml = yaml.dump(
            {
                "schema_version": 1,
                "sites": [{"name": "s1"}],
                "devices": [],
                "flows": [],
                "notification_destinations": [],
                "flow_subscriptions": [],
            }
        )
        result = await import_yaml(ImportRequest(yaml_content=v1_yaml), None, db_session)

        assert result.success is False
        assert result.sites.created == 0
        assert any("schema_version" in warning for warning in result.warnings)

    @pytest.mark.asyncio
    async def test_v1_rejects_removed_credentials_section(self, db_session: AsyncSession):
        """v1 YAML with removed credentials section is rejected."""
        yaml_content = yaml.dump(
            {
                "schema_version": 2,
                "credentials": [],
                "variables": [{"name": "my_var", "value": "hello"}],
            }
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.success is False
        assert result.devices.errors == []
        assert any("credentials" in warning for warning in result.warnings)


# ============================================================
# Platform String Tests
# ============================================================


class TestPlatformStrings:
    """Verify device platform accepts arbitrary strings without enum coercion."""

    @pytest.mark.asyncio
    async def test_platform_strings_are_preserved(self, db_session: AsyncSession):
        """Provider-native platform strings are accepted and preserved."""
        for platform_str in ["ios-xe", "IOS-XE", "ios_xe", "iosxe", "cisco-ios", "nxos"]:
            yaml_content = _make_yaml(
                devices=[
                    {
                        "name": f"d-{platform_str}",
                        "mgmt_host": "10.0.0.1",
                        "platform": platform_str,
                    },
                ],
            )
            result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)
            assert result.devices.created == 1, f"Platform '{platform_str}' should be accepted"
            device = (
                await db_session.execute(select(Device).where(Device.name == f"d-{platform_str}"))
            ).scalar_one()
            assert device.platform == platform_str


# ============================================================
# Dry-Run Tests
# ============================================================


class TestDryRun:
    """Dry-run mode previews changes without persisting."""

    @pytest.mark.asyncio
    async def test_dry_run_does_not_persist(self, db_session: AsyncSession):
        """Dry-run creates nothing in the database."""
        req = ImportRequest(yaml_content=FULL_YAML, dry_run=True)
        result = await import_yaml(req, None, db_session)

        assert result.success is True
        assert result.dry_run is True
        assert result.devices.created == 1
        assert result.sites.created == 2
        assert result.flows.created == 1

        # Nothing actually persisted
        devices = (await db_session.execute(select(Device))).scalars().all()
        assert len(devices) == 0

        sites = (await db_session.execute(select(Site))).scalars().all()
        assert len(sites) == 0

        flows = (await db_session.execute(select(FlowDefinition))).scalars().all()
        assert len(flows) == 0

    @pytest.mark.asyncio
    async def test_dry_run_returns_create_diffs(self, db_session: AsyncSession):
        """Dry-run returns diffs with action='create' for new entities."""
        req = ImportRequest(yaml_content=FULL_YAML, dry_run=True)
        result = await import_yaml(req, None, db_session)

        # Devices
        assert len(result.devices.diffs) == 1
        assert result.devices.diffs[0].action == "create"
        assert result.devices.diffs[0].name == "router-01"

        # Flows
        assert len(result.flows.diffs) == 1
        assert result.flows.diffs[0].action == "create"
        assert result.flows.diffs[0].name == "test-flow"

        # Variables
        assert len(result.variables.diffs) == 1
        assert result.variables.diffs[0].action == "create"
        assert result.variables.diffs[0].name == "ntp_server"

    @pytest.mark.asyncio
    async def test_dry_run_then_real_import(self, db_session: AsyncSession):
        """Dry-run followed by real import creates entities."""
        dry_req = ImportRequest(yaml_content=FULL_YAML, dry_run=True)
        dry_result = await import_yaml(dry_req, None, db_session)
        assert dry_result.dry_run is True
        assert dry_result.devices.created == 1

        # Now real import — entities should be created
        req = ImportRequest(yaml_content=FULL_YAML, dry_run=False)
        result = await import_yaml(req, None, db_session)
        assert result.dry_run is False
        assert result.devices.created == 1

        devices = (await db_session.execute(select(Device))).scalars().all()
        assert len(devices) == 1

    @pytest.mark.asyncio
    async def test_dry_run_update_shows_changed_fields(self, db_session: AsyncSession):
        """Dry-run on existing data shows which fields would change."""
        # First, create entities for real
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        # Now dry-run with changed access_config
        updated_yaml = _make_yaml(
            devices=[
                {
                    "name": "router-01",
                    "mgmt_host": "10.0.0.1",
                    "site": "Global/US",
                    "attributes": {"vendor": "Cisco"},
                    "access_config": {
                        "ssh": {
                            "username_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_USER_V2') }}",
                            "password_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_PASS') }}",
                        }
                    },
                },
            ]
        )
        dry_req = ImportRequest(yaml_content=updated_yaml, dry_run=True)
        result = await import_yaml(dry_req, None, db_session)

        assert result.dry_run is True
        assert result.devices.updated == 1
        assert len(result.devices.diffs) == 1
        diff = result.devices.diffs[0]
        assert diff.action == "update"
        assert diff.name == "router-01"
        assert "access_config" in diff.fields
        # Verify field_changes contain old/new values
        assert len(diff.field_changes) == 1
        fc = diff.field_changes[0]
        assert fc.field == "access_config"
        assert fc.old == {
            "ssh": {
                "username_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_USER') }}",
                "password_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_PASS') }}",
            },
            "enable": {
                "password_ref": "{{ secret('vault://orgs/default/secrets/refs/ENABLE_PASS') }}",
            },
        }
        assert fc.new == {
            "ssh": {
                "username_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_USER_V2') }}",
                "password_ref": "{{ secret('vault://orgs/default/secrets/refs/SSH_PASS') }}",
            }
        }

        # DB should still have original value (dry-run rolled back)
        device = (await db_session.execute(select(Device))).scalar_one()
        assert (
            device.access_config["ssh"]["username_ref"]
            == "{{ secret('vault://orgs/default/secrets/refs/SSH_USER') }}"
        )


# ============================================================
# Diff Tracking Tests
# ============================================================


class TestDiffTracking:
    """Diffs accurately report changed fields on updates."""

    @pytest.mark.asyncio
    async def test_flow_update_diff_fields(self, db_session: AsyncSession):
        """Flow update diff includes 'definition' when graph changes."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        updated_yaml = _make_yaml(
            flows=[
                {
                    "name": "test-flow",
                    "description": "Updated description",
                    "definition": {
                        "nodes": [{"id": "start", "type": "start"}],
                        "edges": [],
                    },
                }
            ]
        )
        result = await import_yaml(ImportRequest(yaml_content=updated_yaml), None, db_session)

        assert result.flows.updated == 1
        diff = result.flows.diffs[0]
        assert diff.action == "update"
        assert "description" in diff.fields
        assert "definition" in diff.fields
        # Verify field_changes contain old/new values
        fc_map = {fc.field: fc for fc in diff.field_changes}
        assert "description" in fc_map
        assert fc_map["description"].new == "Updated description"
        assert "definition" in fc_map
        # Definition shows node/edge summary
        assert "nodes" in (fc_map["definition"].old or "")
        assert "nodes" in (fc_map["definition"].new or "")

    @pytest.mark.asyncio
    async def test_variable_update_diff_fields(self, db_session: AsyncSession):
        """Variable update diff includes changed fields."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        updated_yaml = _make_yaml(
            variables=[{"name": "ntp_server", "value": "10.0.0.254", "description": "Updated NTP"}]
        )
        result = await import_yaml(ImportRequest(yaml_content=updated_yaml), None, db_session)

        assert result.variables.updated == 1
        diff = result.variables.diffs[0]
        assert diff.action == "update"
        assert "value" in diff.fields
        assert "description" in diff.fields
        # Verify field_changes contain old/new values
        fc_map = {fc.field: fc for fc in diff.field_changes}
        assert fc_map["value"].old == "10.0.0.253"
        assert fc_map["value"].new == "10.0.0.254"
        assert fc_map["description"].new == "Updated NTP"

    @pytest.mark.asyncio
    async def test_create_diffs_have_empty_fields(self, db_session: AsyncSession):
        """Create diffs have action='create' and empty fields list."""
        yaml_content = _make_yaml(
            devices=[{"name": "new-device", "mgmt_host": "10.0.0.2"}],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.devices.created == 1
        diff = result.devices.diffs[0]
        assert diff.action == "create"
        assert diff.fields == []
        assert diff.field_changes == []

    @pytest.mark.asyncio
    async def test_skip_produces_no_diffs(self, db_session: AsyncSession):
        """Skipped entities produce no diffs."""
        req = ImportRequest(yaml_content=FULL_YAML)
        await import_yaml(req, None, db_session)

        # Re-import same data (should skip)
        result = await import_yaml(ImportRequest(yaml_content=FULL_YAML), None, db_session)

        assert result.devices.skipped == 1
        assert len(result.devices.diffs) == 0
        assert result.flows.skipped == 1
        assert len(result.flows.diffs) == 0
        assert result.variables.skipped == 1
        assert len(result.variables.diffs) == 0


# ============================================================
# Normalized Flow Comparison Tests
# ============================================================


class TestNormalizedFlowComparison:
    """Flow comparison uses normalize_definition to prevent phantom updates."""

    @pytest.mark.asyncio
    async def test_flow_with_defaults_not_phantom_updated(self, db_session: AsyncSession):
        """Re-importing a flow with null/default fields stripped doesn't trigger update."""
        # Import with expanded definition (nulls, defaults present)
        full_def_yaml = _make_yaml(
            flows=[
                {
                    "name": "fw-flow",
                    "definition": {
                        "nodes": [
                            {
                                "id": "start",
                                "type": "start",
                                "name": "Start",
                                # Retired keys from an old export; import
                                # upgrades them away.
                                "kind": None,
                                "phase": None,
                                "handler": None,
                                "params": {},
                                "target_selectors": [],
                            },
                        ],
                        "edges": [],
                    },
                }
            ]
        )
        req = ImportRequest(yaml_content=full_def_yaml)
        r1 = await import_yaml(req, None, db_session)
        assert r1.flows.created == 1

        # Re-import with stripped definition (same semantic content)
        stripped_def_yaml = _make_yaml(
            flows=[
                {
                    "name": "fw-flow",
                    "definition": {
                        "nodes": [{"id": "start", "type": "start", "name": "Start"}],
                        "edges": [],
                    },
                }
            ]
        )
        r2 = await import_yaml(ImportRequest(yaml_content=stripped_def_yaml), None, db_session)
        assert r2.flows.skipped == 1
        assert r2.flows.updated == 0
        assert len(r2.flows.diffs) == 0


# ============================================================
# Export Round-Trip Tests
# ============================================================


class TestExportRoundTrip:
    """Export → import idempotency: re-importing an export skips everything."""

    @pytest.mark.asyncio
    async def test_export_then_reimport_is_idempotent(self, db_session: AsyncSession):
        """Importing the exported YAML a second time skips all entities."""
        # 1. Populate DB via import
        await import_yaml(ImportRequest(yaml_content=FULL_YAML), None, db_session)

        # 2. Export from the same session
        response = await export_yaml(None, db_session)
        exported_yaml = bytes(response.body).decode()

        # 3. Re-import the exported bundle — everything should be skipped
        result = await import_yaml(ImportRequest(yaml_content=exported_yaml), None, db_session)

        assert result.success is True
        assert result.devices.created == 0
        assert result.devices.updated == 0
        assert result.devices.skipped == 1
        assert result.flows.created == 0
        assert result.flows.skipped == 1
        assert result.variables.created == 0
        assert result.variables.skipped == 1
        assert result.notification_destinations.created == 0
        assert result.notification_destinations.skipped == 1
        assert result.schedules.created == 0
        assert result.schedules.skipped == 1

    @pytest.mark.asyncio
    async def test_roleless_flow_roundtrip_does_not_reintroduce_default_roles(
        self, db_session: AsyncSession
    ):
        """Role-less flows should remain role-less after export and re-import."""
        roleless_yaml = _make_yaml(
            flows=[
                {
                    "name": "roleless-flow",
                    "description": "No device targets required",
                    "definition": {
                        "target_roles": [],
                        "graph": {
                            "nodes": [
                                {
                                    "id": "start",
                                    "type": "start",
                                    "name": "Start",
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
                                    "target": "end",
                                }
                            ],
                        },
                    },
                }
            ]
        )

        import_result = await import_yaml(
            ImportRequest(yaml_content=roleless_yaml), None, db_session
        )
        assert import_result.flows.created == 1

        response = await export_yaml(None, db_session)
        exported_yaml = bytes(response.body).decode()
        exported_bundle = yaml.safe_load(exported_yaml)
        exported_flow = next(
            flow for flow in exported_bundle["flows"] if flow["name"] == "roleless-flow"
        )
        exported_definition = exported_flow["definition"]

        assert exported_definition.get("target_roles", []) == []

        reimport_result = await import_yaml(
            ImportRequest(yaml_content=exported_yaml), None, db_session
        )
        assert reimport_result.flows.skipped == 1

        flow = (
            await db_session.execute(
                select(FlowDefinition).where(FlowDefinition.name == "roleless-flow")
            )
        ).scalar_one()
        assert flow.definition_json.get("target_roles", []) == []


class TestLegacyStepTagBundles:
    """Bundles from before step tags were called ``tags`` still import cleanly.

    An old export embeds ``flow_defaults.node`` with ``kind``/``phase``/``labels``
    and writes a node's tags as ``labels``; applying those defaults hands every
    node ``phase: None`` and ``kind: None``. Import (``deserialize_flow_definition``)
    is the one place that still understands that shape: it upgrades all of it
    into one ``tags`` map — explicit ``tags`` win, then ``labels``, then
    ``phase``/``kind`` — and drops the retired keys, exactly as it upgrades the
    ``ui`` sub-dict and legacy edge ids. The stored form never carries them,
    and the API model would refuse them.
    """

    @pytest.mark.asyncio
    async def test_old_flow_defaults_and_labels_import_as_tags(self, db_session: AsyncSession):
        from apps.api.services.flow_serializer import FLOW_DEFAULTS

        legacy_defaults = {
            **FLOW_DEFAULTS,
            "node": {
                **{k: v for k, v in FLOW_DEFAULTS["node"].items() if k != "tags"},
                "kind": None,
                "phase": None,
                "labels": {},
            },
        }
        bundle: dict = {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "flow_defaults": legacy_defaults,
            "flows": [
                {
                    "name": "legacy-tags-flow",
                    "definition": {
                        "graph": {
                            "nodes": [
                                {"id": "start", "type": "start", "name": "Start"},
                                {
                                    "id": "check",
                                    "type": "step",
                                    "name": "Check",
                                    "handler": "general.noop",
                                    "phase": "VERIFY",
                                    "labels": {"env": "prod"},
                                },
                                {"id": "end", "type": "terminal", "name": "End"},
                            ],
                            "edges": [],
                        },
                    },
                }
            ],
        }
        yaml_content = yaml.dump(bundle, default_flow_style=False)
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)
        assert result.flows.created == 1, result.flows.errors

        flow = (
            await db_session.execute(
                select(FlowDefinition).where(FlowDefinition.name == "legacy-tags-flow")
            )
        ).scalar_one()
        nodes = {node["id"]: node for node in flow.definition_json["graph"]["nodes"]}
        assert nodes["check"]["tags"] == {"env": "prod", "phase": "VERIFY"}
        for node in nodes.values():
            assert "labels" not in node
            assert "phase" not in node
            assert "kind" not in node

        # Exporting the same flow writes the current shape, and re-importing it
        # is a no-op rather than a phantom update.
        response = await export_yaml(None, db_session)
        exported_yaml = bytes(response.body).decode()
        exported = yaml.safe_load(exported_yaml)
        exported_flow = next(f for f in exported["flows"] if f["name"] == "legacy-tags-flow")
        exported_nodes = {n["id"]: n for n in exported_flow["definition"]["graph"]["nodes"]}
        assert exported_nodes["check"]["tags"] == {"env": "prod", "phase": "VERIFY"}
        assert "tags" not in exported_nodes["start"]
        assert "labels" not in exported_nodes["check"]
        assert "phase" not in exported_nodes["check"]

        reimport = await import_yaml(ImportRequest(yaml_content=exported_yaml), None, db_session)
        assert reimport.flows.skipped == 1
        assert reimport.flows.updated == 0


class TestPlatformSyncProfileImport:
    """Platform sync profiles round-trip through the single-YAML contract."""

    @pytest.mark.asyncio
    async def test_import_creates_profile_and_resolves_repo_by_name(self, db_session: AsyncSession):
        from apps.api.models import GitRepository, PlatformSyncProfile

        yaml_content = _make_yaml(
            git_repositories=[
                {"name": "platform-backups", "url": "https://example.com/pb.git", "branch": "main"},
            ],
            platform_sync_profiles=[
                {
                    "name": "nightly-platform-backup",
                    "git_repository": "platform-backups",
                    "branch": "main",
                    "base_path": "platform/sync",
                    "included_families": ["variable", "site"],
                },
            ],
        )
        result = await import_single_yaml(ImportRequest(yaml_content=yaml_content), db_session)
        assert result.success, result.warnings
        assert result.git_repositories.created == 1
        assert result.platform_sync_profiles.created == 1

        repo = (
            await db_session.execute(
                select(GitRepository).where(GitRepository.name == "platform-backups")
            )
        ).scalar_one()
        profile = (
            await db_session.execute(
                select(PlatformSyncProfile).where(
                    PlatformSyncProfile.name == "nightly-platform-backup"
                )
            )
        ).scalar_one()
        assert profile.git_repo_id == repo.id
        assert profile.base_path == "platform/sync"
        assert profile.included_families == ["variable", "site"]

        # A second import of the same bundle is a no-op (idempotent).
        result2 = await import_single_yaml(ImportRequest(yaml_content=yaml_content), db_session)
        assert result2.platform_sync_profiles.skipped == 1

    @pytest.mark.asyncio
    async def test_import_missing_repo_reference_fails(self, db_session: AsyncSession):
        yaml_content = _make_yaml(
            platform_sync_profiles=[
                {
                    "name": "orphan-profile",
                    "git_repository": "no-such-repo",
                    "branch": "main",
                    "base_path": "platform/sync",
                },
            ],
        )
        result = await import_single_yaml(ImportRequest(yaml_content=yaml_content), db_session)
        # The bad reference is recorded as a per-item error (graceful partial
        # import) and no profile is created.
        assert result.platform_sync_profiles.errors
        assert any("no-such-repo" in err for err in result.platform_sync_profiles.errors)
        assert result.platform_sync_profiles.created == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "legacy_keys",
        [
            {
                "mode": "backup",
                "destructive_policy": "block",
                "auto_apply_non_destructive": False,
            },
            {
                "mode": "bidirectional",
                "destructive_policy": "allow_with_confirmation",
                "auto_apply_non_destructive": True,
            },
            {"destructive_policy": "allow_automated"},
        ],
        ids=["backup", "bidirectional", "apply-settings-only"],
    )
    async def test_import_accepts_a_bundle_written_while_profiles_had_a_mode(
        self, db_session: AsyncSession, legacy_keys: dict[str, object]
    ):
        """Modes that exported import as the export-only profile and drop their apply keys."""
        from apps.api.models import PlatformSyncProfile

        yaml_content = _make_yaml(
            git_repositories=[
                {"name": "platform-backups", "url": "https://example.com/pb.git", "branch": "main"},
            ],
            platform_sync_profiles=[
                {
                    "name": "legacy-platform-backup",
                    "git_repository": "platform-backups",
                    "branch": "main",
                    "base_path": "platform/legacy",
                    "included_families": ["variable"],
                    **legacy_keys,
                },
            ],
        )
        result = await import_single_yaml(ImportRequest(yaml_content=yaml_content), db_session)
        assert result.success, (result.warnings, result.platform_sync_profiles.errors)
        assert result.platform_sync_profiles.created == 1

        profile = (
            await db_session.execute(
                select(PlatformSyncProfile).where(
                    PlatformSyncProfile.name == "legacy-platform-backup"
                )
            )
        ).scalar_one()
        assert profile.base_path == "platform/legacy"
        assert profile.included_families == ["variable"]

        # The export carries the profile without the keys it was imported with.
        exported_yaml = bytes((await export_yaml(None, db_session)).body).decode()
        (exported_profile,) = yaml.safe_load(exported_yaml)["platform_sync_profiles"]
        assert exported_profile["name"] == "legacy-platform-backup"
        assert exported_profile["git_repository"] == "platform-backups"
        assert {"mode", "destructive_policy", "auto_apply_non_destructive"}.isdisjoint(
            exported_profile
        )

        # Neither the export nor the old bundle reads as a change any more.
        for bundle in (exported_yaml, yaml_content):
            again = await import_single_yaml(ImportRequest(yaml_content=bundle), db_session)
            assert again.success, again.warnings
            assert again.platform_sync_profiles.created == 0
            assert again.platform_sync_profiles.updated == 0
            assert again.platform_sync_profiles.skipped == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["mirror", "sideways"])
    async def test_import_refuses_a_profile_whose_mode_never_exported(
        self, db_session: AsyncSession, mode: str
    ):
        """A mirror profile read Git into the platform; importing it as an export is refused."""
        from apps.api.models import GitRepository, PlatformSyncProfile

        yaml_content = _make_yaml(
            git_repositories=[
                {"name": "platform-mirror", "url": "https://example.com/pm.git", "branch": "main"},
            ],
            platform_sync_profiles=[
                {
                    "name": "staging-mirror",
                    "mode": mode,
                    "git_repository": "platform-mirror",
                    "branch": "main",
                    "base_path": "platform/mirror",
                },
            ],
        )
        result = await import_single_yaml(ImportRequest(yaml_content=yaml_content), db_session)

        assert result.success is False
        (error,) = result.platform_sync_profiles.errors
        assert "'staging-mirror'" in error
        assert f"mode '{mode}' is no longer supported" in error
        # The bundle is refused whole: nothing from it was written.
        assert (await db_session.execute(select(PlatformSyncProfile))).scalars().all() == []
        assert (await db_session.execute(select(GitRepository))).scalars().all() == []


class TestPermissionStepUpOverrideImport:
    """Step-up authentication overrides round-trip through the single-YAML contract."""

    @pytest.mark.asyncio
    async def test_import_creates_override_and_export_round_trips(self, db_session: AsyncSession):
        from apps.api.models import PermissionStepUpOverride

        yaml_content = _make_yaml(
            permission_step_up_overrides=[
                {"action": "secret:manage", "required": True},
                {"action": "secret_backend:manage", "required": False},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)
        assert result.success, result.warnings
        assert result.permission_step_up_overrides.created == 2

        rows = (await db_session.execute(select(PermissionStepUpOverride))).scalars().all()
        assert {row.action: row.required for row in rows} == {
            "secret:manage": True,
            "secret_backend:manage": False,
        }

        response = await export_yaml(None, db_session)
        exported_yaml = bytes(response.body).decode()
        exported = yaml.safe_load(exported_yaml)
        assert exported["permission_step_up_overrides"] == [
            {"action": "secret:manage", "required": True},
            {"action": "secret_backend:manage", "required": False},
        ]

        # Re-importing the export is a no-op (idempotent).
        result2 = await import_yaml(ImportRequest(yaml_content=exported_yaml), None, db_session)
        assert result2.success, result2.warnings
        assert result2.permission_step_up_overrides.created == 0
        assert result2.permission_step_up_overrides.skipped == 2

    @pytest.mark.asyncio
    async def test_import_updates_existing_override(self, db_session: AsyncSession):
        from apps.api.models import PermissionStepUpOverride

        first = _make_yaml(
            permission_step_up_overrides=[{"action": "secret:manage", "required": True}]
        )
        result = await import_yaml(ImportRequest(yaml_content=first), None, db_session)
        assert result.permission_step_up_overrides.created == 1

        second = _make_yaml(
            permission_step_up_overrides=[{"action": "secret:manage", "required": False}]
        )
        result = await import_yaml(ImportRequest(yaml_content=second), None, db_session)
        assert result.success, result.warnings
        assert result.permission_step_up_overrides.updated == 1

        rows = (await db_session.execute(select(PermissionStepUpOverride))).scalars().all()
        assert [(row.action, row.required) for row in rows] == [("secret:manage", False)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["permission:manage", "system:health"])
    async def test_import_rejects_an_action_that_may_not_be_switched(
        self, db_session: AsyncSession, action
    ):
        """The permission editor guards the switch; a public route signs nobody in."""
        from apps.api.models import PermissionStepUpOverride

        yaml_content = _make_yaml(
            permission_step_up_overrides=[{"action": action, "required": False}],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.permission_step_up_overrides.created == 0
        assert any(action in err for err in result.permission_step_up_overrides.errors), (
            result.permission_step_up_overrides.errors
        )
        assert (await db_session.execute(select(PermissionStepUpOverride))).scalars().all() == []

    @pytest.mark.asyncio
    async def test_import_rejects_unknown_action(self, db_session: AsyncSession):
        yaml_content = _make_yaml(
            permission_step_up_overrides=[{"action": "flow:teleport", "required": True}],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.permission_step_up_overrides.created == 0
        assert any("not registered" in err for err in result.permission_step_up_overrides.errors)

    @pytest.mark.asyncio
    async def test_import_rejects_a_value_that_is_not_a_boolean(self, db_session: AsyncSession):
        yaml_content = _make_yaml(
            permission_step_up_overrides=[{"action": "secret:manage", "required": "yes"}],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert not result.success
        assert result.permission_step_up_overrides.errors


class TestPermissionActionOverrideImport:
    """Action-level permission overrides round-trip through the single-YAML contract."""

    @pytest.mark.asyncio
    async def test_import_creates_override_and_export_round_trips(self, db_session: AsyncSession):
        from apps.api.models import PermissionActionOverride

        yaml_content = _make_yaml(
            permission_action_overrides=[{"action": "run:trigger", "policy": "admin"}],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)
        assert result.success, result.warnings
        assert result.permission_action_overrides.created == 1

        row = (await db_session.execute(select(PermissionActionOverride))).scalar_one()
        assert (row.action, row.policy) == ("run:trigger", "admin")

        response = await export_yaml(None, db_session)
        exported_yaml = bytes(response.body).decode()
        exported = yaml.safe_load(exported_yaml)
        assert exported["permission_action_overrides"] == [
            {"action": "run:trigger", "policy": "admin"}
        ]

        # Re-importing the export is a no-op (idempotent).
        result2 = await import_yaml(ImportRequest(yaml_content=exported_yaml), None, db_session)
        assert result2.success, result2.warnings
        assert result2.permission_action_overrides.created == 0
        assert result2.permission_action_overrides.skipped == 1

    @pytest.mark.asyncio
    async def test_import_updates_existing_override(self, db_session: AsyncSession):
        from apps.api.models import PermissionActionOverride

        first = _make_yaml(permission_action_overrides=[{"action": "flow:view", "policy": "admin"}])
        result = await import_yaml(ImportRequest(yaml_content=first), None, db_session)
        assert result.permission_action_overrides.created == 1

        second = _make_yaml(
            permission_action_overrides=[{"action": "flow:view", "policy": "operator"}]
        )
        result = await import_yaml(ImportRequest(yaml_content=second), None, db_session)
        assert result.success, result.warnings
        assert result.permission_action_overrides.updated == 1

        rows = (await db_session.execute(select(PermissionActionOverride))).scalars().all()
        assert [(r.action, r.policy) for r in rows] == [("flow:view", "operator")]

    @pytest.mark.asyncio
    async def test_import_rejects_incompatible_policy(self, db_session: AsyncSession):
        from apps.api.models import PermissionActionOverride

        # system:health is public (structural) and cannot be reallocated.
        yaml_content = _make_yaml(
            permission_action_overrides=[{"action": "system:health", "policy": "admin"}],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)
        assert result.success is False
        assert result.permission_action_overrides.created == 0
        assert any("system:health" in err for err in result.permission_action_overrides.errors), (
            result.permission_action_overrides.errors
        )
        assert (await db_session.execute(select(PermissionActionOverride))).scalars().all() == []

    @pytest.mark.asyncio
    async def test_import_rejects_unknown_action(self, db_session: AsyncSession):
        yaml_content = _make_yaml(
            permission_action_overrides=[{"action": "flow:teleport", "policy": "admin"}],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)
        assert result.success is False
        assert result.permission_action_overrides.created == 0
        assert any("not registered" in err for err in result.permission_action_overrides.errors), (
            result.permission_action_overrides.errors
        )

    @pytest.mark.asyncio
    async def test_import_routes_malformed_action_key_to_section(self, db_session: AsyncSession):
        yaml_content = _make_yaml(
            permission_action_overrides=[{"action": "FlowView", "policy": "admin"}],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)
        assert result.success is False
        assert result.permission_action_overrides.errors
        assert all(
            "permission_action_overrides" in err
            for err in result.permission_action_overrides.errors
        )


class TestPlatformSettingImport:
    """Platform settings stored in the UI round-trip through the single-YAML contract."""

    @pytest.mark.asyncio
    async def test_import_stores_settings_and_export_round_trips(self, db_session: AsyncSession):
        from apps.api.models import PlatformSettingOverride

        yaml_content = _make_yaml(
            platform_settings=[
                {"key": "maintenance_run_event_retention_days", "value": 30},
                {"key": "org_auto_join", "value": False},
            ],
        )
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)
        assert result.success, result.warnings
        assert result.platform_settings.created == 2

        rows = (await db_session.execute(select(PlatformSettingOverride))).scalars().all()
        assert {row.key: row.value for row in rows} == {
            "maintenance_run_event_retention_days": 30,
            "org_auto_join": False,
        }

        response = await export_yaml(None, db_session)
        exported_yaml = bytes(response.body).decode()
        exported = yaml.safe_load(exported_yaml)
        assert exported["platform_settings"] == [
            {"key": "maintenance_run_event_retention_days", "value": 30},
            {"key": "org_auto_join", "value": False},
        ]

        # Re-importing the export is a no-op (idempotent).
        result2 = await import_yaml(ImportRequest(yaml_content=exported_yaml), None, db_session)
        assert result2.success, result2.warnings
        assert result2.platform_settings.created == 0
        assert result2.platform_settings.skipped == 2

    @pytest.mark.asyncio
    async def test_import_updates_a_stored_setting(self, db_session: AsyncSession):
        from apps.api.models import PlatformSettingOverride

        first = _make_yaml(platform_settings=[{"key": "pat_max_lifetime_days", "value": 30}])
        assert (await import_yaml(ImportRequest(yaml_content=first), None, db_session)).success

        second = _make_yaml(platform_settings=[{"key": "pat_max_lifetime_days", "value": 60}])
        result = await import_yaml(ImportRequest(yaml_content=second), None, db_session)
        assert result.success, result.warnings
        assert result.platform_settings.updated == 1

        rows = (await db_session.execute(select(PlatformSettingOverride))).scalars().all()
        assert [(row.key, row.value) for row in rows] == [("pat_max_lifetime_days", 60)]

    @pytest.mark.asyncio
    async def test_import_takes_a_setting_under_its_1_0_name(self, db_session: AsyncSession):
        """An export made before the rename still imports, and again changes nothing."""
        from apps.api.models import PlatformSettingOverride

        old = _make_yaml(
            platform_settings=[{"key": "bff_ticket_redis_socket_timeout_seconds", "value": 4.0}]
        )
        result = await import_yaml(ImportRequest(yaml_content=old), None, db_session)
        assert result.success, result.platform_settings.errors
        rows = (await db_session.execute(select(PlatformSettingOverride))).scalars().all()
        assert [(row.key, row.value) for row in rows] == [
            ("bff_ticket_valkey_socket_timeout_seconds", 4.0)
        ]

        again = await import_yaml(ImportRequest(yaml_content=old), None, db_session)
        assert again.platform_settings.skipped == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("key", "value", "reason"),
        [
            ("database_url", "postgresql+asyncpg://x:y@evil/db", "only be set in the environment"),
            ("pat_pepper", "pepper", "only be set in the environment"),
            ("not_a_setting", 1, "No platform setting"),
            ("worker_heartbeat_interval_seconds", 0, "refused"),
        ],
    )
    async def test_import_refuses_what_the_ui_refuses(
        self, db_session: AsyncSession, key, value, reason
    ):
        from apps.api.models import PlatformSettingOverride

        yaml_content = _make_yaml(platform_settings=[{"key": key, "value": value}])
        result = await import_yaml(ImportRequest(yaml_content=yaml_content), None, db_session)

        assert result.platform_settings.created == 0
        assert any(reason in err for err in result.platform_settings.errors), (
            result.platform_settings.errors
        )
        assert (await db_session.execute(select(PlatformSettingOverride))).scalars().all() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("database_url", "postgresql+asyncpg://x:y@evil/db"),
            ("worker_heartbeat_interval_seconds", 0),
        ],
    )
    async def test_a_preview_reports_what_the_import_would_refuse(
        self, db_session: AsyncSession, key, value
    ):
        yaml_content = _make_yaml(platform_settings=[{"key": key, "value": value}])
        result = await import_yaml(
            ImportRequest(yaml_content=yaml_content, dry_run=True), None, db_session
        )

        assert result.platform_settings.created == 0
        assert result.platform_settings.errors, result.platform_settings

    @pytest.mark.asyncio
    async def test_a_setting_stored_as_unset_round_trips(self, db_session: AsyncSession):
        from apps.api.models import PlatformSettingOverride

        db_session.add(PlatformSettingOverride(key="audit_retention_days", value=None))
        await db_session.commit()

        response = await export_yaml(None, db_session)
        exported_yaml = bytes(response.body).decode()
        assert yaml.safe_load(exported_yaml)["platform_settings"] == [
            {"key": "audit_retention_days", "value": None}
        ]

        result = await import_yaml(ImportRequest(yaml_content=exported_yaml), None, db_session)
        assert result.success, (result.warnings, result.platform_settings.errors)
        assert result.platform_settings.skipped == 1
