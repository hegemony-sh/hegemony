# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Copying flows, with what they use, from one organization to another.

The transfer builds an ordinary bundle for the target organization; these
tests check what the bundle holds and that importing it lands in the target
and leaves the source as it was.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
import yaml
from sqlalchemy import select

from apps.api.models import (
    Device,
    FlowDefinition,
    NotificationDestination,
    Schedule,
    Secret,
    Variable,
    WebhookEndpoint,
)
from apps.api.schemas_config_exchange import CURRENT_SCHEMA_VERSION, ImportRequest
from apps.api.services.config_exchange_transfer import (
    build_transfer_bundle,
    list_transfer_flows,
)
from apps.api.services.sync.operations.errors import InvalidPayloadError
from apps.api.services.sync.serialization.adapters.secret import SecretAdapter
from apps.api.services.sync.serialization.layouts.single_yaml import import_single_yaml
from apps.api.tenancy import DEFAULT_ORG_SLUG, current_org_id


def _step(node_id: str, handler: str, params: dict) -> dict:
    return {"id": node_id, "type": "step", "name": node_id, "handler": handler, "params": params}


def _flow(name: str, *steps: dict, form: dict | None = None) -> dict:
    definition: dict = {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                *steps,
                {"id": "end", "type": "terminal", "name": "End"},
            ],
            "edges": [],
        }
    }
    if form is not None:
        definition["form"] = form
    return {"name": name, "definition": definition}


SOURCE_BUNDLE = {
    "schema_version": CURRENT_SCHEMA_VERSION,
    "organization": DEFAULT_ORG_SLUG,
    "sites": [{"name": "Lab"}, {"name": "Rack", "parent": "Lab"}],
    "devices": [
        {"name": "sw-01", "mgmt_host": "10.0.0.1", "site": "Lab/Rack"},
        {"name": "sw-02", "mgmt_host": "10.0.0.2"},
    ],
    "variables": [
        {"name": "GREETING", "value": "hello {{ vars.NAME }}"},
        {"name": "NAME", "value": "world"},
        {"name": "UNUSED", "value": "x"},
    ],
    "notification_destinations": [
        {"name": "ops-email", "type": "email", "config_json": {"to": ["ops@example.com"]}},
        {"name": "other-email", "type": "email", "config_json": {"to": ["x@example.com"]}},
    ],
    "flows": [
        _flow(
            "parent",
            _step("call", "flow.run", {"flow_name": "child", "version": 1}),
            _step(
                "say",
                "general.noop",
                {
                    "text": "{{ vars.GREETING }}",
                    "token": "{{ secret('vault://orgs/default/api/token') }}",
                    "legacy": "{{ secret('vault://global/token') }}",
                },
            ),
            form={
                "nodes": [
                    {
                        "id": "sec1",
                        "kind": "section",
                        "position_x": 0,
                        "position_y": 0,
                        "data": {"label": "Targets"},
                    },
                    {
                        "id": "dev1",
                        "kind": "field",
                        "parent_id": "sec1",
                        "position_x": 10,
                        "position_y": 10,
                        "data": {
                            "field_id": "targets",
                            "field_type": "inventory.device",
                            "label": "Targets",
                            "default_value": ["sw-01"],
                            "config": {
                                "role": "primary",
                                "option_source": {"kind": "inventory.devices"},
                            },
                        },
                    },
                ],
                "edges": [],
            },
        ),
        _flow("child", _step("noop", "general.noop", {})),
        _flow("unrelated", _step("noop", "general.noop", {"text": "{{ vars.UNUSED }}"})),
    ],
    "flow_attachments": [
        {"flow": "child", "filename": "notes.txt", "content": "for the child\n"},
        {"flow": "unrelated", "filename": "other.txt", "content": "not copied\n"},
    ],
    "schedules": [
        {
            "name": "nightly",
            "flow": "parent",
            "schedule_type": "recurring",
            "cron_expression": "0 2 * * *",
        },
        {
            "name": "unrelated-nightly",
            "flow": "unrelated",
            "schedule_type": "recurring",
            "cron_expression": "0 3 * * *",
        },
    ],
    "webhooks": [
        {"name": "parent-hook", "flow": "parent", "auth_mode": "hmac_sha256"},
        {"name": "orphan-hook", "flow": "unrelated", "auth_mode": "hmac_sha256"},
    ],
    "flow_subscriptions": [
        {"flow": "parent", "destination": "ops-email", "event": "run.completed"},
    ],
}


@pytest.fixture
async def source(db_session, default_org):
    """The default organization, holding the flows to copy."""
    result = await import_single_yaml(
        ImportRequest(yaml_content=yaml.dump(SOURCE_BUNDLE), dry_run=False),
        db_session,
        created_by="test",
    )
    await db_session.commit()
    assert result.success, result
    assert result.flows.errors == []
    return default_org


async def _build(db_session, target, flows=("parent",), **options):
    return await build_transfer_bundle(
        db_session,
        source_organization=DEFAULT_ORG_SLUG,
        target_organization=target.slug,
        flows=list(flows),
        **options,
    )


def _names(data: dict, section: str) -> list[str]:
    return [item["name"] for item in data.get(section, [])]


async def _count(db_session, model, org) -> int:
    rows = (await db_session.execute(select(model).where(model.org_id == org.id))).scalars().all()
    return len(rows)


class TestListTransferFlows:
    @pytest.mark.asyncio
    async def test_lists_the_named_organizations_flows(self, db_session, source, second_org):
        flows = await list_transfer_flows(db_session, DEFAULT_ORG_SLUG)
        assert [flow["name"] for flow in flows] == ["child", "parent", "unrelated"]
        assert await list_transfer_flows(db_session, second_org.slug) == []

    @pytest.mark.asyncio
    async def test_unknown_organization_is_refused(self, db_session):
        with pytest.raises(InvalidPayloadError):
            await list_transfer_flows(db_session, "nope")


class TestBundleContents:
    @pytest.mark.asyncio
    async def test_takes_the_flow_and_what_it_needs_only(self, db_session, source, second_org):
        bundle = await _build(db_session, second_org)
        data = yaml.safe_load(bundle.yaml_content)

        assert data["organization"] == second_org.slug
        assert "organizations" not in data or data["organizations"] == []
        # The child comes first, so the parent's flow.run step resolves on import.
        assert _names(data, "flows") == ["child", "parent"]
        assert sorted(_names(data, "variables")) == ["GREETING", "NAME"]
        assert [a["filename"] for a in data["flow_attachments"]] == ["notes.txt"]
        for section in ("schedules", "flow_subscriptions", "notification_destinations"):
            assert not data.get(section)
        # The preselected device is missing in the target, so it comes along.
        assert _names(data, "devices") == ["sw-01"]
        assert _names(data, "sites") == ["Lab", "Rack"]

        reasons = {(item.section, item.name): item.reason for item in bundle.items}
        assert reasons[("flows", "parent")] == "selected"
        assert reasons[("flows", "child")] == "required"
        assert reasons[("variables", "NAME")] == "required"
        assert reasons[("flow_attachments", "child/notes.txt")] == "required"

    @pytest.mark.asyncio
    async def test_attached_objects_come_only_when_asked(self, db_session, source, second_org):
        bundle = await _build(db_session, second_org, include_attached=True)
        data = yaml.safe_load(bundle.yaml_content)

        assert _names(data, "schedules") == ["nightly"]
        assert _names(data, "notification_destinations") == ["ops-email"]
        assert [s["destination"] for s in data["flow_subscriptions"]] == ["ops-email"]
        assert any("Schedules arrive turned off" in w for w in bundle.warnings)

    @pytest.mark.asyncio
    async def test_a_device_the_target_has_is_replaced_only_when_asked(
        self, db_session, source, second_org
    ):
        first = await _build(db_session, second_org)
        result = await import_single_yaml(
            ImportRequest(yaml_content=first.yaml_content, dry_run=False),
            db_session,
            created_by="test",
        )
        await db_session.commit()
        assert result.success, result

        kept = yaml.safe_load((await _build(db_session, second_org)).yaml_content)
        replaced = yaml.safe_load(
            (await _build(db_session, second_org, include_targets=True)).yaml_content
        )

        assert not kept.get("devices") and not kept.get("sites")
        assert _names(replaced, "devices") == ["sw-01"]
        assert _names(replaced, "sites") == ["Lab", "Rack"]

    @pytest.mark.asyncio
    async def test_secret_paths_point_at_the_target(self, db_session, source, second_org):
        bundle = await _build(db_session, second_org)

        assert "orgs/default/" not in bundle.yaml_content
        assert f"vault://orgs/{second_org.slug}/api/token" in bundle.yaml_content
        # A path outside the orgs/ namespace is nobody's to rewrite.
        assert "vault://global/token" in bundle.yaml_content
        secrets = next(w for w in bundle.warnings if w.startswith("Secrets are not copied"))
        assert f"vault://orgs/{second_org.slug}/api/token" in secrets
        assert "vault://global/token" in secrets

    @pytest.mark.asyncio
    async def test_pinned_child_version_is_dropped_with_a_warning(
        self, db_session, source, second_org
    ):
        bundle = await _build(db_session, second_org)
        data = yaml.safe_load(bundle.yaml_content)

        parent = next(f for f in data["flows"] if f["name"] == "parent")
        call = next(n for n in parent["definition"]["graph"]["nodes"] if n["id"] == "call")
        assert call["params"] == {"flow_name": "child"}
        assert any("pinned version" in w for w in bundle.warnings)

    @pytest.mark.asyncio
    async def test_child_named_by_id_travels_by_name(self, db_session, source, second_org):
        token = current_org_id.set(source.id)
        try:
            child = await db_session.scalar(
                select(FlowDefinition).where(FlowDefinition.name == "child")
            )
            parent = await db_session.scalar(
                select(FlowDefinition).where(FlowDefinition.name == "parent")
            )
            definition = yaml.safe_load(yaml.dump(parent.definition_json))
            for node in definition["graph"]["nodes"]:
                if node["id"] == "call":
                    node["config"] = {"flow_id": str(child.id)}
            parent.definition_json = definition
            await db_session.commit()
        finally:
            current_org_id.reset(token)

        bundle = await _build(db_session, second_org)
        data = yaml.safe_load(bundle.yaml_content)

        assert _names(data, "flows") == ["child", "parent"]
        assert str(child.id) not in bundle.yaml_content


async def _edit_parent_step(db_session, source, node_id: str, **fields) -> None:
    """Rewrite one step of the stored ``parent`` flow in the source organization."""
    token = current_org_id.set(source.id)
    try:
        parent = await db_session.scalar(
            select(FlowDefinition).where(FlowDefinition.name == "parent")
        )
        definition = yaml.safe_load(yaml.dump(parent.definition_json))
        for node in definition["graph"]["nodes"]:
            if node["id"] == node_id:
                node.update(fields)
        parent.definition_json = definition
        await db_session.commit()
    finally:
        current_org_id.reset(token)


def _parent_step(data: dict, node_id: str) -> dict:
    parent = next(f for f in data["flows"] if f["name"] == "parent")
    return next(n for n in parent["definition"]["graph"]["nodes"] if n["id"] == node_id)


class TestSourceOnlyReferences:
    """Ids and version numbers of the source mean nothing, or the wrong thing, in the target."""

    @pytest.mark.asyncio
    async def test_version_pin_in_the_other_settings_map_is_dropped(
        self, db_session, source, second_org
    ):
        await _edit_parent_step(
            db_session, source, "call", config={"flow_name": "child"}, params={"version": 7}
        )

        bundle = await _build(db_session, second_org)
        call = _parent_step(yaml.safe_load(bundle.yaml_content), "call")

        # The export writes the stored config under params, without the pin.
        assert call["params"] == {"flow_name": "child"}
        assert "config" not in call
        assert sum("pinned version" in w for w in bundle.warnings) == 1

    @pytest.mark.asyncio
    async def test_notify_step_notifies_the_copied_destination(
        self, db_session, source, second_org
    ):
        destination = await db_session.scalar(
            select(NotificationDestination).where(
                NotificationDestination.org_id == source.id,
                NotificationDestination.name == "other-email",
            )
        )
        await _edit_parent_step(
            db_session,
            source,
            "say",
            handler="flow.notify",
            config={"destination_id": str(destination.id), "message": "done"},
        )

        # With the preselected devices, so the second import below has nothing to change.
        bundle = await _build(db_session, second_org, include_targets=True)
        data = yaml.safe_load(bundle.yaml_content)

        # The destination travels by name, and nothing is left to do by hand.
        assert str(destination.id) not in bundle.yaml_content
        assert _parent_step(data, "say")["params"]["destination_id"] == "other-email"
        assert _names(data, "notification_destinations") == ["other-email"]
        assert not any("destination" in w for w in bundle.warnings)

        updated = []
        for _ in range(2):
            result = await import_single_yaml(
                ImportRequest(yaml_content=bundle.yaml_content, dry_run=False),
                db_session,
                created_by="test",
            )
            await db_session.commit()
            assert result.success, result
            assert result.flows.errors == []
            updated.append(result.flows.updated)
        # The second import finds the flow as the first left it.
        assert updated == [0, 0]

        copied = await db_session.scalar(
            select(NotificationDestination).where(
                NotificationDestination.org_id == second_org.id,
                NotificationDestination.name == "other-email",
            )
        )
        flow = await db_session.scalar(
            select(FlowDefinition).where(
                FlowDefinition.org_id == second_org.id, FlowDefinition.name == "parent"
            )
        )
        # The source step stored the setting under the deprecated config key;
        # the export and the import carry it under params.
        say = next(n for n in flow.definition_json["graph"]["nodes"] if n["id"] == "say")
        assert say["params"]["destination_id"] == str(copied.id)
        assert copied.id != destination.id

    @pytest.mark.asyncio
    async def test_notify_step_with_a_deleted_destination_carries_no_id(
        self, db_session, source, second_org
    ):
        gone = "11111111-2222-3333-4444-555555555555"
        await _edit_parent_step(
            db_session, source, "say", handler="flow.notify", config={"destination_id": gone}
        )

        bundle = await _build(db_session, second_org)

        assert gone not in bundle.yaml_content
        assert any("no longer exists" in w for w in bundle.warnings)

    @pytest.mark.asyncio
    async def test_schedule_targets_the_copied_device(self, db_session, source, second_org):
        device = await db_session.scalar(
            select(Device).where(Device.org_id == source.id, Device.name == "sw-02")
        )
        schedule = await db_session.scalar(
            select(Schedule).where(Schedule.org_id == source.id, Schedule.name == "nightly")
        )
        schedule.related_targets_json = {"primary": [str(device.id)]}
        await db_session.commit()

        bundle = await _build(db_session, second_org, include_attached=True)
        data = yaml.safe_load(bundle.yaml_content)

        # The device travels by name and comes along, with nothing to set by hand.
        assert str(device.id) not in bundle.yaml_content
        assert data["schedules"][0]["related_targets"] == {"primary": [{"name": "sw-02"}]}
        assert sorted(_names(data, "devices")) == ["sw-01", "sw-02"]
        assert not any("Schedule 'nightly'" in w for w in bundle.warnings)

        updated = []
        for _ in range(2):
            result = await import_single_yaml(
                ImportRequest(yaml_content=bundle.yaml_content, dry_run=False),
                db_session,
                created_by="test",
            )
            await db_session.commit()
            assert result.success, result
            assert result.schedules.errors == []
            updated.append(result.schedules.updated)
        assert updated == [0, 0]

        copied_device = await db_session.scalar(
            select(Device).where(Device.org_id == second_org.id, Device.name == "sw-02")
        )
        copied = await db_session.scalar(
            select(Schedule).where(Schedule.org_id == second_org.id, Schedule.name == "nightly")
        )
        assert copied.related_targets_json == {"primary": [str(copied_device.id)]}
        assert copied_device.id != device.id

    @pytest.mark.asyncio
    async def test_a_providers_same_named_device_does_not_stand_in_for_a_local_one(
        self, db_session, source, second_org
    ):
        """The target has a provider-synced sw-02; the local sw-02 still comes along."""
        device = await db_session.scalar(
            select(Device).where(Device.org_id == source.id, Device.name == "sw-02")
        )
        schedule = await db_session.scalar(
            select(Schedule).where(Schedule.org_id == source.id, Schedule.name == "nightly")
        )
        schedule.related_targets_json = {"primary": [str(device.id)]}
        db_session.add(
            Device(
                org_id=second_org.id,
                name="sw-02",
                mgmt_host="198.51.100.2",
                provider_id="netbox:lab",
                external_id="7",
            )
        )
        await db_session.commit()

        bundle = await _build(db_session, second_org, include_attached=True)
        data = yaml.safe_load(bundle.yaml_content)

        assert "sw-02" in _names(data, "devices")

    @pytest.mark.asyncio
    async def test_schedule_target_that_is_gone_is_left_out(self, db_session, source, second_org):
        gone = "11111111-2222-3333-4444-555555555555"
        schedule = await db_session.scalar(
            select(Schedule).where(Schedule.org_id == source.id, Schedule.name == "nightly")
        )
        schedule.related_targets_json = {"primary": [gone]}
        await db_session.commit()

        bundle = await _build(db_session, second_org, include_attached=True)

        assert gone not in bundle.yaml_content
        assert any("no longer exists" in w and "nightly" in w for w in bundle.warnings)

    @pytest.mark.asyncio
    async def test_webhook_version_pin_is_dropped(self, db_session, source, second_org):
        webhook = await db_session.scalar(
            select(WebhookEndpoint).where(
                WebhookEndpoint.org_id == source.id, WebhookEndpoint.name == "parent-hook"
            )
        )
        webhook.flow_version = 7
        await db_session.commit()

        bundle = await _build(db_session, second_org, include_attached=True)
        data = yaml.safe_load(bundle.yaml_content)

        assert _names(data, "webhooks") == ["parent-hook"]
        assert "flow_version" not in data["webhooks"][0]
        assert any("Webhook endpoint 'parent-hook'" in w for w in bundle.warnings)

    @pytest.mark.asyncio
    async def test_a_webhook_without_a_flow_does_not_stop_the_copy(
        self, db_session, source, second_org
    ):
        orphan = await db_session.scalar(
            select(WebhookEndpoint).where(
                WebhookEndpoint.org_id == source.id, WebhookEndpoint.name == "orphan-hook"
            )
        )
        orphan.flow_id = None
        await db_session.commit()

        bundle = await _build(db_session, second_org, include_attached=True)

        assert _names(yaml.safe_load(bundle.yaml_content), "webhooks") == ["parent-hook"]


class TestBundleRefusals:
    @pytest.mark.asyncio
    async def test_same_organization(self, db_session, source):
        with pytest.raises(InvalidPayloadError, match="must differ"):
            await build_transfer_bundle(
                db_session,
                source_organization=DEFAULT_ORG_SLUG,
                target_organization=DEFAULT_ORG_SLUG,
                flows=["parent"],
            )

    @pytest.mark.asyncio
    async def test_unknown_flow(self, db_session, source, second_org):
        with pytest.raises(InvalidPayloadError, match="ghost"):
            await _build(db_session, second_org, flows=("parent", "ghost"))

    @pytest.mark.asyncio
    async def test_unknown_target(self, db_session, source):
        with pytest.raises(InvalidPayloadError, match="target"):
            await build_transfer_bundle(
                db_session,
                source_organization=DEFAULT_ORG_SLUG,
                target_organization="nope",
                flows=["parent"],
            )


class TestImportingTheBundle:
    @pytest.mark.asyncio
    async def test_lands_in_the_target_and_leaves_the_source(self, db_session, source, second_org):
        before = {
            model: await _count(db_session, model, source)
            for model in (FlowDefinition, Variable, Schedule, Device, NotificationDestination)
        }
        bundle = await _build(db_session, second_org, include_attached=True, include_targets=True)

        result = await import_single_yaml(
            ImportRequest(yaml_content=bundle.yaml_content, dry_run=False),
            db_session,
            created_by="test",
        )
        await db_session.commit()

        assert result.success, result
        assert result.organization == second_org.slug
        for summary in (result.flows, result.variables, result.schedules, result.devices):
            assert summary.errors == []
        assert result.flows.created == 2
        assert result.variables.created == 2
        assert result.schedules.created == 1
        assert result.devices.created == 1
        assert result.notification_destinations.created == 1

        flows = (
            (
                await db_session.execute(
                    select(FlowDefinition).where(FlowDefinition.org_id == second_org.id)
                )
            )
            .scalars()
            .all()
        )
        assert sorted({flow.name for flow in flows}) == ["child", "parent"]
        schedule = await db_session.scalar(select(Schedule).where(Schedule.org_id == second_org.id))
        assert schedule is not None and schedule.name == "nightly"
        for model, count in before.items():
            assert await _count(db_session, model, source) == count

    @pytest.mark.asyncio
    async def test_a_second_copy_changes_nothing(self, db_session, source, second_org):
        # With the preselected devices: a flow whose default targets are missing in
        # the target is imported without them, and so differs from the bundle.
        results = []
        for _ in range(2):
            bundle = await _build(db_session, second_org, include_targets=True)
            result = await import_single_yaml(
                ImportRequest(yaml_content=bundle.yaml_content, dry_run=False),
                db_session,
                created_by="test",
            )
            await db_session.commit()
            assert result.success, result
            results.append(result)

        result = results[-1]
        assert result.flows.created == 0
        assert result.flows.updated == 0
        assert result.variables.updated == 0


class TestRouter:
    @pytest.mark.asyncio
    async def test_bundle_route_returns_the_bundle(self, db_session, source, second_org):
        from apps.api.routers.config_exchange import build_transfer
        from apps.api.schemas_config_exchange import ConfigExchangeTransferRequest

        response = await build_transfer(
            ConfigExchangeTransferRequest(
                source_organization=DEFAULT_ORG_SLUG,
                target_organization=second_org.slug,
                flows=["child"],
            ),
            db_session,
        )

        assert response.target_organization == second_org.slug
        assert [(item.section, item.name, item.reason) for item in response.items] == [
            ("flows", "child", "selected"),
            ("flow_attachments", "child/notes.txt", "required"),
        ]
        assert yaml.safe_load(response.yaml_content)["organization"] == second_org.slug

    @pytest.mark.asyncio
    async def test_routes_answer_400_for_an_unknown_organization(self, db_session):
        from fastapi import HTTPException

        from apps.api.routers.config_exchange import build_transfer, list_transfer_source_flows
        from apps.api.schemas_config_exchange import ConfigExchangeTransferRequest

        with pytest.raises(HTTPException) as listed:
            await list_transfer_source_flows("nope", db_session)
        assert listed.value.status_code == 400

        with pytest.raises(HTTPException) as built:
            await build_transfer(
                ConfigExchangeTransferRequest(
                    source_organization="nope", target_organization="default", flows=["x"]
                ),
                db_session,
            )
        assert built.value.status_code == 400
        assert "INVALID_PAYLOAD" in str(built.value.detail)


@pytest.mark.asyncio
async def test_building_a_copy_reads_no_secret(db_session, source, second_org, monkeypatch):
    """The bundle lists the references the flows hold; what they name is not looked at."""

    async def exported(*_args):
        raise AssertionError("a secret was exported")

    monkeypatch.setattr(SecretAdapter, "_read_backend_key_names", staticmethod(exported))
    db_session.add(Secret(id=uuid4(), name="token", folder="orgs/default/api"))
    await db_session.commit()
    assert (await _build(db_session, second_org)).items
