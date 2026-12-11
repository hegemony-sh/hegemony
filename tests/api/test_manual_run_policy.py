# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A flow that refuses runs started by hand.

Manual is the fourth trigger, and the only one that had no off switch. These
pin the two halves of that: the one trigger source it refuses, and the four it
must keep admitting -- a subflow that stopped answering its parent would defeat
the whole point. The admin override is here too, including the shape of the
refusal a non-admin gets for reaching for it.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from apps.api.models import FlowDefinition
from apps.api.services.manual_run_policy import enforce_manual_run_allowed
from packages.core.enums import RunTriggerSource


def _http_request(auth_method: str = "jwt") -> Request:
    """The HTTP request the route reads the sign-in method from."""
    http_request = Request({"type": "http", "method": "POST", "path": "/runs", "headers": []})
    http_request.state.auth_method = auth_method
    return http_request


_HTTP_REQUEST = _http_request()

#: Every trigger that is not a person calling POST /runs by hand.
NON_MANUAL_SOURCES = [
    RunTriggerSource.RUN_NOW,
    RunTriggerSource.SCHEDULE,
    RunTriggerSource.WEBHOOK,
    RunTriggerSource.FLOW,
]


def _flow(*, manual_runs_enabled: bool) -> FlowDefinition:
    return FlowDefinition(
        id=uuid4(),
        name="Upgrade one device",
        definition_json={"graph": {"nodes": [], "edges": []}},
        manual_runs_enabled=manual_runs_enabled,
    )


# ── The refusal ───────────────────────────────────────────────────────────────


def test_manual_run_is_refused_when_the_flow_does_not_allow_it():
    with pytest.raises(HTTPException) as exc:
        enforce_manual_run_allowed(
            _flow(manual_runs_enabled=False),
            trigger_source=RunTriggerSource.MANUAL,
        )
    # 409, not 403: the caller may hold run:trigger and the payload is fine --
    # it is the flow's configuration that conflicts. 403 stays with RBAC.
    assert exc.value.status_code == 409
    detail = str(exc.value.detail)
    assert "Upgrade one device" in detail, "the message must name the flow"
    assert "schedule" in detail and "webhook" in detail, "it must say what still works"


def test_manual_run_is_allowed_when_the_flow_allows_it():
    enforce_manual_run_allowed(
        _flow(manual_runs_enabled=True),
        trigger_source=RunTriggerSource.MANUAL,
    )


# ── The four triggers that must keep working ──────────────────────────────────


@pytest.mark.parametrize("source", NON_MANUAL_SOURCES, ids=lambda s: s.value)
def test_other_triggers_still_start_a_flow_that_refuses_manual_runs(source):
    """The whole point: closing Manual must not close the other three.

    ``run_now`` is included deliberately. It is a person pressing a button, but
    it is the schedule's trigger -- the schedule vouches for the run -- so it
    stays allowed.
    """
    enforce_manual_run_allowed(_flow(manual_runs_enabled=False), trigger_source=source)


# ── The admin override ────────────────────────────────────────────────────────


def test_override_admits_a_run_the_flow_would_otherwise_refuse():
    enforce_manual_run_allowed(
        _flow(manual_runs_enabled=False),
        trigger_source=RunTriggerSource.MANUAL,
        override=True,
    )


def test_override_changes_nothing_for_a_flow_that_already_allows_manual_runs():
    enforce_manual_run_allowed(
        _flow(manual_runs_enabled=True),
        trigger_source=RunTriggerSource.MANUAL,
        override=True,
    )


# ── The override at the route ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_force_is_refused_for_a_non_admin(db_session: AsyncSession):
    """403, and before the service is ever reached.

    Rejecting a privileged flag the caller may not use beats ignoring it - even
    on a flow where it would have been a no-op, which is why this asserts
    nothing about the flow at all.
    """
    from apps.api.auth.principal import Principal
    from apps.api.routers.runs import create_run
    from apps.api.schemas import RunCreate
    from tests.tenancy_helpers import DEFAULT_ORG_CTX

    operator = Principal(sub="op-1", username="op", realm_roles=["operator"])

    with pytest.raises(HTTPException) as exc:
        await create_run(
            RunCreate(flow_id=uuid4()),
            operator,
            DEFAULT_ORG_CTX,
            force=True,
            http_request=_HTTP_REQUEST,
            step_mode=False,
            db=db_session,
        )
    assert exc.value.status_code == 403
    assert "restricted to admins" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_a_forced_run_is_recorded_as_an_override(db_session: AsyncSession, monkeypatch):
    """The override has to leave a trail, or it is just a quiet bypass."""
    from sqlalchemy import select

    from apps.api.auth.principal import Principal
    from apps.api.models import AuditLog
    from apps.api.routers import runs as runs_router
    from apps.api.schemas import CreateRunResponse, RunCreate
    from tests.tenancy_helpers import DEFAULT_ORG_CTX

    admin = Principal(sub="admin-1", username="admin", realm_roles=["admin"])
    flow = await _committed_flow(db_session, DEFAULT_ORG_CTX.org_id, manual_runs_enabled=False)
    run_id = uuid4()

    async def _fake_create(*_args, **kwargs):
        # The gate itself is covered above; this asserts what the route records,
        # so the override must arrive at the service for that to mean anything.
        assert kwargs["force_manual"] is True
        assert kwargs["trigger_source"] is RunTriggerSource.MANUAL
        return CreateRunResponse(run_id=run_id, workflow_id="wf-forced")

    monkeypatch.setattr(runs_router, "create_run_from_request", _fake_create)

    await runs_router.create_run(
        RunCreate(flow_id=flow.id),
        admin,
        DEFAULT_ORG_CTX,
        force=True,
        http_request=_HTTP_REQUEST,
        step_mode=False,
        db=db_session,
    )

    row = (
        await db_session.execute(select(AuditLog).where(AuditLog.resource_id == str(run_id)))
    ).scalar_one()
    assert row.details_json["trigger_source"] == RunTriggerSource.MANUAL.value
    assert row.details_json["manual_run_override"] is True


@pytest.mark.asyncio
async def test_an_ordinary_run_records_no_override_key(db_session: AsyncSession, monkeypatch):
    """Absent rather than false, so a query for forced runs is just a key test."""
    from sqlalchemy import select

    from apps.api.auth.principal import Principal
    from apps.api.models import AuditLog
    from apps.api.routers import runs as runs_router
    from apps.api.schemas import CreateRunResponse, RunCreate
    from tests.tenancy_helpers import DEFAULT_ORG_CTX

    admin = Principal(sub="admin-1", username="admin", realm_roles=["admin"])
    flow = await _committed_flow(db_session, DEFAULT_ORG_CTX.org_id, manual_runs_enabled=True)
    run_id = uuid4()

    async def _fake_create(*_args, **kwargs):
        assert kwargs["force_manual"] is False
        return CreateRunResponse(run_id=run_id, workflow_id="wf-plain")

    monkeypatch.setattr(runs_router, "create_run_from_request", _fake_create)

    # force is passed explicitly: calling the handler directly bypasses
    # FastAPI's parameter resolution, so its Query default would arrive as the
    # Query object itself. test_http_post_runs_refuses_without_force covers what
    # a real request sends.
    await runs_router.create_run(
        RunCreate(flow_id=flow.id),
        admin,
        DEFAULT_ORG_CTX,
        force=False,
        http_request=_HTTP_REQUEST,
        step_mode=False,
        db=db_session,
    )

    row = (
        await db_session.execute(select(AuditLog).where(AuditLog.resource_id == str(run_id)))
    ).scalar_one()
    assert "manual_run_override" not in row.details_json


# ── Through the run-creation service ──────────────────────────────────────────


async def _committed_flow(db_session: AsyncSession, org_id, *, manual_runs_enabled: bool):
    """A flow with two committed versions, so an older one can be pinned."""
    from apps.api.models import FlowDefinitionVersion

    definition = {"schema_version": 2, "graph": {"nodes": [], "edges": []}}
    flow = FlowDefinition(
        id=uuid4(),
        name=f"Subflow {uuid4().hex[:6]}",
        definition_json=definition,
        org_id=org_id,
        committed_version=2,
        manual_runs_enabled=manual_runs_enabled,
    )
    db_session.add(flow)
    for version in (1, 2):
        db_session.add(
            FlowDefinitionVersion(
                id=uuid4(),
                flow_id=flow.id,
                version=version,
                definition_json=definition,
            )
        )
    await db_session.commit()
    return flow


@pytest.mark.asyncio
async def test_create_run_refuses_an_older_pinned_version_too(db_session: AsyncSession):
    """The reason the switch is a column and not part of definition_json.

    A versioned flag could be walked around by asking for a committed version
    authored before it existed. Pinning version 1 must be refused just the same.
    """
    from apps.api.schemas import RunCreate
    from apps.api.services.runs import create_run_from_request
    from tests.tenancy_helpers import DEFAULT_ORG_CTX

    flow = await _committed_flow(db_session, DEFAULT_ORG_CTX.org_id, manual_runs_enabled=False)

    for version in (None, 1, 2):
        with pytest.raises(HTTPException) as exc:
            await create_run_from_request(
                db_session,
                RunCreate(flow_id=flow.id, version=version),
                created_by="someone",
                org=DEFAULT_ORG_CTX,
                trigger_source=RunTriggerSource.MANUAL,
            )
        assert exc.value.status_code == 409, f"version={version} slipped past the gate"
        # Pinned so a different 409 in this path (nested recursion, lineage
        # cycles) cannot make the test pass for the wrong reason.
        assert "does not allow runs started by hand" in str(exc.value.detail)


class _PastTheGate(Exception):
    """Raised from the admission step that runs after the manual-run gate."""


@pytest.mark.asyncio
@pytest.mark.parametrize("source", NON_MANUAL_SOURCES, ids=lambda s: s.value)
async def test_create_run_lets_other_triggers_past_the_gate(
    db_session: AsyncSession, source, monkeypatch
):
    """The negative control for the test above: the gate is what produced the 409.

    Proven by standing a sentinel in the next admission step
    (``enforce_run_limits``) and requiring it to be reached. That is stronger
    than catching whatever the full path fails on without Temporal, which would
    pass whether the gate ran or not.
    """
    from apps.api.schemas import RunCreate
    from apps.api.services import runs as runs_service
    from tests.tenancy_helpers import DEFAULT_ORG_CTX

    flow = await _committed_flow(db_session, DEFAULT_ORG_CTX.org_id, manual_runs_enabled=False)

    async def _sentinel(*_args, **_kwargs):
        raise _PastTheGate

    monkeypatch.setattr(runs_service, "enforce_run_limits", _sentinel)

    with pytest.raises(_PastTheGate):
        await runs_service.create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id),
            created_by="scheduler",
            org=DEFAULT_ORG_CTX,
            trigger_source=source,
        )


@pytest.mark.asyncio
async def test_create_run_defaults_to_manual_so_an_unlabelled_caller_is_gated(
    db_session: AsyncSession,
):
    """Fail closed: a caller that forgets trigger_source must not be waved through."""
    from apps.api.schemas import RunCreate
    from apps.api.services.runs import create_run_from_request
    from tests.tenancy_helpers import DEFAULT_ORG_CTX

    flow = await _committed_flow(db_session, DEFAULT_ORG_CTX.org_id, manual_runs_enabled=False)

    with pytest.raises(HTTPException) as exc:
        await create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id),
            created_by="someone",
            org=DEFAULT_ORG_CTX,
        )
    assert exc.value.status_code == 409
    assert "does not allow runs started by hand" in str(exc.value.detail)


# ── Over HTTP ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_http_post_runs_refuses_without_force(api_client, db_session: AsyncSession):
    """The gate over a real request, which is also what pins the force default.

    A missing ``force`` has to resolve to False. If FastAPI handed the handler
    its ``Query(False)`` sentinel instead, that object is truthy and every
    request would carry an override - so a 409 here is the assertion that it
    does not.
    """
    from tests.tenancy_helpers import DEFAULT_ORG_CTX

    flow = await _committed_flow(db_session, DEFAULT_ORG_CTX.org_id, manual_runs_enabled=False)

    response = await api_client.post("/runs", json={"flow_id": str(flow.id)})
    assert response.status_code == 409, response.text
    assert "does not allow runs started by hand" in response.text
