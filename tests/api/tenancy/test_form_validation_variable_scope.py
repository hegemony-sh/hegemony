# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Form validation rules read only the run organization's variables.

A ``core.text`` rule can compare a submitted value against ``vars.NAME``.
That name resolves the way the run itself renders ``{{ vars.NAME }}``: the
run org's own live variables over the shared org's. Schedule and webhook
triggers carry no request org on the session, so the org is passed to the
resolver explicitly and another organization's variables are never used.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from apps.api.models import (
    FlowDefinition,
    FlowDefinitionVersion,
    Run,
    Schedule as ScheduleModel,
    Variable,
    WebhookEndpoint as WebhookEndpointModel,
)
from apps.api.routers.internal import trigger_schedule_internal
from apps.api.schemas import (
    CompiledField,
    CompiledInterfaceContract,
    CompiledRow,
    CompiledSection,
)
from apps.api.services.flow_interface import get_registry
from apps.api.services.flow_interface.base import RequestContext
from apps.api.services.flow_interface.resolver import resolve_contract_inputs
from apps.api.services.webhooks import process_webhook_trigger
from packages.core import ScheduleStatus, ScheduleType
from packages.core.enums import WebhookAuthMode

_RULE = {
    "id": "r",
    "op": "eq",
    "operand": {"kind": "variable", "ref": "vars.CHANGE_TOKEN"},
}


def _contract() -> CompiledInterfaceContract:
    return CompiledInterfaceContract(
        sections=[CompiledSection(id="s1", title="S", rows=[CompiledRow(field_ids=["token"])])],
        fields={
            "token": CompiledField(
                type="core.text", label="Change token", config={"validations": [_RULE]}
            )
        },
    )


def _definition() -> dict:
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
                {"id": "e1", "source": "start", "target": "step-1", "source_outcome": "start"},
                {"id": "e2", "source": "step-1", "target": "end", "source_outcome": "success"},
            ],
        },
        "form": {
            "nodes": [
                {
                    "id": "sec1",
                    "kind": "section",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {"label": "Change"},
                },
                {
                    "id": "token1",
                    "kind": "field",
                    "parent_id": "sec1",
                    "position_x": 10,
                    "position_y": 10,
                    "data": {
                        "field_id": "token",
                        "field_type": "core.text",
                        "label": "Change token",
                        "config": {"validations": [_RULE]},
                    },
                },
            ],
            "edges": [],
        },
    }


@pytest.fixture
def fake_temporal(monkeypatch):
    """Capture start_workflow calls instead of talking to Temporal."""
    calls: list[dict] = []

    class _FakeTemporalClient:
        async def start_workflow(self, name, payload, **kwargs):
            calls.append({"name": name, "payload": payload, **kwargs})
            return SimpleNamespace(result_run_id="temporal-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)
    return calls


@pytest_asyncio.fixture
async def foreign_token(db_session, second_org):
    """Another organization defines the variable the form refers to."""
    db_session.add(Variable(id=uuid4(), name="CHANGE_TOKEN", value="b-value", org_id=second_org.id))
    await db_session.commit()


@pytest_asyncio.fixture
async def form_flow(db_session, default_org):
    flow = FlowDefinition(
        id=uuid4(),
        name="Change flow",
        definition_json=_definition(),
        version=1,
        committed_version=1,
        org_id=default_org.id,
    )
    db_session.add(flow)
    await db_session.flush()
    db_session.add(
        FlowDefinitionVersion(
            id=uuid4(),
            flow_id=flow.id,
            version=1,
            definition_json=_definition(),
            schema_version=2,
            message="v1",
            created_by="tester",
        )
    )
    await db_session.commit()
    return flow


async def _resolve(db_session, org_id, value):
    ctx = RequestContext(user_subject="u", db=db_session, org_id=org_id)
    _, errors, _ = await resolve_contract_inputs(_contract(), {"token": value}, ctx, get_registry())
    return errors


class TestResolverVariableScope:
    @pytest.mark.usefixtures("foreign_token")
    @pytest.mark.asyncio
    async def test_own_variable_is_used(self, db_session, default_org):
        db_session.add(
            Variable(id=uuid4(), name="CHANGE_TOKEN", value="a-value", org_id=default_org.id)
        )
        await db_session.commit()

        assert await _resolve(db_session, default_org.id, "a-value") == []
        errors = await _resolve(db_session, default_org.id, "b-value")
        assert errors == ["Field 'Change token': Must equal 'a-value'"]

    @pytest.mark.usefixtures("foreign_token")
    @pytest.mark.asyncio
    async def test_other_org_variable_is_never_used(self, db_session, default_org):
        # The org defines no CHANGE_TOKEN, so the rule compares against "".
        assert await _resolve(db_session, default_org.id, "") == []
        errors = await _resolve(db_session, default_org.id, "b-value")
        assert errors == ["Field 'Change token': Must equal ''"]

    @pytest.mark.asyncio
    async def test_deleted_variable_is_not_used(self, db_session, default_org):
        db_session.add(
            Variable(
                id=uuid4(),
                name="CHANGE_TOKEN",
                value="deleted-value",
                org_id=default_org.id,
                deleted_at=datetime.now(UTC),
            )
        )
        await db_session.commit()

        errors = await _resolve(db_session, default_org.id, "deleted-value")
        assert errors == ["Field 'Change token': Must equal ''"]

    @pytest.mark.asyncio
    async def test_shared_org_variable_is_a_default_under_own(
        self, db_session, default_org, second_org
    ):
        second_org.is_shared = True
        db_session.add(
            Variable(id=uuid4(), name="CHANGE_TOKEN", value="shared-value", org_id=second_org.id)
        )
        await db_session.commit()
        assert await _resolve(db_session, default_org.id, "shared-value") == []

        db_session.add(
            Variable(id=uuid4(), name="CHANGE_TOKEN", value="own-value", org_id=default_org.id)
        )
        await db_session.commit()
        assert await _resolve(db_session, default_org.id, "own-value") == []

    @pytest.mark.usefixtures("foreign_token")
    @pytest.mark.asyncio
    async def test_no_organization_resolves_no_variables(self, db_session):
        errors = await _resolve(db_session, None, "b-value")
        assert errors == ["Field 'Change token': Must equal ''"]


@pytest_asyncio.fixture
async def due_schedule(db_session, default_org, form_flow):
    def _make(params):
        return ScheduleModel(
            id=uuid4(),
            name="Nightly change",
            flow_id=form_flow.id,
            flow_name=form_flow.name,
            flow_definition_version=1,
            schedule_type=ScheduleType.RECURRING,
            status=ScheduleStatus.ACTIVE,
            cron_expression="0 2 * * *",
            next_run_at=datetime.now(UTC) - timedelta(minutes=1),
            related_targets_json={},
            params_json=params,
            created_at=datetime.now(UTC),
            org_id=default_org.id,
        )

    async def _create(params):
        schedule = _make(params)
        db_session.add(schedule)
        await db_session.commit()
        schedule_id = schedule.id
        # SQLite hands back naive datetimes; keep the claim's in-Python
        # evaluation of next_run_at away from resident rows.
        db_session.expunge_all()
        return schedule_id

    return _create


class TestScheduleTrigger:
    @pytest.mark.usefixtures("foreign_token")
    @pytest.mark.asyncio
    async def test_value_matching_own_variables_starts_run(
        self, db_session, due_schedule, fake_temporal
    ):
        schedule_id = await due_schedule({"token": ""})

        with patch("apps.api.routers.internal.emit_audit_log", new=AsyncMock()):
            response = await trigger_schedule_internal(schedule_id=schedule_id, db=db_session)

        assert response.run_id is not None
        assert len(fake_temporal) == 1

    @pytest.mark.usefixtures("foreign_token")
    @pytest.mark.asyncio
    async def test_refusal_never_uses_other_org_variable(
        self, db_session, due_schedule, fake_temporal
    ):
        schedule_id = await due_schedule({"token": "x"})

        with (
            patch("apps.api.routers.internal.emit_audit_log", new=AsyncMock()),
            pytest.raises(HTTPException) as exc_info,
        ):
            await trigger_schedule_internal(schedule_id=schedule_id, db=db_session)

        assert exc_info.value.status_code == 400
        db_session.expire_all()
        stored = await db_session.get(ScheduleModel, schedule_id)
        assert stored is not None
        assert stored.last_error is not None
        assert "Must equal ''" in stored.last_error
        assert "b-value" not in stored.last_error
        assert fake_temporal == []


@pytest_asyncio.fixture
async def bearer_endpoint(db_session, default_org, form_flow):
    endpoint = WebhookEndpointModel(
        id=uuid4(),
        name="Change hook",
        enabled=True,
        path_token="token-change",
        auth_mode=WebhookAuthMode.BEARER,
        replay_window_seconds=300,
        rate_limit_per_minute=60,
        flow_id=form_flow.id,
        created_at=datetime.now(UTC),
        created_by="tests",
        org_id=default_org.id,
    )
    db_session.add(endpoint)
    await db_session.commit()
    await db_session.refresh(endpoint)
    return endpoint


async def _deliver(db_session, endpoint, body: bytes, key: str):
    return await process_webhook_trigger(
        db_session,
        endpoint,
        raw_body=body,
        timestamp=None,
        signature=None,
        auth_header="Bearer token-123",
        idempotency_key=key,
        source_ip="10.0.0.1",
        resolve_secret_value="token-123",
    )


class TestWebhookTrigger:
    @pytest.mark.usefixtures("foreign_token")
    @pytest.mark.asyncio
    async def test_value_matching_own_variables_starts_run(
        self, db_session, bearer_endpoint, fake_temporal
    ):
        response, delivery, status_code = await _deliver(
            db_session, bearer_endpoint, b'{"token": ""}', "idem-ok"
        )

        assert status_code == 202
        assert response is not None
        assert delivery.error_detail is None
        assert len(fake_temporal) == 1

    @pytest.mark.usefixtures("foreign_token")
    @pytest.mark.asyncio
    async def test_refusal_never_uses_other_org_variable(
        self, db_session, bearer_endpoint, fake_temporal
    ):
        response, delivery, status_code = await _deliver(
            db_session, bearer_endpoint, b'{"token": "x"}', "idem-refused"
        )

        assert status_code == 400
        assert response is None
        assert delivery.error_detail is not None
        assert "Must equal ''" in delivery.error_detail
        assert "b-value" not in delivery.error_detail
        assert fake_temporal == []
        runs = (await db_session.execute(select(Run))).scalars().all()
        assert runs == []
