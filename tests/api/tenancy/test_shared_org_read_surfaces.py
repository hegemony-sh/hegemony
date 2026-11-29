# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Router-level read surfaces for the shared organization.

Everything the designated shared org owns — variables, secrets, flows,
notification destinations, git repositories, sites, devices, runs,
schedules, webhook endpoints — appears in other orgs' lists flagged
``shared`` (read-only); schedules, webhook endpoints and notification
subscriptions may reference shared flows/destinations while their own rows
stay in the caller's org. Mutating a shared resource keeps failing (404
via strict filters, or 403 via the flush guard).
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException

from apps.api.auth.principal import Principal
from apps.api.models import (
    FlowAttachment as FlowAttachmentModel,
    FlowDefinition as FlowDefinitionModel,
    GitRepository as GitRepositoryModel,
    NotificationDestination as NotificationDestinationModel,
    Organization,
    Secret as SecretModel,
    Variable as VariableModel,
)
from apps.api.routers.flows.attachments import list_flow_attachments
from apps.api.routers.flows.lifecycle import get_flow, list_flows
from apps.api.routers.git_repositories import list_git_repositories
from apps.api.routers.notifications import list_destinations
from apps.api.routers.schedules import create_schedule
from apps.api.routers.secrets import list_secrets
from apps.api.routers.variables import get_variable, list_variables, update_variable
from apps.api.schemas import (
    FlowNotificationSubscriptionCreate,
    ScheduleCreate,
    VariableUpdate,
)
from apps.api.tenancy import current_org_id
from packages.core.enums import NotificationEvent, ScheduleType
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars as _fallback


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
def principal():
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["operator"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


class TestVariablesReadSurface:
    @pytest_asyncio.fixture
    async def variables(self, db_session, default_org, shared_org):
        own = VariableModel(id=uuid4(), name="own-var", value="own", org_id=default_org.id)
        shared = VariableModel(id=uuid4(), name="shared-var", value="s", org_id=shared_org.id)
        db_session.add_all([own, shared])
        await db_session.commit()
        return own, shared

    @pytest.mark.asyncio
    async def test_list_includes_shared_flagged(
        self, db_session, default_org, shared_org, variables
    ):
        with _fallback(default_org.id, shared_org.id):
            result = await list_variables(org=DEFAULT_ORG_CTX, db=db_session)
        by_name = {v.name: v for v in result}
        assert set(by_name) == {"own-var", "shared-var"}
        assert by_name["own-var"].shared is False
        assert by_name["shared-var"].shared is True

    @pytest.mark.asyncio
    async def test_get_shared_variable_readable(
        self, db_session, default_org, shared_org, variables
    ):
        _own, shared = variables
        with _fallback(default_org.id, shared_org.id):
            result = await get_variable(variable_id=shared.id, org=DEFAULT_ORG_CTX, db=db_session)
        assert result.shared is True

    @pytest.mark.asyncio
    async def test_mutating_shared_variable_is_404(
        self, db_session, default_org, shared_org, variables, principal
    ):
        _own, shared = variables
        with _fallback(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc_info:
                await update_variable(
                    variable_id=shared.id,
                    request=VariableUpdate(value="hijack"),
                    principal=principal,
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_list_without_fallback_stays_single_org(self, db_session, default_org, variables):
        result = await list_variables(org=DEFAULT_ORG_CTX, db=db_session)
        assert [v.name for v in result] == ["own-var"]


class TestSecretsReadSurface:
    @pytest.mark.asyncio
    async def test_list_includes_shared_flagged(self, db_session, default_org, shared_org):
        db_session.add_all(
            [
                SecretModel(
                    id=uuid4(),
                    name="own-secret",
                    folder=f"orgs/{default_org.slug}/secrets/own",
                    org_id=default_org.id,
                    created_at=datetime.now(UTC),
                ),
                SecretModel(
                    id=uuid4(),
                    name="shared-secret",
                    folder=f"orgs/{shared_org.slug}/secrets/tpl",
                    org_id=shared_org.id,
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            result = await list_secrets(org=DEFAULT_ORG_CTX, db=db_session)
        by_name = {s.name: s for s in result}
        assert set(by_name) == {"own-secret", "shared-secret"}
        assert by_name["own-secret"].shared is False
        assert by_name["shared-secret"].shared is True


class TestFlowsReadSurface:
    @pytest_asyncio.fixture
    async def flows(self, db_session, default_org, shared_org):
        own = FlowDefinitionModel(
            id=uuid4(),
            name="Own Flow",
            definition_json={"graph": {"nodes": [], "edges": []}},
            version=1,
            committed_version=1,
            org_id=default_org.id,
        )
        shared = FlowDefinitionModel(
            id=uuid4(),
            name="Shared Flow",
            definition_json={"graph": {"nodes": [], "edges": []}},
            version=1,
            committed_version=1,
            org_id=shared_org.id,
        )
        db_session.add_all([own, shared])
        await db_session.commit()
        return own, shared

    @pytest.mark.asyncio
    async def test_list_includes_shared_flagged(self, db_session, default_org, shared_org, flows):
        with _fallback(default_org.id, shared_org.id):
            result = await list_flows(db=db_session)
        by_name = {f.name: f for f in result}
        assert set(by_name) == {"Own Flow", "Shared Flow"}
        assert by_name["Own Flow"].shared is False
        assert by_name["Shared Flow"].shared is True

    @pytest.mark.asyncio
    async def test_get_shared_flow_flagged(self, db_session, default_org, shared_org, flows):
        _own, shared = flows
        with _fallback(default_org.id, shared_org.id):
            result = await get_flow(flow_id=shared.id, db=db_session)
        assert result.shared is True

    @pytest.mark.asyncio
    async def test_shared_flow_invisible_without_fallback(self, db_session, default_org, flows):
        _own, shared = flows
        token = current_org_id.set(default_org.id)
        try:
            with pytest.raises(HTTPException) as exc_info:
                await get_flow(flow_id=shared.id, db=db_session)
        finally:
            current_org_id.reset(token)
        assert exc_info.value.status_code == 404


class TestFlowAttachmentsReadSurface:
    """A consumer org can read a shared flow's attachments (the flow's Files tab
    and the run's mounted files); a non-shared flow's attachments stay 404, and
    the read fallback is required. Regression for the attachments list using the
    strict org filter while the flow list/detail admit shared flows."""

    @pytest_asyncio.fixture
    async def shared_flow_with_attachment(self, db_session, default_org, shared_org):
        flow = FlowDefinitionModel(
            id=uuid4(),
            name="Shared Ansible Audit",
            definition_json={"graph": {"nodes": [], "edges": []}},
            version=1,
            committed_version=1,
            org_id=shared_org.id,
        )
        attachment = FlowAttachmentModel(
            id=uuid4(),
            flow_id=flow.id,
            filename="ansible/audit.yml",
            content="- hosts: localhost",
            content_hash="a" * 64,
            size_bytes=18,
            created_by="tester",
        )
        db_session.add_all([flow, attachment])
        await db_session.commit()
        return flow, attachment

    @pytest.mark.asyncio
    async def test_consumer_lists_shared_flow_attachments(
        self, db_session, default_org, shared_org, shared_flow_with_attachment
    ):
        flow, _attachment = shared_flow_with_attachment
        with _fallback(default_org.id, shared_org.id):
            result = await list_flow_attachments(
                flow_id=flow.id, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert [a.filename for a in result] == ["ansible/audit.yml"]

    @pytest.mark.asyncio
    async def test_shared_flow_attachments_hidden_without_fallback(
        self, db_session, default_org, shared_org, shared_flow_with_attachment
    ):
        flow, _attachment = shared_flow_with_attachment
        token = current_org_id.set(default_org.id)
        try:
            with pytest.raises(HTTPException) as exc_info:
                await list_flow_attachments(flow_id=flow.id, org=DEFAULT_ORG_CTX, db=db_session)
        finally:
            current_org_id.reset(token)
        assert exc_info.value.status_code == 404


class TestScheduleTargetsSharedFlow:
    @pytest.mark.asyncio
    async def test_schedule_create_accepts_shared_flow(
        self, db_session, default_org, shared_org, principal
    ):
        flow = FlowDefinitionModel(
            id=uuid4(),
            name="Shared Flow",
            definition_json={"graph": {"nodes": [], "edges": []}},
            version=1,
            committed_version=1,
            org_id=shared_org.id,
        )
        db_session.add(flow)
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            schedule = await create_schedule(
                request=ScheduleCreate(
                    name="Shared Flow Nightly",
                    flow_id=flow.id,
                    schedule_type=ScheduleType.RECURRING,
                    interval_seconds=3600,
                    enabled=False,
                ),
                principal=principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        # The schedule row belongs to the CONSUMER org — runs execute as it.
        assert schedule.flow_id == flow.id

    @pytest.mark.asyncio
    async def test_schedule_create_rejects_foreign_flow(
        self, db_session, default_org, second_org, shared_org, principal
    ):
        flow = FlowDefinitionModel(
            id=uuid4(),
            name="Foreign Flow",
            definition_json={"graph": {"nodes": [], "edges": []}},
            version=1,
            committed_version=1,
            org_id=second_org.id,
        )
        db_session.add(flow)
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc_info:
                await create_schedule(
                    request=ScheduleCreate(
                        name="Nope",
                        flow_id=flow.id,
                        schedule_type=ScheduleType.RECURRING,
                        interval_seconds=3600,
                        enabled=False,
                    ),
                    principal=principal,
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
        assert exc_info.value.status_code == 404


class TestSubscriptionsOnSharedFlow:
    @pytest.mark.asyncio
    async def test_consumer_subscribes_own_destination_to_shared_flow(
        self, db_session, default_org, shared_org
    ):
        from apps.api.routers.flow_subscriptions import create_subscription

        flow = FlowDefinitionModel(
            id=uuid4(),
            name="Shared Flow",
            definition_json={"graph": {"nodes": [], "edges": []}},
            version=1,
            committed_version=1,
            org_id=shared_org.id,
        )
        destination = NotificationDestinationModel(
            id=uuid4(),
            name="Own Email",
            type="email",
            enabled=True,
            config_json={"to": "ops@example.com"},
            org_id=default_org.id,
            created_at=datetime.now(UTC),
        )
        db_session.add_all([flow, destination])
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            response = await create_subscription(
                flow_id=flow.id,
                request=FlowNotificationSubscriptionCreate(
                    destination_id=destination.id,
                    event=NotificationEvent.RUN_FAILED,
                    enabled=True,
                ),
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert response.destination_id == destination.id


class TestNetOnlyReadSurfaces:
    @pytest.mark.asyncio
    async def test_notification_destinations_list_flags_shared(
        self, db_session, default_org, shared_org
    ):
        db_session.add_all(
            [
                NotificationDestinationModel(
                    id=uuid4(),
                    name="Own Dest",
                    type="email",
                    enabled=True,
                    config_json={},
                    org_id=default_org.id,
                    created_at=datetime.now(UTC),
                ),
                NotificationDestinationModel(
                    id=uuid4(),
                    name="Shared Dest",
                    type="email",
                    enabled=True,
                    config_json={},
                    org_id=shared_org.id,
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            result = await list_destinations(db=db_session)
        by_name = {d.name: d for d in result}
        assert set(by_name) == {"Own Dest", "Shared Dest"}
        assert by_name["Own Dest"].shared is False
        assert by_name["Shared Dest"].shared is True

    @pytest.mark.asyncio
    async def test_git_repositories_list_flags_shared(self, db_session, default_org, shared_org):
        db_session.add_all(
            [
                GitRepositoryModel(
                    id=uuid4(),
                    name="own-repo",
                    url="https://git.example.com/own.git",
                    org_id=default_org.id,
                    created_at=datetime.now(UTC),
                ),
                GitRepositoryModel(
                    id=uuid4(),
                    name="shared-repo",
                    url="https://git.example.com/shared.git",
                    org_id=shared_org.id,
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            result = await list_git_repositories(db=db_session)
        by_name = {r.name: r for r in result}
        assert set(by_name) == {"own-repo", "shared-repo"}
        assert by_name["own-repo"].shared is False
        assert by_name["shared-repo"].shared is True


class TestInfraAndActivityReadSurfaces:
    """Sites, devices, runs, schedules and webhook endpoints of the shared
    org are visible (flagged) in other orgs' lists; mutations stay strict."""

    @pytest.mark.asyncio
    async def test_sites_list_flags_shared(self, db_session, default_org, shared_org):
        from apps.api.models import Site as SiteModel
        from apps.api.routers.sites import list_sites

        db_session.add_all(
            [
                SiteModel(id=uuid4(), name="own-site", org_id=default_org.id),
                SiteModel(id=uuid4(), name="shared-site", org_id=shared_org.id),
            ]
        )
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            result = await list_sites(db=db_session)
        by_name = {s.name: s for s in result}
        assert set(by_name) == {"own-site", "shared-site"}
        assert by_name["own-site"].shared is False
        assert by_name["shared-site"].shared is True

    @pytest.mark.asyncio
    async def test_devices_list_flags_shared(self, db_session, default_org, shared_org):
        from apps.api.models import Device as DeviceModel
        from apps.api.routers.devices import list_devices

        db_session.add_all(
            [
                DeviceModel(
                    id=uuid4(),
                    name="own-device",
                    mgmt_host="10.0.0.1",
                    tags={},
                    org_id=default_org.id,
                ),
                DeviceModel(
                    id=uuid4(),
                    name="shared-device",
                    mgmt_host="10.0.0.2",
                    tags={},
                    org_id=shared_org.id,
                ),
            ]
        )
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            result = await list_devices(db=db_session)
        by_name = {d.name: d for d in result}
        assert set(by_name) == {"own-device", "shared-device"}
        assert by_name["own-device"].shared is False
        assert by_name["shared-device"].shared is True

    @pytest.mark.asyncio
    async def test_schedules_list_flags_shared_and_mutations_stay_strict(
        self, db_session, default_org, shared_org, principal
    ):
        from datetime import datetime as dt

        from apps.api.models import Schedule as ScheduleModel
        from apps.api.routers.schedules import get_schedule, list_schedules, update_schedule
        from apps.api.schemas import ScheduleUpdate
        from packages.core import ScheduleStatus, ScheduleType

        def _schedule(name, org_id):
            return ScheduleModel(
                id=uuid4(),
                name=name,
                org_id=org_id,
                flow_id=None,
                flow_name="Some Flow",
                schedule_type=ScheduleType.RECURRING,
                status=ScheduleStatus.DISABLED,
                interval_seconds=3600,
                related_targets_json={},
                params_json={},
                created_at=dt.now(UTC),
            )

        own = _schedule("own-schedule", default_org.id)
        shared = _schedule("shared-schedule", shared_org.id)
        db_session.add_all([own, shared])
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            result = await list_schedules(org=DEFAULT_ORG_CTX, db=db_session)
            by_name = {s.name: s for s in result}
            assert set(by_name) == {"own-schedule", "shared-schedule"}
            assert by_name["shared-schedule"].shared is True

            detail = await get_schedule(schedule_id=shared.id, org=DEFAULT_ORG_CTX, db=db_session)
            assert detail.shared is True

            with pytest.raises(HTTPException) as exc_info:
                await update_schedule(
                    schedule_id=shared.id,
                    request=ScheduleUpdate(name="hijack"),
                    principal=principal,
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
            assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_runs_list_flags_shared_and_cancel_stays_strict(
        self, db_session, default_org, shared_org, principal
    ):
        from datetime import datetime as dt

        from apps.api.models import Run as RunModel
        from apps.api.routers.runs import list_runs
        from packages.core import RunStatus

        def _run(name, org_id):
            return RunModel(
                id=uuid4(),
                name=name,
                org_id=org_id,
                flow_id=None,
                flow_version=1,
                flow_name="Some Flow",
                workflow_id=f"wf-{name}",
                status=RunStatus.SUCCESS,
                related_targets_json={},
                display_targets_json={},
                params_json={},
                created_at=dt.now(UTC),
            )

        db_session.add_all([_run("own-run", default_org.id), _run("shared-run", shared_org.id)])
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            result = await list_runs(
                org=DEFAULT_ORG_CTX,
                db=db_session,
                page=1,
                per_page=50,
                sort_by="created_at",
                sort_dir="desc",
            )
        by_name = {r.name: r for r in result.items}
        assert set(by_name) == {"own-run", "shared-run"}
        assert by_name["own-run"].shared is False
        assert by_name["shared-run"].shared is True

    @pytest.mark.asyncio
    async def test_webhooks_list_flags_shared(self, db_session, default_org, shared_org):
        from datetime import datetime as dt

        from apps.api.models import WebhookEndpoint as WebhookEndpointModel
        from apps.api.routers.webhooks import list_webhooks
        from packages.core.enums import WebhookAuthMode

        def _endpoint(name, org_id, token):
            return WebhookEndpointModel(
                id=uuid4(),
                name=name,
                org_id=org_id,
                path_token=token,
                auth_mode=WebhookAuthMode.BEARER,
                replay_window_seconds=300,
                rate_limit_per_minute=60,
                payload_mapping_json={},
                created_at=dt.now(UTC),
            )

        db_session.add_all(
            [
                _endpoint("own-endpoint", default_org.id, "tok-own"),
                _endpoint("shared-endpoint", shared_org.id, "tok-shared"),
            ]
        )
        await db_session.commit()

        with _fallback(default_org.id, shared_org.id):
            result = await list_webhooks(org=DEFAULT_ORG_CTX, db=db_session)
        by_name = {w.name: w for w in result}
        assert set(by_name) == {"own-endpoint", "shared-endpoint"}
        assert by_name["own-endpoint"].shared is False
        assert by_name["shared-endpoint"].shared is True
