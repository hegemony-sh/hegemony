# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""HEGEMONY_SHARED_ORG_SECRET_SCOPE: when a run may resolve shared-org secrets.

Under ``always`` every run in every org carries the shared org's slug in its
Temporal payload (legacy behaviour). Under ``shared_resources`` the slug is
stamped only when the run executes a shared-org flow or targets a shared-org
device, so a tenant's own flow on its own devices never sees the shared
namespace.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic import ValidationError

from apps.api.models import Device, FlowDefinition, FlowDefinitionVersion, Organization
from apps.api.schemas import RunCreate
from apps.api.services.runs import create_run_from_request
from apps.api.services.shared_org import (
    SHARED_SECRET_SCOPE_ALWAYS,
    SHARED_SECRET_SCOPE_SHARED_RESOURCES,
    resolve_shared_org,
    shared_secret_namespace_admitted,
)

SHARED = uuid4()
TENANT = uuid4()
OTHER = uuid4()


# =============================================================================
# Pure decision helper
# =============================================================================


class TestSharedSecretNamespaceAdmitted:
    def test_always_admits_everything(self):
        assert shared_secret_namespace_admitted(
            scope=SHARED_SECRET_SCOPE_ALWAYS,
            shared_org_id=SHARED,
            run_org_id=TENANT,
            flow_org_id=TENANT,
            resource_org_ids=[TENANT, OTHER],
        )

    @pytest.mark.parametrize("scope", ["never", "", "ALWAYS", "shared-resources"])
    def test_unknown_scope_value_denies_even_shared_work(self, scope):
        """The gate fails closed: only the two known values ever admit."""
        assert not shared_secret_namespace_admitted(
            scope=scope,
            shared_org_id=SHARED,
            run_org_id=SHARED,
            flow_org_id=SHARED,
            resource_org_ids=[SHARED],
        )

    def test_own_flow_on_own_devices_is_denied(self):
        assert not shared_secret_namespace_admitted(
            scope=SHARED_SECRET_SCOPE_SHARED_RESOURCES,
            shared_org_id=SHARED,
            run_org_id=TENANT,
            flow_org_id=TENANT,
            resource_org_ids=[TENANT, TENANT],
        )

    def test_shared_flow_is_admitted(self):
        assert shared_secret_namespace_admitted(
            scope=SHARED_SECRET_SCOPE_SHARED_RESOURCES,
            shared_org_id=SHARED,
            run_org_id=TENANT,
            flow_org_id=SHARED,
            resource_org_ids=[],
        )

    def test_shared_device_target_is_admitted(self):
        assert shared_secret_namespace_admitted(
            scope=SHARED_SECRET_SCOPE_SHARED_RESOURCES,
            shared_org_id=SHARED,
            run_org_id=TENANT,
            flow_org_id=TENANT,
            resource_org_ids=iter([TENANT, SHARED]),
        )

    def test_shared_org_running_its_own_work_is_admitted(self):
        assert shared_secret_namespace_admitted(
            scope=SHARED_SECRET_SCOPE_SHARED_RESOURCES,
            shared_org_id=SHARED,
            run_org_id=SHARED,
            flow_org_id=SHARED,
            resource_org_ids=[],
        )

    def test_unknown_flow_org_does_not_admit(self):
        assert not shared_secret_namespace_admitted(
            scope=SHARED_SECRET_SCOPE_SHARED_RESOURCES,
            shared_org_id=SHARED,
            run_org_id=TENANT,
            flow_org_id=None,
            resource_org_ids=[],
        )

    def test_foreign_resources_never_admit(self):
        assert not shared_secret_namespace_admitted(
            scope=SHARED_SECRET_SCOPE_SHARED_RESOURCES,
            shared_org_id=SHARED,
            run_org_id=TENANT,
            flow_org_id=TENANT,
            resource_org_ids=[OTHER],
        )


# =============================================================================
# Settings validation
# =============================================================================


class TestSettingValidation:
    @staticmethod
    def _settings(**overrides):
        from packages.core.settings import Settings

        return Settings(
            database_url="postgresql+asyncpg://test:test@localhost/test",
            temporal_host="temporal:7233",
            **overrides,
        )

    def test_default_is_shared_resources(self):
        assert self._settings().shared_org_secret_scope == "shared_resources"

    @pytest.mark.parametrize("value", ["always", "shared_resources"])
    def test_accepts_known_values(self, value):
        assert self._settings(shared_org_secret_scope=value).shared_org_secret_scope == value

    def test_rejects_unknown_value(self):
        with pytest.raises((ValueError, ValidationError), match="HEGEMONY_SHARED_ORG_SECRET_SCOPE"):
            self._settings(shared_org_secret_scope="never")


# =============================================================================
# Run-creation stamping
# =============================================================================


@pytest_asyncio.fixture
async def shared_org(db_session):
    org = Organization(
        id=uuid4(), slug="shared", name="Shared Organization", is_active=True, is_shared=True
    )
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


@pytest.fixture
def fake_temporal(monkeypatch):
    calls: list[dict] = []

    class _FakeTemporalClient:
        async def start_workflow(self, name, payload, **kwargs):
            calls.append({"name": name, "payload": payload, **kwargs})
            return SimpleNamespace(result_run_id="temporal-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)
    return calls


def _scope(monkeypatch, value: str) -> None:
    monkeypatch.setattr(
        "apps.api.services.runs.get_settings",
        lambda: SimpleNamespace(shared_org_secret_scope=value),
    )


def _graph_definition() -> dict:
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "step-1",
                    "type": "step",
                    "handler": "probe.connectivity",
                    "name": "Check connectivity",
                    "params": {},
                },
                {"id": "end", "type": "terminal"},
            ],
            "edges": [
                {
                    "id": "edge-start-step-1",
                    "source": "start",
                    "target": "step-1",
                    "source_outcome": "start",
                },
                {
                    "id": "edge-step-1-end",
                    "source": "step-1",
                    "target": "end",
                    "source_outcome": "success",
                },
            ],
        }
    }


def _conditional_target_definition() -> dict:
    """A flow whose device target field is visible only when ``mode == "advanced"``."""
    definition = _graph_definition()
    definition["form"] = {
        "nodes": [
            {
                "id": "sec1",
                "kind": "section",
                "position_x": 0,
                "position_y": 0,
                "data": {"label": "Targets"},
            },
            {
                "id": "mode1",
                "kind": "field",
                "parent_id": "sec1",
                "position_x": 10,
                "position_y": 10,
                "data": {"field_id": "mode", "field_type": "core.text", "label": "Mode"},
            },
            {
                "id": "device1",
                "kind": "field",
                "parent_id": "sec1",
                "position_x": 10,
                "position_y": 100,
                "data": {
                    "field_id": "devices",
                    "field_type": "inventory.device",
                    "label": "Devices",
                    "config": {
                        "role": "devices",
                        "multiple": True,
                        "option_source": {"kind": "inventory.devices"},
                    },
                },
            },
        ],
        "edges": [
            {
                "id": "edge1",
                "source": "mode1",
                "target": "device1",
                "relations": [
                    {"semantic_type": "visible_when", "operator": "eq", "value": "advanced"}
                ],
            }
        ],
    }
    return definition


async def _make_committed_flow(db_session, org_id, name, definition=None):
    definition = definition or _graph_definition()
    flow = FlowDefinition(
        id=uuid4(),
        name=name,
        definition_json=definition,
        version=1,
        committed_version=1,
        org_id=org_id,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    db_session.add_all([flow, version])
    await db_session.commit()
    return flow


async def _make_device(db_session, org_id, name):
    device = Device(
        id=uuid4(),
        name=name,
        hostname=name,
        mgmt_host="10.0.0.10",
        mgmt_ips=["10.0.0.10"],
        platform="ios-xe",
        org_id=org_id,
    )
    db_session.add(device)
    await db_session.commit()
    return device


async def _start(db_session, flow, run_org_id, related_targets=None, params=None):
    return await create_run_from_request(
        db_session,
        RunCreate(
            flow_id=flow.id,
            name=None,
            related_targets=related_targets or {},
            params=params or {},
        ),
        created_by="tester",
        run_org_id=run_org_id,
    )


class TestRunPayload:
    @pytest.mark.asyncio
    async def test_payload_carries_the_flow_version(
        self, db_session, default_org, fake_temporal, monkeypatch
    ):
        """Steps format notifications with the run's flow version, sent from here."""
        _scope(monkeypatch, "shared_resources")
        flow = await _make_committed_flow(db_session, default_org.id, "Versioned Flow")

        await _start(db_session, flow, default_org.id)

        (call,) = fake_temporal
        assert call["payload"]["flow_version"] == flow.version


class TestRunStamping:
    @pytest.mark.asyncio
    async def test_always_stamps_own_flow(
        self, db_session, default_org, shared_org, fake_temporal, monkeypatch
    ):
        _scope(monkeypatch, "always")
        flow = await _make_committed_flow(db_session, default_org.id, "Own Flow")

        await _start(db_session, flow, default_org.id)

        (call,) = fake_temporal
        assert call["payload"]["shared_org_slug"] == shared_org.slug

    @pytest.mark.asyncio
    async def test_shared_resources_denies_own_flow_on_own_devices(
        self, db_session, default_org, shared_org, fake_temporal, monkeypatch
    ):
        _scope(monkeypatch, "shared_resources")
        flow = await _make_committed_flow(db_session, default_org.id, "Own Flow")
        own_device = await _make_device(db_session, default_org.id, "own-sw1")

        await _start(db_session, flow, default_org.id, {"devices": [own_device.id]})

        (call,) = fake_temporal
        assert call["payload"]["org_slug"] == default_org.slug
        assert call["payload"]["shared_org_slug"] == ""

    @pytest.mark.asyncio
    async def test_shared_resources_admits_shared_flow(
        self, db_session, default_org, shared_org, fake_temporal, monkeypatch
    ):
        _scope(monkeypatch, "shared_resources")
        flow = await _make_committed_flow(db_session, shared_org.id, "Shared Flow")

        await _start(db_session, flow, default_org.id)

        (call,) = fake_temporal
        # Still executes as the consumer, but the shared namespace is admitted.
        assert call["payload"]["org_slug"] == default_org.slug
        assert call["payload"]["shared_org_slug"] == shared_org.slug

    @pytest.mark.asyncio
    async def test_shared_resources_admits_shared_device_target(
        self, db_session, default_org, shared_org, fake_temporal, monkeypatch
    ):
        _scope(monkeypatch, "shared_resources")
        flow = await _make_committed_flow(db_session, default_org.id, "Own Flow")
        shared_device = await _make_device(db_session, shared_org.id, "shared-core1")

        await _start(db_session, flow, default_org.id, {"devices": [shared_device.id]})

        (call,) = fake_temporal
        assert call["payload"]["shared_org_slug"] == shared_org.slug

    @pytest.mark.asyncio
    async def test_shared_device_in_hidden_target_field_does_not_admit(
        self, db_session, default_org, shared_org, fake_temporal, monkeypatch
    ):
        """A shared device parked in an inactive target field is not executed
        against, so it must not unlock the shared namespace for the run."""
        _scope(monkeypatch, "shared_resources")
        flow = await _make_committed_flow(
            db_session, default_org.id, "Conditional Flow", _conditional_target_definition()
        )
        shared_device = await _make_device(db_session, shared_org.id, "shared-core1")

        await _start(
            db_session,
            flow,
            default_org.id,
            {"devices": [shared_device.id]},
            params={"mode": "basic"},
        )

        (call,) = fake_temporal
        assert "devices" not in call["payload"]["target_devices_by_role"]
        assert call["payload"]["shared_org_slug"] == ""

    @pytest.mark.asyncio
    async def test_shared_device_in_visible_target_field_admits(
        self, db_session, default_org, shared_org, fake_temporal, monkeypatch
    ):
        _scope(monkeypatch, "shared_resources")
        flow = await _make_committed_flow(
            db_session, default_org.id, "Conditional Flow", _conditional_target_definition()
        )
        shared_device = await _make_device(db_session, shared_org.id, "shared-core1")

        await _start(
            db_session,
            flow,
            default_org.id,
            {"devices": [shared_device.id]},
            params={"mode": "advanced"},
        )

        (call,) = fake_temporal
        assert call["payload"]["target_devices_by_role"]["devices"]
        assert call["payload"]["shared_org_slug"] == shared_org.slug

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("subscription_enabled", "destination_enabled", "expect_admitted"),
        [(True, True, True), (False, True, False), (True, False, False)],
    )
    async def test_shared_resources_follows_subscribed_shared_destination(
        self,
        db_session,
        default_org,
        shared_org,
        fake_temporal,
        monkeypatch,
        subscription_enabled,
        destination_enabled,
        expect_admitted,
    ):
        """The worker dispatches lifecycle notifications with the run's stamp,
        so a live subscription to a shared-org destination admits the namespace."""
        from apps.api.models import FlowNotificationSubscription, NotificationDestination

        _scope(monkeypatch, "shared_resources")
        flow = await _make_committed_flow(db_session, default_org.id, "Own Flow")
        shared_destination = NotificationDestination(
            id=uuid4(),
            org_id=shared_org.id,
            name="Shared channel",
            type="email",
            enabled=destination_enabled,
            config_json={"to": ["shared@example.test"]},
        )
        db_session.add_all(
            [
                shared_destination,
                FlowNotificationSubscription(
                    id=uuid4(),
                    org_id=default_org.id,
                    flow_id=flow.id,
                    destination_id=shared_destination.id,
                    event="run.completed",
                    enabled=subscription_enabled,
                ),
            ]
        )
        await db_session.commit()

        await _start(db_session, flow, default_org.id)

        (call,) = fake_temporal
        expected = shared_org.slug if expect_admitted else ""
        assert call["payload"]["shared_org_slug"] == expected

    @pytest.mark.asyncio
    async def test_no_designation_stamps_nothing(
        self, db_session, default_org, fake_temporal, monkeypatch
    ):
        _scope(monkeypatch, "always")
        flow = await _make_committed_flow(db_session, default_org.id, "Own Flow")

        await _start(db_session, flow, default_org.id)

        (call,) = fake_temporal
        assert call["payload"]["shared_org_slug"] == ""

    @pytest.mark.asyncio
    async def test_resolve_shared_org_returns_id_and_slug(self, db_session, shared_org):
        assert await resolve_shared_org(db_session) == (shared_org.id, shared_org.slug)
        shared_org.is_active = False
        await db_session.commit()
        assert await resolve_shared_org(db_session) is None


# =============================================================================
# Notification-dispatch stamping
# =============================================================================


class TestNotificationDispatchStamping:
    @pytest.mark.asyncio
    async def test_shared_resources_admits_only_for_shared_destinations(
        self, db_session, default_org, shared_org, fake_temporal, monkeypatch
    ):
        from apps.api.models import FlowNotificationSubscription, NotificationDestination, Run
        from apps.api.services.notifications import trigger_notification_workflow

        _scope(monkeypatch, "shared_resources")
        monkeypatch.setattr(
            "apps.api.services.notifications.get_settings",
            lambda: SimpleNamespace(shared_org_secret_scope="shared_resources"),
        )
        dispatches: list[dict] = []

        class _FakeClient:
            async def start_workflow(self, name, payload, **kwargs):
                dispatches.append({"name": name, "payload": payload})
                return SimpleNamespace(id=kwargs.get("id"), result_run_id="temporal-run-2")

        async def _fake_client():
            return _FakeClient()

        monkeypatch.setattr("apps.api.services.notifications.get_temporal_client", _fake_client)

        flow = await _make_committed_flow(db_session, default_org.id, "Own Flow")
        response = await _start(db_session, flow, default_org.id)
        run = await db_session.get(Run, response.run_id)
        assert run is not None

        own_destination = NotificationDestination(
            id=uuid4(),
            org_id=default_org.id,
            name="Own channel",
            type="email",
            enabled=True,
            config_json={"to": ["own@example.test"]},
        )
        db_session.add_all(
            [
                own_destination,
                FlowNotificationSubscription(
                    id=uuid4(),
                    org_id=default_org.id,
                    flow_id=flow.id,
                    destination_id=own_destination.id,
                    event="run.cancelled",
                    enabled=True,
                ),
            ]
        )
        await db_session.commit()

        await trigger_notification_workflow(run, "run.cancelled", db_session)
        assert dispatches[-1]["payload"]["org_slug"] == default_org.slug
        assert dispatches[-1]["payload"]["shared_org_slug"] == ""

        shared_destination = NotificationDestination(
            id=uuid4(),
            org_id=shared_org.id,
            name="Shared channel",
            type="email",
            enabled=True,
            config_json={"to": ["shared@example.test"]},
        )
        db_session.add_all(
            [
                shared_destination,
                FlowNotificationSubscription(
                    id=uuid4(),
                    org_id=default_org.id,
                    flow_id=flow.id,
                    destination_id=shared_destination.id,
                    event="run.cancelled",
                    enabled=True,
                ),
            ]
        )
        await db_session.commit()

        await trigger_notification_workflow(run, "run.cancelled", db_session)
        assert dispatches[-1]["payload"]["shared_org_slug"] == shared_org.slug

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("scope", "flow_is_shared", "expect_admitted"),
        [
            ("always", False, True),
            ("shared_resources", True, True),
            ("shared_resources", False, False),
        ],
    )
    async def test_dispatch_stamp_follows_scope_and_flow_owner(
        self,
        db_session,
        default_org,
        shared_org,
        fake_temporal,
        monkeypatch,
        scope,
        flow_is_shared,
        expect_admitted,
    ):
        """A tenant-only destination: ``always`` still stamps (legacy), and under
        ``shared_resources`` only a shared-org flow admits the namespace."""
        from apps.api.models import FlowNotificationSubscription, NotificationDestination, Run
        from apps.api.services.notifications import trigger_notification_workflow

        _scope(monkeypatch, scope)
        monkeypatch.setattr(
            "apps.api.services.notifications.get_settings",
            lambda: SimpleNamespace(shared_org_secret_scope=scope),
        )
        dispatches: list[dict] = []

        class _FakeClient:
            async def start_workflow(self, name, payload, **kwargs):
                dispatches.append({"name": name, "payload": payload})
                return SimpleNamespace(id=kwargs.get("id"), result_run_id="temporal-run-3")

        async def _fake_client():
            return _FakeClient()

        monkeypatch.setattr("apps.api.services.notifications.get_temporal_client", _fake_client)

        flow_org_id = shared_org.id if flow_is_shared else default_org.id
        flow = await _make_committed_flow(db_session, flow_org_id, "Flow")
        response = await _start(db_session, flow, default_org.id)
        run = await db_session.get(Run, response.run_id)
        assert run is not None

        own_destination = NotificationDestination(
            id=uuid4(),
            org_id=default_org.id,
            name="Own channel",
            type="email",
            enabled=True,
            config_json={"to": ["own@example.test"]},
        )
        db_session.add_all(
            [
                own_destination,
                FlowNotificationSubscription(
                    id=uuid4(),
                    org_id=default_org.id,
                    flow_id=flow.id,
                    destination_id=own_destination.id,
                    event="run.cancelled",
                    enabled=True,
                ),
            ]
        )
        await db_session.commit()

        await trigger_notification_workflow(run, "run.cancelled", db_session)
        expected = shared_org.slug if expect_admitted else ""
        assert dispatches[-1]["payload"]["shared_org_slug"] == expected
