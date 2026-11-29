# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared-org resolution semantics: run stamping and variables merge.

A shared-org flow always executes as its CONSUMER's organization — the
run row, Temporal payload and memo carry the consumer org, never the shared
org. Worker-side ``{{ vars.NAME }}`` resolution merges the shared org's
variables in underneath the run org's own (own wins).
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException

from apps.api.models import (
    FlowDefinition,
    FlowDefinitionVersion,
    Organization,
    Run,
    Variable,
)
from apps.api.routers.internal import get_variables_internal
from apps.api.schemas import RunCreate
from apps.api.services.runs import create_run_from_request
from apps.api.services.shared_org import resolve_shared_org_id
from apps.api.tenancy import current_org_id, shared_org_id
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest_asyncio.fixture
async def shared_org(db_session):
    """An org named like the shared org but NOT designated (is_shared=False)."""
    org = Organization(id=uuid4(), slug="shared", name="Shared Organization", is_active=True)
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


@pytest_asyncio.fixture
async def shared_org_setting(db_session, shared_org):
    """The designated shared org: is_shared flag set, active."""
    shared_org.is_shared = True
    await db_session.commit()
    await db_session.refresh(shared_org)
    return shared_org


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


async def _make_committed_flow(db_session, org_id, name):
    flow = FlowDefinition(
        id=uuid4(),
        name=name,
        definition_json=_graph_definition(),
        version=1,
        committed_version=1,
        org_id=org_id,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=_graph_definition(),
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    db_session.add_all([flow, version])
    await db_session.commit()
    return flow


class TestSharedFlowRunStamping:
    @pytest.mark.asyncio
    async def test_server_derived_trigger_stamps_consumer_org(
        self, db_session, default_org, shared_org_setting, fake_temporal
    ):
        """Schedule/webhook path: run_org_id (the consumer) wins over flow org."""
        flow = await _make_committed_flow(db_session, shared_org_setting.id, "Shared Flow")

        response = await create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
            created_by="scheduler",
            run_org_id=default_org.id,
        )

        run = await db_session.get(Run, response.run_id)
        assert run.org_id == default_org.id
        assert response.workflow_id.startswith(f"{default_org.slug}--")
        (call,) = fake_temporal
        assert call["payload"]["org_id"] == str(default_org.id)
        assert call["payload"]["org_slug"] == default_org.slug
        # The active shared org's slug rides along so the worker can admit
        # its secret namespace without env or DB access.
        assert call["payload"]["shared_org_slug"] == shared_org_setting.slug
        assert call["memo"] == {"org_id": str(default_org.id), "org_slug": default_org.slug}

    @pytest.mark.asyncio
    async def test_cross_org_flow_rejected_when_not_shared(
        self, db_session, default_org, second_org, shared_org_setting, fake_temporal
    ):
        """A foreign org's flow is not runnable just because run_org_id was passed."""
        flow = await _make_committed_flow(db_session, second_org.id, "Foreign Flow")

        with pytest.raises(HTTPException) as exc_info:
            await create_run_from_request(
                db_session,
                RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
                created_by="scheduler",
                run_org_id=default_org.id,
            )
        assert exc_info.value.status_code == 404
        assert fake_temporal == []

    @pytest.mark.asyncio
    async def test_shared_flow_rejected_when_feature_disabled(
        self, db_session, default_org, shared_org, fake_temporal
    ):
        """Without a designated shared org, cross-org execution stays impossible."""
        flow = await _make_committed_flow(db_session, shared_org.id, "Shared Flow")

        with pytest.raises(HTTPException) as exc_info:
            await create_run_from_request(
                db_session,
                RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
                created_by="scheduler",
                run_org_id=default_org.id,
            )
        assert exc_info.value.status_code == 404
        assert fake_temporal == []

    @pytest.mark.asyncio
    async def test_interactive_consumer_runs_shared_flow(
        self, db_session, default_org, shared_org_setting, fake_temporal
    ):
        """API path: read fallback admits the shared flow; run org is the caller's."""
        flow = await _make_committed_flow(db_session, shared_org_setting.id, "Shared Flow")

        token = current_org_id.set(default_org.id)
        shared_token = shared_org_id.set(shared_org_setting.id)
        try:
            response = await create_run_from_request(
                db_session,
                RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
                created_by="tester",
                org=DEFAULT_ORG_CTX,
            )
        finally:
            shared_org_id.reset(shared_token)
            current_org_id.reset(token)

        run = await db_session.get(Run, response.run_id)
        assert run.org_id == default_org.id
        assert response.workflow_id.startswith(f"{default_org.slug}--")

    @pytest.mark.asyncio
    async def test_own_flow_keeps_run_org_equal_to_flow_org(
        self, db_session, default_org, shared_org_setting, fake_temporal
    ):
        """Plain single-org flows are untouched by the shared-org feature."""
        flow = await _make_committed_flow(db_session, default_org.id, "Own Flow")

        response = await create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
            created_by="tester",
        )

        run = await db_session.get(Run, response.run_id)
        assert run.org_id == default_org.id == flow.org_id

    @pytest.mark.asyncio
    async def test_payload_shared_slug_empty_without_designation(
        self, db_session, default_org, shared_org, fake_temporal
    ):
        flow = await _make_committed_flow(db_session, default_org.id, "Own Flow")
        await create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
            created_by="tester",
        )
        (call,) = fake_temporal
        assert call["payload"]["shared_org_slug"] == ""


class TestVariablesMerge:
    async def _seed(self, db_session, default_org, shared_org):
        db_session.add_all(
            [
                Variable(id=uuid4(), name="BASE", value="from-shared", org_id=shared_org.id),
                Variable(id=uuid4(), name="COMMON", value="from-shared", org_id=shared_org.id),
                Variable(id=uuid4(), name="COMMON", value="from-own", org_id=default_org.id),
                Variable(id=uuid4(), name="OWN", value="own-only", org_id=default_org.id),
            ]
        )
        await db_session.commit()

    @pytest.mark.asyncio
    async def test_shared_variables_merge_under_own(
        self, db_session, default_org, shared_org_setting
    ):
        await self._seed(db_session, default_org, shared_org_setting)
        response = await get_variables_internal(org_id=default_org.id, db=db_session)
        assert response.variables == {
            "BASE": "from-shared",
            "COMMON": "from-own",
            "OWN": "own-only",
        }

    @pytest.mark.asyncio
    async def test_no_merge_when_feature_disabled(self, db_session, default_org, shared_org):
        await self._seed(db_session, default_org, shared_org)
        response = await get_variables_internal(org_id=default_org.id, db=db_session)
        assert response.variables == {"COMMON": "from-own", "OWN": "own-only"}

    @pytest.mark.asyncio
    async def test_shared_org_itself_sees_only_its_own(
        self, db_session, default_org, shared_org_setting
    ):
        await self._seed(db_session, default_org, shared_org_setting)
        response = await get_variables_internal(org_id=shared_org_setting.id, db=db_session)
        assert response.variables == {"BASE": "from-shared", "COMMON": "from-shared"}


class TestResolveSharedOrgId:
    @pytest.mark.asyncio
    async def test_disabled_returns_none(self, db_session, shared_org):
        # An org merely named "shared" is not designated — no fallback.
        assert await resolve_shared_org_id(db_session) is None

    @pytest.mark.asyncio
    async def test_resolves_active_shared_org(self, db_session, shared_org_setting):
        assert await resolve_shared_org_id(db_session) == shared_org_setting.id

    @pytest.mark.asyncio
    async def test_inactive_shared_org_fails_closed(self, db_session, shared_org_setting):
        shared_org_setting.is_active = False
        await db_session.commit()
        assert await resolve_shared_org_id(db_session) is None

    @pytest.mark.asyncio
    async def test_exclude_own_org(self, db_session, shared_org_setting):
        assert await resolve_shared_org_id(db_session, exclude_org_id=shared_org_setting.id) is None
