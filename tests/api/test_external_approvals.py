# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""External approvals: an approval node decided by an external system through a provider.

The worker's watcher reports every check of the provider
(``POST /internal/approvals/{approval_id}/external-check``); the API keeps the
bookkeeping and, on a verdict, decides the approval as a person's decision
would. A person in Hegemony may decide one only with ``approval:override``
(admins by default), and that decision is recorded as an override. The flow
editor lists the providers (``GET /approvals/providers``), and a flow naming
an unknown provider does not validate or commit.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.api.auth.principal import Principal
from apps.api.models import ApprovalRequest, AuditLog, Run, RunEvent, StepRun
from apps.api.routers import approvals as approvals_router, runs as runs_router
from apps.api.routers.flows.lifecycle import _control_flow_commit_errors
from apps.api.routers.internal import (
    create_approval_request_internal,
    report_external_approval_check,
)
from apps.api.schemas import (
    ApprovalDecisionRequest,
    CreateApprovalPayload,
    ExternalApprovalCheckPayload,
)
from apps.api.tenancy import OrgContext
from hegemony_step_sdk import BaseApprovalProvider
from packages.core.approval_providers import (
    register_approval_provider_class,
    unregister_approval_provider,
    validate_external_approval,
)
from packages.core.enums import (
    ApprovalKind,
    ApprovalSource,
    ApprovalStatus,
    RunStatus,
    StepStatus,
)
from tests.tenancy_helpers import org_context_vars

PROVIDER = "fake-ticketing"
OPTIONS = [{"id": "now", "label": "Upgrade now"}, {"id": "later", "label": "Postpone"}]


class _FakeConfig(BaseModel):
    project: str


class _FakeProvider:
    provider_id = PROVIDER
    title = "Fake Ticketing"
    description = "Tickets for tests"
    config_model = _FakeConfig
    secret_fields = ("token",)
    supports_options = True
    default_poll_interval_seconds = 120
    min_poll_interval_seconds = 30

    def validate_config(self, config: dict) -> list[str]:
        return [] if config.get("project") else ["project: required"]


@pytest.fixture
def provider() -> Iterator[None]:
    register_approval_provider_class(_FakeProvider)
    yield
    unregister_approval_provider(PROVIDER)


@pytest.fixture
def signals(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    async def _signal(_name, payload):
        sent.append(payload)

    async def _client():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    monkeypatch.setattr("apps.api.services.approval_decisions.get_temporal_client", _client)
    return sent


async def _seed(
    db, org_id, *, kind=ApprovalKind.APPROVAL, external=True, status=ApprovalStatus.PENDING
):
    run = Run(
        id=uuid4(),
        name="gated",
        flow_name="gated",
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.WAITING_APPROVAL,
        org_id=org_id,
    )
    step_run = StepRun(
        id=uuid4(),
        run_id=run.id,
        step_id="gate",
        name="gate",
        handler="control.approval",
        sequence=1,
        status=StepStatus.RUNNING,
    )
    approval = ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_run_id=step_run.id,
        step_id="gate",
        title="Change window",
        status=status,
        org_id=org_id,
        kind=kind.value,
        meta_json={"options": OPTIONS} if kind == ApprovalKind.DECISION else {},
        source=(ApprovalSource.EXTERNAL if external else ApprovalSource.INTERNAL).value,
        external_provider=PROVIDER if external else None,
        external_ref="OPS-7" if external else None,
    )
    db.add(run)
    await db.flush()
    db.add(step_run)
    await db.flush()
    db.add(approval)
    await db.commit()
    return run, approval


#: Stands for "the approval's own step run" until :func:`_report` fills it in.
OWN_STEP_RUN = UUID(int=0)


def _check(**kwargs) -> ExternalApprovalCheckPayload:
    return ExternalApprovalCheckPayload.model_validate(
        {
            "step_run_id": OWN_STEP_RUN,
            "checked_at": datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
            **kwargs,
        }
    )


async def _report(db, approval_id, payload, background_tasks=None):
    if payload.step_run_id == OWN_STEP_RUN:
        own = await db.scalar(
            select(ApprovalRequest.step_run_id).where(ApprovalRequest.id == approval_id)
        )
        payload = payload.model_copy(update={"step_run_id": own or uuid4()})
    return await report_external_approval_check(
        approval_id=approval_id,
        payload=payload,
        background_tasks=background_tasks or BackgroundTasks(),
        db=db,
    )


async def _row(db, approval_id) -> ApprovalRequest:
    db.expire_all()
    return (
        await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == approval_id))
    ).scalar_one()


async def _audit(db, approval_id) -> list[AuditLog]:
    return list(
        (await db.execute(select(AuditLog).where(AuditLog.resource_id == str(approval_id))))
        .scalars()
        .all()
    )


async def _events(db, run_id) -> list[RunEvent]:
    return list(
        (await db.execute(select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)))
        .scalars()
        .all()
    )


# ============================================================
# Creating an external approval (worker)
# ============================================================


async def test_the_worker_creates_an_external_approval(db_session, default_org):
    run, _ = await _seed(db_session, default_org.id, external=False)
    step_run = StepRun(
        id=uuid4(),
        run_id=run.id,
        step_id="gate",
        name="gate",
        tags_json={},
        handler="control.approval",
        sequence=1,
        status=StepStatus.RUNNING,
    )
    db_session.add(step_run)
    await db_session.commit()
    payload = CreateApprovalPayload(
        step_run_id=step_run.id,
        step_id="gate",
        title="Change window",
        source=ApprovalSource.EXTERNAL,
        external_provider=PROVIDER,
    )

    created = await create_approval_request_internal(
        run_id=run.id, payload=payload, background_tasks=BackgroundTasks(), db=db_session
    )

    row = await _row(db_session, created.id)
    assert (row.source, row.external_provider) == ("external", PROVIDER)


@pytest.mark.parametrize(
    ("source", "provider_id"),
    [(ApprovalSource.EXTERNAL, None), (ApprovalSource.INTERNAL, PROVIDER)],
)
def test_the_source_and_the_provider_go_together(source, provider_id):
    with pytest.raises(ValidationError):
        CreateApprovalPayload(
            step_run_id=uuid4(),
            step_id="gate",
            title="t",
            source=source,
            external_provider=provider_id,
        )


# ============================================================
# Checks without a verdict
# ============================================================


async def test_a_check_records_the_ticket_and_reports_error_changes_once(db_session, default_org):
    run, approval = await _seed(db_session, default_org.id)
    run_id = run.id

    first = await _report(
        db_session, approval.id, _check(ref="OPS-8", url="https://t.example/OPS-8")
    )
    assert (first.status, first.applied) == (ApprovalStatus.PENDING, False)
    row = await _row(db_session, approval.id)
    assert (row.external_ref, row.external_url, row.external_error) == (
        "OPS-8",
        "https://t.example/OPS-8",
        None,
    )
    assert row.external_checked_at is not None
    assert await _events(db_session, run_id) == []

    # The first failure and a repeat of it: one event.
    await _report(db_session, approval.id, _check(error="HTTP 503"))
    await _report(db_session, approval.id, _check(error="HTTP 503"))
    # It turns permanent: one more.
    await _report(db_session, approval.id, _check(error="HTTP 401", error_permanent=True))
    await _report(db_session, approval.id, _check(error="HTTP 401", error_permanent=True))
    # It works again: one more, and the error is cleared.
    await _report(db_session, approval.id, _check())

    events = await _events(db_session, run_id)
    assert [e.attrs["level"] for e in events] == ["warning", "error", "info"]
    assert "HTTP 503" in events[0].message
    row = await _row(db_session, approval.id)
    assert (row.external_ref, row.external_error, row.status) == (
        "OPS-8",
        None,
        ApprovalStatus.PENDING,
    )
    assert await _audit(db_session, approval.id) == []


async def test_a_report_from_another_step_run_is_refused(db_session, default_org, signals):
    """A watch step placed elsewhere (another node, another run) cannot decide the approval."""
    _, approval = await _seed(db_session, default_org.id)

    with pytest.raises(HTTPException) as refused:
        await _report(
            db_session,
            approval.id,
            _check(step_run_id=uuid4(), ref="EVIL-1", verdict={"state": "approved"}),
        )

    assert refused.value.status_code == 403
    row = await _row(db_session, approval.id)
    assert (row.status, row.external_ref, row.external_checked_at) == (
        ApprovalStatus.PENDING,
        "OPS-7",
        None,
    )
    assert signals == []


async def test_a_check_of_an_internal_approval_is_refused(db_session, default_org):
    _, approval = await _seed(db_session, default_org.id, external=False)

    with pytest.raises(HTTPException) as refused:
        await _report(db_session, approval.id, _check(ref="OPS-1"))

    assert refused.value.status_code == 409
    assert (await _row(db_session, approval.id)).external_ref is None


async def test_a_check_of_an_unknown_approval_is_404(db_session):
    with pytest.raises(HTTPException) as refused:
        await _report(db_session, uuid4(), _check())
    assert refused.value.status_code == 404


# ============================================================
# Verdicts
# ============================================================


@pytest.mark.parametrize(
    ("kind", "verdict", "status", "decision"),
    [
        (ApprovalKind.APPROVAL, {"state": "approved"}, ApprovalStatus.APPROVED, "approve"),
        (ApprovalKind.APPROVAL, {"state": "rejected"}, ApprovalStatus.REJECTED, "reject"),
        (
            ApprovalKind.DECISION,
            {"state": "decided", "option": "later"},
            ApprovalStatus.DECIDED,
            "choose",
        ),
    ],
)
async def test_a_verdict_decides_the_approval(
    db_session, default_org, signals, kind, verdict, status, decision
):
    _, approval = await _seed(db_session, default_org.id, kind=kind)
    background_tasks = BackgroundTasks()

    result = await _report(
        db_session,
        approval.id,
        _check(verdict={**verdict, "actor": "bob", "comment": "ok by CAB"}),
        background_tasks,
    )

    assert (result.status, result.applied) == (status, True)
    row = await _row(db_session, approval.id)
    assert (row.status, row.decided_by, row.decision_comment) == (
        status,
        f"{PROVIDER}:bob",
        "ok by CAB",
    )
    expected_signal = {
        "approval_id": str(approval.id),
        "decision": decision,
        "actor": f"{PROVIDER}:bob",
        "comment": "ok by CAB",
    }
    if kind == ApprovalKind.DECISION:
        expected_signal |= {"option": "later", "option_label": "Postpone"}
        assert row.chosen_option == "later"
    assert signals == [expected_signal]
    # The notification is dispatched after the response.
    assert len(background_tasks.tasks) == 1
    [entry] = await _audit(db_session, approval.id)
    assert (entry.actor_username, entry.actor_sub) == (f"{PROVIDER}:bob", f"{PROVIDER}:bob")
    assert entry.details_json["external_provider"] == PROVIDER
    assert entry.details_json["external_actor"] == "bob"


async def test_a_verdict_without_an_actor_names_the_provider(db_session, default_org, signals):
    _, approval = await _seed(db_session, default_org.id)

    await _report(db_session, approval.id, _check(verdict={"state": "approved"}))

    assert (await _row(db_session, approval.id)).decided_by == f"{PROVIDER}:unknown"


async def test_a_verdict_on_a_decided_approval_changes_nothing(db_session, default_org, signals):
    _, approval = await _seed(db_session, default_org.id, status=ApprovalStatus.REJECTED)

    result = await _report(
        db_session, approval.id, _check(verdict={"state": "approved", "actor": "bob"})
    )

    assert (result.status, result.applied) == (ApprovalStatus.REJECTED, False)
    row = await _row(db_session, approval.id)
    assert (row.status, row.decided_by) == (ApprovalStatus.REJECTED, None)
    assert signals == []
    assert await _audit(db_session, approval.id) == []


async def test_a_failed_signal_is_sent_again_on_the_next_report(
    db_session, default_org, monkeypatch
):
    """The decision is saved but the workflow never heard it: the next report re-sends it."""
    _, approval = await _seed(db_session, default_org.id)
    sent: list[dict] = []
    outage = {"on": True}

    async def _signal(_name, payload):
        if outage["on"]:
            raise RuntimeError("temporal unreachable")
        sent.append(payload)

    async def _client():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    monkeypatch.setattr("apps.api.services.approval_decisions.get_temporal_client", _client)
    verdict = _check(verdict={"state": "approved", "actor": "bob", "comment": "ok"})

    with pytest.raises(HTTPException) as failed:
        await _report(db_session, approval.id, verdict)
    assert failed.value.status_code == 500
    assert (await _row(db_session, approval.id)).status == ApprovalStatus.APPROVED

    outage["on"] = False
    background_tasks = BackgroundTasks()
    result = await _report(db_session, approval.id, verdict, background_tasks)

    assert (result.status, result.applied) == (ApprovalStatus.APPROVED, False)
    assert sent == [
        {
            "approval_id": str(approval.id),
            "decision": "approve",
            "actor": f"{PROVIDER}:bob",
            "comment": "ok",
        }
    ]
    assert len(background_tasks.tasks) == 1
    # One decision entry and one failed-signal entry: the re-send decides nothing.
    assert sorted(e.event_type for e in await _audit(db_session, approval.id)) == [
        "approval.approved",
        "approval.signal_failed",
    ]

    # Delivered now: a further report sends nothing.
    await _report(db_session, approval.id, verdict)
    assert len(sent) == 1


async def test_a_delivered_decision_is_not_sent_again(db_session, default_org, signals):
    _, approval = await _seed(db_session, default_org.id)
    verdict = _check(verdict={"state": "rejected", "actor": "bob"})

    await _report(db_session, approval.id, verdict)
    await _report(db_session, approval.id, verdict)

    assert len(signals) == 1


@pytest.mark.parametrize(
    ("kind", "verdict"),
    [
        (ApprovalKind.APPROVAL, {"state": "decided", "option": "now"}),
        (ApprovalKind.APPROVAL, {"state": "approved", "option": "now"}),
        (ApprovalKind.DECISION, {"state": "approved"}),
        (ApprovalKind.DECISION, {"state": "decided", "option": "ghost"}),
    ],
)
async def test_a_verdict_that_does_not_fit_is_recorded_not_applied(
    db_session, default_org, signals, kind, verdict
):
    """Refusing the report would leave the watch retrying unseen; the approval says why."""
    run, approval = await _seed(db_session, default_org.id, kind=kind)
    run_id = run.id

    result = await _report(db_session, approval.id, _check(ref="OPS-9", verdict=verdict))

    assert (result.status, result.applied) == (ApprovalStatus.PENDING, False)
    row = await _row(db_session, approval.id)
    assert (row.status, row.external_ref) == (ApprovalStatus.PENDING, "OPS-9")
    assert row.external_error is not None
    assert row.external_error.startswith(f"{PROVIDER} answered '{verdict['state']}'")
    assert row.meta_json["external_error_permanent"] is True
    assert signals == []
    assert await _audit(db_session, approval.id) == []
    [event] = [e for e in await _events(db_session, run_id) if (e.attrs or {}).get("approval_id")]
    assert event.attrs["error_permanent"] is True

    # The same answer again adds nothing to the run log.
    await _report(db_session, approval.id, _check(ref="OPS-9", verdict=verdict))
    assert (
        len([e for e in await _events(db_session, run_id) if (e.attrs or {}).get("approval_id")])
        == 1
    )


async def test_a_rejected_decision_is_recorded_not_applied(db_session, default_org, signals):
    """A decision takes only an option: a provider's rejection of it is shown, not applied."""
    _, approval = await _seed(db_session, default_org.id, kind=ApprovalKind.DECISION)

    result = await _report(db_session, approval.id, _check(verdict={"state": "rejected"}))

    assert result.applied is False
    row = await _row(db_session, approval.id)
    assert row.status == ApprovalStatus.PENDING
    assert row.external_error is not None and "'rejected'" in row.external_error
    assert "choose" in row.external_error
    assert signals == []


async def test_a_check_keeps_an_override_committed_since_it_read_the_row(
    db_engine, db_session, default_org, monkeypatch, provider
):
    """The report rewrites meta_json whole: it must not drop an override's undelivered mark."""
    run, approval = await _seed(db_session, default_org.id)
    sessions = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)

    async with sessions() as reporter, sessions() as approver:
        # The report's session read the approval while it was still pending.
        stale = await reporter.get(ApprovalRequest, approval.id)
        assert stale is not None and stale.status == ApprovalStatus.PENDING

        # An admin overrides it meanwhile, and the signal fails.
        sent: list[dict] = []
        outage = {"on": True}

        async def _signal(_name, payload):
            if outage["on"]:
                raise RuntimeError("temporal unreachable")
            sent.append(payload)

        async def _client():
            return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

        monkeypatch.setattr("apps.api.services.approval_decisions.get_temporal_client", _client)
        with pytest.raises(HTTPException):
            await _person_decides("override", run, approval, default_org, "admin", approver)

        # The report flips the error to permanent, which rewrites meta_json. It
        # re-sends the override only if the undelivered mark survived that.
        outage["on"] = False
        result = await report_external_approval_check(
            approval_id=approval.id,
            payload=_check(
                step_run_id=stale.step_run_id, error="no such ticket", error_permanent=True
            ),
            background_tasks=BackgroundTasks(),
            db=reporter,
        )

    assert result.status == ApprovalStatus.APPROVED
    assert [s["actor"] for s in sent] == ["admin"]
    row = await _row(db_session, approval.id)
    assert row.meta_json["external_signal_sent"] is True
    assert row.meta_json["external_error_permanent"] is True


# ============================================================
# A person's decision on an external approval
# ============================================================


async def _call(route, run, kwargs, db):
    with org_context_vars(kwargs["org"].org_id):
        if route == "approvals":
            return await approvals_router.submit_approval_decision(**kwargs, db=db)
        if route == "override":
            return await approvals_router.override_external_approval(**kwargs, db=db)
        return await runs_router.submit_approval_decision(run_id=run.id, **kwargs, db=db)


def _org(default_org, role: str) -> OrgContext:
    return OrgContext(
        org_id=default_org.id,
        org_slug=default_org.slug,
        org_name=default_org.name,
        role=role,
        is_platform_admin=False,
    )


async def _person_decides(route, run, approval, default_org, role, db, comment=None):
    kwargs = {
        "approval_id": approval.id,
        "request": ApprovalDecisionRequest(decision="approve", comment=comment),
        "principal": Principal(sub=f"{role}-sub", username=role, realm_roles=[]),
        "org": _org(default_org, role),
        "background_tasks": BackgroundTasks(),
    }
    return await _call(route, run, kwargs, db)


@pytest.mark.parametrize("role", ["approver", "admin"])
@pytest.mark.parametrize("route", ["approvals", "runs"])
async def test_the_decision_routes_refuse_an_external_approval(
    db_session, default_org, signals, provider, route, role
):
    """Only the override route decides one: the middleware guards it with
    approval:override and that action's step-up setting, which these routes would skip."""
    run, approval = await _seed(db_session, default_org.id)

    with pytest.raises(HTTPException) as refused:
        await _person_decides(route, run, approval, default_org, role, db_session)

    assert refused.value.status_code == 403
    assert refused.value.detail == (
        "This approval is decided by Fake Ticketing (OPS-7); only an admin can override it "
        f"in Hegemony, with /approvals/{approval.id}/override"
    )
    assert (await _row(db_session, approval.id)).status == ApprovalStatus.PENDING
    assert signals == []


async def test_an_admin_overrides_an_external_approval(db_session, default_org, signals, provider):
    run, approval = await _seed(db_session, default_org.id)

    result = await _person_decides(
        "override", run, approval, default_org, "admin", db_session, comment="CAB is down"
    )

    assert result.status == ApprovalStatus.APPROVED
    row = await _row(db_session, approval.id)
    assert row.decided_by == "admin"
    assert row.decision_comment == (
        "Overridden in Hegemony (external approval: Fake Ticketing (OPS-7)): CAB is down"
    )
    assert signals[0]["comment"] == row.decision_comment
    [entry] = await _audit(db_session, approval.id)
    assert entry.actor_username == "admin"
    assert entry.details_json["override"] is True
    assert entry.details_json["external_provider"] == PROVIDER


async def test_a_failed_override_signal_is_sent_by_the_next_check(
    db_session, default_org, monkeypatch, provider
):
    """The override route cannot retry (409: no longer pending); the watch's next report can."""
    run, approval = await _seed(db_session, default_org.id)
    sent: list[dict] = []
    outage = {"on": True}

    async def _signal(_name, payload):
        if outage["on"]:
            raise RuntimeError("temporal unreachable")
        sent.append(payload)

    async def _client():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    monkeypatch.setattr("apps.api.services.approval_decisions.get_temporal_client", _client)

    with pytest.raises(HTTPException) as failed:
        await _person_decides(
            "override", run, approval, default_org, "admin", db_session, comment="CAB is down"
        )
    assert failed.value.status_code == 500
    row = await _row(db_session, approval.id)
    assert (row.status, row.decided_by) == (ApprovalStatus.APPROVED, "admin")

    # The ticket is still open: the check carries no verdict, yet delivers the override.
    outage["on"] = False
    result = await _report(db_session, approval.id, _check())

    assert (result.status, result.applied) == (ApprovalStatus.APPROVED, False)
    assert sent == [
        {
            "approval_id": str(approval.id),
            "decision": "approve",
            "actor": "admin",
            "comment": row.decision_comment,
        }
    ]
    assert sorted(e.event_type for e in await _audit(db_session, approval.id)) == [
        "approval.approved",
        "approval.signal_failed",
    ]
    await _report(db_session, approval.id, _check())
    assert len(sent) == 1


async def test_a_delivered_override_is_not_sent_again(db_session, default_org, signals, provider):
    run, approval = await _seed(db_session, default_org.id)

    await _person_decides("override", run, approval, default_org, "admin", db_session)
    await _report(db_session, approval.id, _check())

    assert len(signals) == 1


async def test_an_internal_approval_has_nothing_to_override(db_session, default_org, signals):
    run, approval = await _seed(db_session, default_org.id, external=False)

    with pytest.raises(HTTPException) as refused:
        await _person_decides("override", run, approval, default_org, "admin", db_session)

    assert refused.value.status_code == 409
    assert (await _row(db_session, approval.id)).status == ApprovalStatus.PENDING


async def test_an_approver_still_decides_an_internal_approval(db_session, default_org, signals):
    run, approval = await _seed(db_session, default_org.id, external=False)

    result = await _person_decides("approvals", run, approval, default_org, "approver", db_session)

    assert result.status == ApprovalStatus.APPROVED
    [entry] = await _audit(db_session, approval.id)
    assert "override" not in entry.details_json


# ============================================================
# Providers and flow validation
# ============================================================


async def test_the_providers_are_listed_for_the_editor(provider):
    listed = await approvals_router.list_approval_provider_descriptions()

    fake = next(p for p in listed if p.id == PROVIDER)
    assert fake.title == "Fake Ticketing"
    assert fake.secret_fields == ["token"]
    assert fake.supports_options is True
    assert (fake.default_poll_interval_seconds, fake.min_poll_interval_seconds) == (120, 30)
    assert fake.config_schema["properties"]["project"]["type"] == "string"


def _approval_flow(external: dict) -> dict:
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {
                    "id": "gate",
                    "type": "approval",
                    "name": "Gate",
                    "handler": "control.approval",
                    "params": {"title": "Change window", "external": external},
                },
                {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "gate"},
                {"source": "gate", "source_outcome": "approved", "target": "end"},
            ],
            "start_node_id": "start",
        }
    }


def test_a_flow_naming_an_unknown_provider_does_not_commit():
    errors = _control_flow_commit_errors(
        _approval_flow({"provider": "no-such-provider", "config": {}})
    )
    assert errors == [
        "Node 'gate': external.provider: unknown approval provider 'no-such-provider'"
    ]


def test_the_legacy_config_field_is_checked_as_the_worker_reads_it():
    """The worker overlays ``params`` on ``config``: settings under ``config`` are checked too."""
    flow = _approval_flow({"provider": "no-such-provider", "config": {}})
    gate = flow["graph"]["nodes"][1]
    gate["config"] = {"external": gate["params"].pop("external")}
    assert _control_flow_commit_errors(flow) == [
        "Node 'gate': external.provider: unknown approval provider 'no-such-provider'"
    ]


@pytest.mark.parametrize("valid_under", ["params", "config"])
def test_params_external_wins_over_config_external(provider, valid_under):
    """With both set, the check reads ``params.external``, as the worker does."""
    valid = {"provider": PROVIDER, "config": {"project": "OPS"}}
    invalid = {"provider": PROVIDER, "config": {}}
    flow = _approval_flow(valid if valid_under == "params" else invalid)
    gate = flow["graph"]["nodes"][1]
    gate["config"] = {"external": invalid if valid_under == "params" else valid}

    errors = _control_flow_commit_errors(flow)

    if valid_under == "params":
        assert errors == []
    else:
        assert errors == ["Node 'gate': external.config.project: required"]


def test_the_provider_check_sees_a_decision_nodes_options(provider, monkeypatch):
    """The provider gets the node's kind and options, so it can refuse a map that picks none."""
    seen: list[dict] = []

    def validate_config(self, config: dict) -> list[str]:
        seen.append(config)
        info = config["_approval"]
        known = {o["id"] for o in info["options"]}
        return [] if config.get("pick") in known else ["pick: names no option of the decision"]

    monkeypatch.setattr(_FakeProvider, "validate_config", validate_config)
    flow = _approval_flow({"provider": PROVIDER, "config": {"project": "OPS", "pick": "now"}})
    gate = flow["graph"]["nodes"][1]
    gate.update(type="decision", handler="control.decision", options=OPTIONS)
    flow["graph"]["edges"][1:] = [
        {"source": "gate", "source_outcome": f"case:{o['id']}", "target": "end"} for o in OPTIONS
    ]

    assert _control_flow_commit_errors(flow) == []
    assert seen[-1]["_approval"] == {"kind": "decision", "options": OPTIONS}

    gate["params"]["external"]["config"]["pick"] = "never"
    assert _control_flow_commit_errors(flow) == [
        "Node 'gate': external.config.pick: names no option of the decision"
    ]


def test_the_provider_sees_the_same_options_at_commit_and_at_run_time(provider, monkeypatch):
    """Ids become strings, labels fall back to ids, and options without an id drop out."""
    from apps.worker.flow_activities import approval_watch_params

    seen: list[dict] = []

    def validate_config(self, config: dict) -> list[str]:
        seen.append(config["_approval"])
        return []

    monkeypatch.setattr(_FakeProvider, "validate_config", validate_config)
    options = [
        {"id": "now", "label": "Upgrade now", "color": "green"},
        {"id": 7},
        {"label": "No id"},
        "not an option",
    ]
    external = {"provider": PROVIDER, "config": {"project": "OPS"}}

    assert validate_external_approval(external, kind="decision", options=options) == []
    at_run = approval_watch_params(external, "a1", "decision", options)["approval"]
    assert seen[-1] == at_run
    assert at_run["options"] == [
        {"id": "now", "label": "Upgrade now"},
        {"id": "7", "label": "7"},
    ]


_JIRA_CONFIG = {
    "url": "https://example.atlassian.net",
    "issue_key": "OPS-1",
    "username": "ops@example.com",
    "api_token": "secret:jira/token",
}


@pytest.mark.parametrize(
    ("option_statuses", "expected"),
    [
        ({"Approved": "now"}, []),
        ({"Approved": "{{ inputs.pick }}"}, []),
        (
            {"Approved": "gone"},
            [
                "external.config.option_statuses names options the decision does not have: "
                "gone (it has later, now)"
            ],
        ),
        (
            {},
            [
                "external.config.a decision node needs option_statuses: "
                "which status picks which option"
            ],
        ),
    ],
)
def test_the_pinned_jira_provider_checks_a_decisions_option_map(option_statuses, expected):
    """The installed Jira plugin refuses, at commit, a map that could never pick an option."""
    external = {"provider": "jira", "config": {**_JIRA_CONFIG, "option_statuses": option_statuses}}
    assert validate_external_approval(external, kind="decision", options=OPTIONS) == expected


_SERVICENOW_CONFIG = {
    "url": "https://example.service-now.com",
    "change": "CHG0030001",
    "username": "hegemony.integration",
    "password": "secret:servicenow/password",
}


@pytest.mark.parametrize(
    ("option_states", "expected"),
    [
        ({"-2": "now", "4": "later"}, []),
        ({"-2": "{{ inputs.pick }}"}, []),
        (
            {"-2": "gone"},
            [
                "external.config.option_states names options the decision does not have: "
                "gone (it has later, now)"
            ],
        ),
        (
            {},
            ["external.config.a decision node needs option_states: which state picks which option"],
        ),
    ],
)
def test_the_pinned_servicenow_provider_checks_a_decisions_option_map(option_states, expected):
    """The installed ServiceNow plugin refuses, at commit, a map that could never pick an option."""
    external = {
        "provider": "servicenow",
        "config": {**_SERVICENOW_CONFIG, "option_states": option_states},
    }
    assert validate_external_approval(external, kind="decision", options=OPTIONS) == expected


def test_the_pinned_servicenow_provider_takes_a_change_from_a_run_input():
    """A change created by hand can be named on the run form: the template is checked later."""
    external = {
        "provider": "servicenow",
        "config": {**_SERVICENOW_CONFIG, "change": "{{ inputs.change_ref }}"},
    }
    assert validate_external_approval(external, kind="approval", options=[]) == []


class _StrictConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str


class _StrictProvider(BaseApprovalProvider):
    """The SDK's default ``validate_config`` on a model that forbids unknown keys."""

    provider_id = "strict-ticketing"
    config_model = _StrictConfig
    supports_options = True

    async def check(self, config, ctx):  # pragma: no cover - never called here
        raise NotImplementedError


def test_a_strict_provider_is_not_refused_over_the_hosts_own_key():
    """Older SDKs validate the whole dict: ``_approval`` must not fail a valid flow."""
    register_approval_provider_class(_StrictProvider)
    try:
        flow = _approval_flow({"provider": "strict-ticketing", "config": {"project": "OPS"}})
        assert _control_flow_commit_errors(flow) == []

        flow = _approval_flow(
            {"provider": "strict-ticketing", "config": {"project": "OPS", "other": 1}}
        )
        assert _control_flow_commit_errors(flow) == [
            "Node 'gate': external.config.other: Extra inputs are not permitted"
        ]
    finally:
        unregister_approval_provider("strict-ticketing")


def test_a_flow_with_a_provider_commits_once_its_settings_are_valid(provider):
    assert (
        _control_flow_commit_errors(
            _approval_flow({"provider": PROVIDER, "config": {"project": "OPS"}})
        )
        == []
    )
    assert _control_flow_commit_errors(_approval_flow({"provider": PROVIDER, "config": {}})) == [
        "Node 'gate': external.config.project: required"
    ]
