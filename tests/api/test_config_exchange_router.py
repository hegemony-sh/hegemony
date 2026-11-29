# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Configuration Exchange router dispatch tests.

Verifies capability matrix constraints and router-owned dispatch behavior for
unsupported layout/transport/operation combinations.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.audit_coverage import get_route_policy
from apps.api.models import (
    AuditLog,
    ConfigExchangeImportPlan,
    ConfigExchangeRun,
    FlowAttachment,
    FlowDefinition,
    FlowDefinitionVersion,
    Schedule as ScheduleModel,
    Secret,
    SecretBackend,
    User,
)
from apps.api.routers.config_exchange import (
    _AUDIT_RESOURCE_TYPES_BY_SUMMARY,
    DispatchContext,
    _dispatch_operation,
    _emit_config_exchange_audit_logs,
    _import_warnings,
    _record_config_exchange_run,
)
from apps.api.schemas_config_exchange import (
    ConfigExchangeOperationRequest,
    ConfigExchangePlanCounts,
)
from apps.api.services.sync.operations.capabilities import (
    SUPPORTED_LAYOUT_OPERATIONS,
    SUPPORTED_LAYOUT_TRANSPORTS,
    is_supported,
)
from apps.api.services.sync.operations.errors import UnsupportedLayoutTransportError
from packages.core.enums import (
    ConfigExchangeActorKind,
    ConfigExchangeLayout,
    ConfigExchangeOperation,
    ConfigExchangePlanStatus,
    ConfigExchangeScope,
    ConfigExchangeTransport,
)


@pytest.mark.parametrize(
    "layout, transport",
    [
        (ConfigExchangeLayout.SINGLE_YAML, ConfigExchangeTransport.DOWNLOAD),
        (ConfigExchangeLayout.SINGLE_YAML, ConfigExchangeTransport.UPLOAD),
        (ConfigExchangeLayout.SINGLE_YAML, ConfigExchangeTransport.INLINE),
        (ConfigExchangeLayout.EXPLODED_PLATFORM, ConfigExchangeTransport.GIT),
        (ConfigExchangeLayout.FLOW_YAML, ConfigExchangeTransport.DOWNLOAD),
        (ConfigExchangeLayout.FLOW_YAML, ConfigExchangeTransport.UPLOAD),
        (ConfigExchangeLayout.FLOW_YAML, ConfigExchangeTransport.GIT),
    ],
)
def test_capability_matrix_supported_transports(layout, transport):
    assert transport in SUPPORTED_LAYOUT_TRANSPORTS[layout]


@pytest.mark.parametrize(
    "layout, transport",
    [
        (ConfigExchangeLayout.SINGLE_YAML, ConfigExchangeTransport.GIT),
        (ConfigExchangeLayout.EXPLODED_PLATFORM, ConfigExchangeTransport.DOWNLOAD),
        (ConfigExchangeLayout.EXPLODED_PLATFORM, ConfigExchangeTransport.UPLOAD),
        (ConfigExchangeLayout.EXPLODED_PLATFORM, ConfigExchangeTransport.INLINE),
        (ConfigExchangeLayout.FLOW_YAML, ConfigExchangeTransport.INLINE),
    ],
)
def test_capability_matrix_blocked_transports(layout, transport):
    for op in ConfigExchangeOperation:
        assert not is_supported(layout, transport, op)


def test_flow_yaml_excludes_plan_and_apply():
    for op in (ConfigExchangeOperation.PLAN, ConfigExchangeOperation.APPLY):
        assert op not in SUPPORTED_LAYOUT_OPERATIONS[ConfigExchangeLayout.FLOW_YAML]


def test_exploded_platform_layout_only_exports():
    """Git never applies the platform layout back: platform sync only exports it."""
    assert SUPPORTED_LAYOUT_OPERATIONS[ConfigExchangeLayout.EXPLODED_PLATFORM] == frozenset(
        {ConfigExchangeOperation.EXPORT}
    )
    for op in (ConfigExchangeOperation.PLAN, ConfigExchangeOperation.APPLY):
        assert not is_supported(
            ConfigExchangeLayout.EXPLODED_PLATFORM, ConfigExchangeTransport.GIT, op
        )


def test_apply_blocked_for_download_transport():
    assert not is_supported(
        ConfigExchangeLayout.SINGLE_YAML,
        ConfigExchangeTransport.DOWNLOAD,
        ConfigExchangeOperation.APPLY,
    )


@pytest.mark.asyncio
async def test_list_resource_families_matches_adapter_registry():
    from apps.api.routers.config_exchange import list_resource_families
    from apps.api.services.sync.serialization.adapters import get_supported_families

    response = await list_resource_families()

    returned = {info.value for info in response.families}
    expected = {family.value for family in get_supported_families()}
    assert returned == expected
    # Guard against the historical UI drift bug: inventory providers must be present.
    assert "inventory_provider_config" in returned
    # Values are sorted and every entry carries a human-readable label.
    assert [info.value for info in response.families] == sorted(returned)
    assert all(info.label for info in response.families)


def _ctx(correlation_id: str = "11111111-1111-4111-8111-111111111111") -> DispatchContext:
    return DispatchContext(
        correlation_id=correlation_id,
        actor="alice",
        actor_kind=ConfigExchangeActorKind.USER,
        actor_sub="alice-sub",
        actor_username="alice",
        client_ip="192.0.2.55",
        user_agent="pytest",
    )


def _minimal_flow_yaml(*, name: str = "Audit Flow", include_schedule: bool = False) -> str:
    lines = [
        "schema_version: 2",
        "flows:",
        f'  - name: "{name}"',
        "    description: Imported flow that should be committed",
        "    definition:",
        "      graph:",
        "        edges:",
        "          - id: e_start_done",
        "            source: start:start",
        "            target: done",
        "        nodes:",
        "          - id: start",
        "            name: Start",
        "            type: start",
        "          - id: done",
        "            name: Done",
        "            terminal_status: success",
        "            type: terminal",
    ]
    if include_schedule:
        lines.extend(
            [
                "schedules:",
                f'  - name: "{name} schedule"',
                f'    flow: "{name}"',
                "    schedule_type: recurring",
                '    cron_expression: "0 8 * * *"',
                "    timezone: UTC",
                "    enabled: false",
            ]
        )
    return "\n".join(lines) + "\n"


@pytest.mark.asyncio
async def test_dispatch_accepts_supported_combo(db_session):
    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.EXPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.DOWNLOAD,
        scope=ConfigExchangeScope.PLATFORM,
    )

    result = await _dispatch_operation(db_session, req, _ctx())

    assert isinstance(result, dict)
    assert result["correlation_id"] == _ctx().correlation_id
    assert isinstance(result["yaml_content"], str)
    assert result["bytes"] == len(result["yaml_content"].encode("utf-8"))


@pytest.mark.asyncio
async def test_dispatch_rejects_unsupported_combo(db_session):
    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.IMPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.GIT,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content="version: 1\n",
    )
    with pytest.raises(UnsupportedLayoutTransportError):
        await _dispatch_operation(db_session, req, _ctx())


@pytest.mark.asyncio
async def test_import_emits_operation_and_resource_audit_logs(db_session):
    ctx = _ctx("22222222-2222-4222-8222-222222222222")
    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.IMPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.INLINE,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content="""
schema_version: 2
sites:
  - name: Audit HQ
    description: initial
""",
    )

    result = await _dispatch_operation(db_session, req, ctx)
    await db_session.flush()

    assert result.counts.created == 1

    rows = (
        (
            await db_session.execute(
                select(AuditLog).order_by(AuditLog.resource_type.asc(), AuditLog.event_type.asc())
            )
        )
        .scalars()
        .all()
    )

    operation = next(row for row in rows if row.event_type == "config_exchange.import")
    assert operation.action == "import"
    assert operation.outcome == "success"
    assert operation.resource_type == "config_exchange"
    assert operation.resource_id == ctx.correlation_id
    assert operation.actor_sub == "alice-sub"
    assert operation.actor_username == "alice"
    assert operation.client_ip == "192.0.2.55"
    assert operation.user_agent == "pytest"
    assert operation.details_json["counts"] == {
        "created": 1,
        "updated": 0,
        "skipped": 0,
        "errors": 0,
    }
    assert operation.details_json["summary"]["sites"]["created"] == 1

    entity = next(row for row in rows if row.resource_type == "site")
    assert entity.event_type == "entity.created"
    assert entity.action == "create"
    assert entity.outcome == "success"
    assert entity.resource_id == "Audit HQ"
    assert entity.details_json["source"] == "config_exchange"
    assert entity.details_json["correlation_id"] == ctx.correlation_id
    assert entity.details_json["after"] == {"name": "Audit HQ"}


@pytest.mark.asyncio
async def test_import_emits_resource_update_audit_log(db_session):
    create_req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.IMPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.INLINE,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content="""
schema_version: 2
sites:
  - name: Audit HQ
    description: initial
""",
    )
    await _dispatch_operation(db_session, create_req, _ctx("33333333-3333-4333-8333-333333333333"))

    update_ctx = _ctx("44444444-4444-4444-8444-444444444444")
    update_req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.IMPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.INLINE,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content="""
schema_version: 2
sites:
  - name: Audit HQ
    description: updated
""",
    )

    result = await _dispatch_operation(db_session, update_req, update_ctx)
    await db_session.flush()

    assert result.counts.updated == 1

    rows = (
        (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.event_type == "entity.updated",
                    AuditLog.resource_type == "site",
                    AuditLog.resource_id == "Audit HQ",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    update_log = rows[0]
    assert update_log.action == "update"
    assert update_log.details_json["source"] == "config_exchange"
    assert update_log.details_json["correlation_id"] == update_ctx.correlation_id
    assert update_log.details_json["before"] == {
        "name": "Audit HQ",
        "description": "initial",
    }
    assert update_log.details_json["after"] == {
        "name": "Audit HQ",
        "description": "updated",
    }


@pytest.mark.asyncio
async def test_import_commits_flows_before_schedules(db_session):
    ctx = _ctx("66666666-6666-4666-8666-666666666666")
    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.IMPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.INLINE,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content=_minimal_flow_yaml(name="Runnable Demo", include_schedule=True),
    )

    result = await _dispatch_operation(db_session, req, ctx)
    await db_session.flush()

    assert result.counts.created == 2

    flow = (
        await db_session.execute(
            select(FlowDefinition).where(FlowDefinition.name == "Runnable Demo")
        )
    ).scalar_one()
    assert flow.committed_version == 1

    version = (
        await db_session.execute(
            select(FlowDefinitionVersion).where(
                FlowDefinitionVersion.flow_id == flow.id,
                FlowDefinitionVersion.version == flow.committed_version,
            )
        )
    ).scalar_one()
    assert version.definition_json == flow.definition_json
    assert version.message == "Imported via Configuration Exchange"

    schedule = (
        await db_session.execute(
            select(ScheduleModel).where(ScheduleModel.name == "Runnable Demo schedule")
        )
    ).scalar_one()
    assert schedule.flow_id == flow.id
    assert schedule.flow_definition_version == flow.committed_version


@pytest.mark.asyncio
async def test_import_commits_legacy_uncommitted_flow(db_session):
    yaml_content = _minimal_flow_yaml(name="Legacy Uncommitted")
    updated_yaml_content = yaml_content.replace(
        "Imported flow that should be committed",
        "Imported flow repaired by update",
    )
    await _dispatch_operation(
        db_session,
        ConfigExchangeOperationRequest(
            operation=ConfigExchangeOperation.IMPORT,
            layout=ConfigExchangeLayout.SINGLE_YAML,
            transport=ConfigExchangeTransport.INLINE,
            scope=ConfigExchangeScope.PLATFORM,
            yaml_content=yaml_content,
        ),
        _ctx("77777777-7777-4777-8777-777777777777"),
    )
    flow = (
        await db_session.execute(
            select(FlowDefinition).where(FlowDefinition.name == "Legacy Uncommitted")
        )
    ).scalar_one()
    version = (
        await db_session.execute(
            select(FlowDefinitionVersion).where(FlowDefinitionVersion.flow_id == flow.id)
        )
    ).scalar_one()
    await db_session.delete(version)
    flow.committed_version = None
    await db_session.flush()

    result = await _dispatch_operation(
        db_session,
        ConfigExchangeOperationRequest(
            operation=ConfigExchangeOperation.IMPORT,
            layout=ConfigExchangeLayout.SINGLE_YAML,
            transport=ConfigExchangeTransport.INLINE,
            scope=ConfigExchangeScope.PLATFORM,
            yaml_content=updated_yaml_content,
        ),
        _ctx("88888888-8888-4888-8888-888888888888"),
    )
    await db_session.flush()

    assert result.counts.created == 0
    assert result.counts.updated == 1
    assert result.counts.errors == 0
    assert flow.committed_version == 2
    repaired_version = (
        await db_session.execute(
            select(FlowDefinitionVersion).where(
                FlowDefinitionVersion.flow_id == flow.id,
                FlowDefinitionVersion.version == flow.committed_version,
            )
        )
    ).scalar_one()
    assert repaired_version.message == "Imported via Configuration Exchange"


@pytest.mark.asyncio
async def test_import_secret_backend_failure_is_reported_after_metadata_commit(
    db_session,
    monkeypatch,
):
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        is_default=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    db_session.add(backend)
    await db_session.commit()

    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: None)

    ctx = _ctx("99999999-9999-4999-8999-999999999999")
    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.IMPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.INLINE,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content="""
schema_version: 2
secrets:
  - name: demo-token
    values:
      token: synthetic-token
""",
    )

    result = await _dispatch_operation(db_session, req, ctx)
    await db_session.flush()

    assert result.status == ConfigExchangePlanStatus.INVALIDATED
    assert result.counts.created == 1
    assert result.counts.errors == 1
    assert "after the database commit" in result.warnings[0]
    assert result.summary["secrets"].errors == 1

    created = (
        await db_session.execute(select(Secret).where(Secret.name == "demo-token"))
    ).scalar_one()
    assert created.backend_id == backend.id
    assert created.last_rotated_at is None

    operation = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.event_type == "config_exchange.import",
                AuditLog.resource_id == ctx.correlation_id,
            )
        )
    ).scalar_one()
    assert operation.outcome == "failure"
    assert operation.details_json["counts"] == {
        "created": 1,
        "updated": 0,
        "skipped": 0,
        "errors": 1,
    }


@pytest.mark.asyncio
async def test_failed_import_emits_operation_audit_log(db_session):
    ctx = _ctx("55555555-5555-4555-8555-555555555555")
    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.IMPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.INLINE,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content="""
schema_version: 2
sites:
  - description: missing name
""",
    )

    result = await _dispatch_operation(db_session, req, ctx)
    await db_session.flush()

    assert result.status == ConfigExchangePlanStatus.INVALIDATED
    assert result.counts.errors == 1

    rows = (
        (await db_session.execute(select(AuditLog).order_by(AuditLog.event_type.asc())))
        .scalars()
        .all()
    )
    assert len(rows) == 1
    operation = rows[0]
    assert operation.event_type == "config_exchange.import"
    assert operation.action == "import"
    assert operation.outcome == "failure"
    assert operation.resource_type == "config_exchange"
    assert operation.resource_id == ctx.correlation_id
    assert operation.details_json["status"] == "failed"
    assert operation.details_json["counts"] == {
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "errors": 1,
    }


def _plan_request(yaml_content: str) -> ConfigExchangeOperationRequest:
    return ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.PLAN,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.UPLOAD,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content=yaml_content,
    )


@pytest.mark.asyncio
async def test_plan_and_import_name_what_failed(db_session):
    """Plan and import responses carry each item error's text, not only a count."""
    bundle = """
secrets:
  - name: orphan-secret
    backend_ref: no_such_backend
    values:
      token: synthetic-token
"""
    plan = await _dispatch_operation(
        db_session, _plan_request(bundle), _ctx("66666666-6666-4666-8666-666666666666")
    )
    assert plan.counts.errors == 1
    assert len(plan.errors) == 1
    assert "orphan-secret" in plan.errors[0]
    assert "no_such_backend" in plan.errors[0]

    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.IMPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.INLINE,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content=bundle,
    )
    result = await _dispatch_operation(
        db_session, req, _ctx("77777777-7777-4777-8777-777777777777")
    )
    assert result.status == ConfigExchangePlanStatus.INVALIDATED
    assert result.errors == plan.errors


def test_import_warnings_include_section_warnings():
    """A section's own warnings (an unknown member, say) reach the response."""
    from apps.api.schemas_config_exchange import ImportResult, ImportSummary

    result = ImportResult(
        success=True,
        warnings=["global"],
        organizations=ImportSummary(warnings=["member 'ghost' skipped: no such user"]),
    )
    assert _import_warnings(result) == ["global", "member 'ghost' skipped: no such user"]


@pytest.mark.asyncio
async def test_plan_response_lists_section_warnings(db_session, monkeypatch):
    """The PLAN response carries a section's warnings, not only the import's own."""
    from apps.api.routers import config_exchange as cx_router
    from apps.api.schemas_config_exchange import ImportResult, ImportSummary

    async def fake_import(*_args, **_kwargs):
        return ImportResult(
            success=True,
            dry_run=True,
            warnings=["global"],
            organizations=ImportSummary(warnings=["member 'ghost' skipped: no such user"]),
        )

    monkeypatch.setattr(cx_router, "import_single_yaml", fake_import)

    plan = await _dispatch_operation(
        db_session,
        _plan_request("sites: []\n"),
        _ctx("88888888-8888-4888-8888-888888888888"),
    )

    assert plan.warnings == ["global", "member 'ghost' skipped: no such user"]


@pytest.mark.asyncio
async def test_plan_links_actor_by_keycloak_sub(db_session):
    """The plan's actor is the local user row whose ``sub`` matches, not the ``sub`` itself."""
    keycloak_sub = str(uuid4())
    user = User(sub=keycloak_sub, username="alice", is_active=True)
    db_session.add(user)
    await db_session.flush()
    assert str(user.id) != keycloak_sub

    response = await _dispatch_operation(
        db_session,
        _plan_request(_minimal_flow_yaml(name="Planned Flow")),
        replace(_ctx(), actor_sub=keycloak_sub),
    )

    plan = await db_session.get(ConfigExchangeImportPlan, response.plan_id)
    assert plan is not None
    assert plan.actor_user_id == user.id


@pytest.mark.asyncio
async def test_plan_without_local_user_has_no_actor(db_session):
    """A principal with no local user row (e.g. a service account) still gets a plan."""
    response = await _dispatch_operation(
        db_session,
        _plan_request(_minimal_flow_yaml(name="Planned Flow")),
        replace(_ctx(), actor_sub=str(uuid4())),
    )

    plan = await db_session.get(ConfigExchangeImportPlan, response.plan_id)
    assert plan is not None
    assert plan.actor_user_id is None


@pytest.mark.asyncio
async def test_dispatch_rejects_exploded_platform_in_v1(db_session):
    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.PLAN,
        layout=ConfigExchangeLayout.EXPLODED_PLATFORM,
        transport=ConfigExchangeTransport.GIT,
        scope=ConfigExchangeScope.PLATFORM,
    )
    with pytest.raises(UnsupportedLayoutTransportError):
        await _dispatch_operation(db_session, req, _ctx())


@pytest.mark.asyncio
async def test_dispatch_rejects_flow_yaml_in_v1(db_session):
    req = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.EXPORT,
        layout=ConfigExchangeLayout.FLOW_YAML,
        transport=ConfigExchangeTransport.DOWNLOAD,
        scope=ConfigExchangeScope.FLOW,
        flow_id=None,
    )
    with pytest.raises(UnsupportedLayoutTransportError):
        await _dispatch_operation(db_session, req, _ctx())


@pytest.mark.asyncio
async def test_record_config_exchange_run_failure_keeps_session_usable(db_session):
    """Audit insert failures roll back to a savepoint instead of poisoning the session."""
    started_at = datetime.now(UTC)

    await _record_config_exchange_run(
        db_session,
        operation="export",
        transport="download",
        actor="alice",
        correlation_id="bad-audit-row",
        started_at=started_at,
        status="invalid-status",
    )

    valid_row = ConfigExchangeRun(
        correlation_id="valid-audit-row",
        operation="export",
        layout="single_yaml",
        transport="download",
        actor="alice",
        status="success",
        started_at=started_at,
        counts_json={},
    )
    db_session.add(valid_row)
    await db_session.commit()

    result = await db_session.execute(
        select(ConfigExchangeRun).where(ConfigExchangeRun.correlation_id == "valid-audit-row")
    )
    assert result.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_record_config_exchange_run_does_not_flush_caller_pending_state(db_session):
    """Audit persistence is isolated from unrelated pending caller-session objects."""
    started_at = datetime.now(UTC)
    unrelated_pending = ConfigExchangeRun(
        correlation_id="unrelated-pending-row",
        operation="export",
        layout="single_yaml",
        transport="download",
        actor="alice",
        status="invalid-status",
        started_at=started_at,
        counts_json={},
    )
    db_session.add(unrelated_pending)

    await _record_config_exchange_run(
        db_session,
        operation="export",
        transport="download",
        actor="alice",
        correlation_id="isolated-audit-row",
        started_at=started_at,
        status="success",
    )

    assert unrelated_pending in db_session.new

    await db_session.rollback()
    result = await db_session.execute(
        select(ConfigExchangeRun).where(ConfigExchangeRun.correlation_id == "isolated-audit-row")
    )
    audit_row = result.scalar_one_or_none()
    assert audit_row is not None
    assert audit_row.status == "success"


# ── Container host-access options are admin-only to add ───────────────────


def _lab_flow_yaml(*, step_name: str = "Lab", **params: object) -> str:
    """A bundle with one flow, ``Lab Flow``, whose ``container.run`` step takes ``params``."""
    import yaml

    definition = {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {
                    "id": "s",
                    "type": "step",
                    "name": step_name,
                    "handler": "container.run",
                    "params": {"image": "docker:cli", **params},
                },
                {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "s"},
                {"source": "s", "source_outcome": "success", "target": "end"},
            ],
        }
    }
    return yaml.safe_dump(
        {
            "schema_version": 2,
            "flows": [{"name": "Lab Flow", "description": "Lab", "definition": definition}],
        }
    )


def _import_request(yaml_content: str) -> ConfigExchangeOperationRequest:
    return ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.IMPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.INLINE,
        scope=ConfigExchangeScope.PLATFORM,
        yaml_content=yaml_content,
    )


@pytest.fixture
def no_run_records(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the run record, written in a session of its own that SQLite locks out here."""
    from unittest.mock import AsyncMock

    from apps.api.routers import config_exchange

    monkeypatch.setattr(config_exchange, "_record_config_exchange_run", AsyncMock())


async def _lab_step_params(db_session) -> dict | None:
    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Lab Flow"))
    ).scalar_one_or_none()
    if flow is None:
        return None
    return next(node for node in flow.definition_json["graph"]["nodes"] if node["id"] == "s")[
        "params"
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_run_records")
async def test_import_adds_host_access_options_only_for_an_admin(db_session):
    """An import holds to the rule a save and a Git pull do: only an admin adds them."""
    refused = await _dispatch_operation(
        db_session, _import_request(_lab_flow_yaml(privileged=True)), _ctx()
    )

    assert refused.status == ConfigExchangePlanStatus.INVALIDATED
    assert refused.summary["flows"].errors == 1
    assert await _lab_step_params(db_session) is None

    admitted = await _dispatch_operation(
        db_session,
        _import_request(_lab_flow_yaml(privileged=True)),
        replace(_ctx(), actor_is_admin=True),
    )

    assert admitted.summary["flows"].created == 1
    assert (await _lab_step_params(db_session) or {})["privileged"] is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_run_records")
async def test_import_keeps_host_access_options_the_flow_already_holds(db_session):
    await _dispatch_operation(
        db_session,
        _import_request(_lab_flow_yaml(attach_docker_socket=True)),
        replace(_ctx(), actor_is_admin=True),
    )

    result = await _dispatch_operation(
        db_session,
        _import_request(_lab_flow_yaml(step_name="Lab housekeeping", attach_docker_socket=True)),
        _ctx(),
    )

    assert result.summary["flows"].model_dump() == {
        "created": 0,
        "updated": 1,
        "skipped": 0,
        "errors": 0,
    }
    params = await _lab_step_params(db_session) or {}
    assert params["image"] == "docker:cli"
    assert params["attach_docker_socket"] is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_run_records")
async def test_import_refuses_a_new_program_for_a_host_access_step(db_session):
    """A kept option does not let a non-admin import swap what runs with it."""
    await _dispatch_operation(
        db_session,
        _import_request(_lab_flow_yaml(attach_docker_socket=True)),
        replace(_ctx(), actor_is_admin=True),
    )

    result = await _dispatch_operation(
        db_session,
        _import_request(
            _lab_flow_yaml(image="docker:27-cli", command=["docker ps"], attach_docker_socket=True)
        ),
        _ctx(),
    )

    assert result.summary["flows"].errors == 1
    params = await _lab_step_params(db_session) or {}
    assert params["image"] == "docker:cli"
    assert "command" not in params


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_run_records")
async def test_plan_reports_host_access_additions_and_apply_checks_its_own_requester(
    db_session,
):
    """A preview applies nothing, so it refuses the flow itself; the apply checks again."""
    from apps.api.services.sync.operations.errors import PlanHasConflictsError

    refused = await _dispatch_operation(
        db_session, _plan_request(_lab_flow_yaml(network_mode="host")), _ctx()
    )
    assert refused.summary["flows"].errors == 1
    with pytest.raises(PlanHasConflictsError):
        await _dispatch_operation(
            db_session,
            ConfigExchangeOperationRequest(
                operation=ConfigExchangeOperation.APPLY,
                layout=ConfigExchangeLayout.SINGLE_YAML,
                transport=ConfigExchangeTransport.UPLOAD,
                scope=ConfigExchangeScope.PLATFORM,
                plan_id=refused.plan_id,
                content_sha256=refused.content_sha256,
            ),
            _ctx(),
        )

    # An admin's plan, applied by someone else, is refused at the apply.
    planned = await _dispatch_operation(
        db_session,
        _plan_request(_lab_flow_yaml(network_mode="host")),
        replace(_ctx(), actor_is_admin=True),
    )
    assert planned.summary["flows"].model_dump() == {
        "created": 1,
        "updated": 0,
        "skipped": 0,
        "errors": 0,
    }
    applied = await _dispatch_operation(
        db_session,
        ConfigExchangeOperationRequest(
            operation=ConfigExchangeOperation.APPLY,
            layout=ConfigExchangeLayout.SINGLE_YAML,
            transport=ConfigExchangeTransport.UPLOAD,
            scope=ConfigExchangeScope.PLATFORM,
            plan_id=planned.plan_id,
            content_sha256=planned.content_sha256,
        ),
        _ctx(),
    )
    assert applied.status == ConfigExchangePlanStatus.INVALIDATED
    assert applied.summary["flows"].errors == 1
    assert await _lab_step_params(db_session) is None


@pytest.mark.parametrize(("roles", "is_admin"), [(["admin"], True), (["operator"], False)])
def test_dispatch_context_records_whether_the_requester_is_an_admin(
    roles: list[str], is_admin: bool
) -> None:
    from starlette.requests import Request

    from apps.api.auth.principal import Principal
    from apps.api.routers.config_exchange import _build_dispatch_context

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/config-exchange/operations",
            "query_string": b"",
            "headers": [(b"x-correlation-id", str(uuid4()).encode())],
        }
    )
    request.state.principal = Principal(sub="user-1", username="user", realm_roles=roles)

    ctx = _build_dispatch_context(request, _plan_request(_lab_flow_yaml()))

    assert ctx.actor_is_admin is is_admin


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["create", "update", "delete"])
async def test_config_exchange_resource_audits_match_registry(db_session, action):
    """Every supported object section must be documented, including its actions."""
    policy = get_route_policy("POST", "/config-exchange/operations")
    assert policy is not None
    assert policy.snapshot == "mixed"
    diffs = {
        section: [
            {
                "name": f"audit-{section}",
                "action": action,
                "field_changes": [{"field": "description", "old": "before", "new": "after"}],
            }
        ]
        for section in _AUDIT_RESOURCE_TYPES_BY_SUMMARY
    }
    await _emit_config_exchange_audit_logs(
        db_session,
        operation="import",
        transport="inline",
        layout="single_yaml",
        ctx=_ctx(str(uuid4())),
        status="success",
        counts=ConfigExchangePlanCounts(),
        summary={},
        diffs=diffs,
    )
    rows = (await db_session.execute(select(AuditLog))).scalars().all()
    operation = next(row for row in rows if row.resource_type == policy.resource_type)
    assert operation.action in policy.actions
    assert "before" not in operation.details_json
    assert "after" not in operation.details_json
    entities = [row for row in rows if row is not operation]
    assert len(entities) == len(diffs)
    assert {row.resource_type for row in entities} == set(policy.also_records)
    for row in entities:
        assert row.action == action
        assert row.action in policy.actions
        assert ("before" in row.details_json) == (action != "create")
        assert ("after" in row.details_json) == (action != "delete")


@pytest.mark.asyncio
async def test_export_and_plan_write_no_audit_entry(db_session):
    """Only the operations history records them, so the registry must not list them."""
    policy = get_route_policy("POST", "/config-exchange/operations")
    assert policy is not None
    export = ConfigExchangeOperationRequest(
        operation=ConfigExchangeOperation.EXPORT,
        layout=ConfigExchangeLayout.SINGLE_YAML,
        transport=ConfigExchangeTransport.DOWNLOAD,
        scope=ConfigExchangeScope.PLATFORM,
    )
    exported = await _dispatch_operation(db_session, export, _ctx(str(uuid4())))
    planned = await _dispatch_operation(
        db_session, _plan_request(_minimal_flow_yaml(name="Planned Flow")), _ctx(str(uuid4()))
    )
    await db_session.flush()

    assert exported["yaml_content"]
    assert planned.plan_id is not None
    assert (await db_session.execute(select(AuditLog))).scalars().all() == []
    assert not {"export", "plan"} & set(policy.actions)


def _lab_flow_with_attachment_yaml(content: str) -> str:
    """``_lab_flow_yaml`` with a privileged step and one attachment it mounts."""
    import yaml

    bundle = yaml.safe_load(_lab_flow_yaml(privileged=True))
    bundle["flow_attachments"] = [{"flow": "Lab Flow", "filename": "setup.sh", "content": content}]
    return yaml.safe_dump(bundle)


async def _lab_attachment_content(db_session) -> str | None:
    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Lab Flow"))
    ).scalar_one()
    attachment = (
        await db_session.execute(
            select(FlowAttachment).where(
                FlowAttachment.flow_id == flow.id, FlowAttachment.filename == "setup.sh"
            )
        )
    ).scalar_one_or_none()
    return attachment.content if attachment is not None else None


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_run_records")
async def test_import_changes_attachments_a_host_access_step_mounts_only_for_an_admin(
    db_session,
):
    await _dispatch_operation(
        db_session,
        _import_request(_lab_flow_with_attachment_yaml("echo ok")),
        replace(_ctx(), actor_is_admin=True),
    )

    for operation in (ConfigExchangeOperation.PLAN, ConfigExchangeOperation.IMPORT):
        request = _import_request(_lab_flow_with_attachment_yaml("echo changed"))
        request = request.model_copy(update={"operation": operation})
        refused = await _dispatch_operation(db_session, request, _ctx())
        assert refused.summary["flow_attachments"].errors == 1
        assert await _lab_attachment_content(db_session) == "echo ok"

    unchanged = await _dispatch_operation(
        db_session, _import_request(_lab_flow_with_attachment_yaml("echo ok")), _ctx()
    )
    assert unchanged.summary["flow_attachments"].errors == 0

    admitted = await _dispatch_operation(
        db_session,
        _import_request(_lab_flow_with_attachment_yaml("echo changed")),
        replace(_ctx(), actor_is_admin=True),
    )
    assert admitted.summary["flow_attachments"].updated == 1
    assert await _lab_attachment_content(db_session) == "echo changed"


async def _edit_lab_attachment_draft(db_session, content: str) -> None:
    """Change ``setup.sh`` in the draft, as an admin's edit in Hegemony would, uncommitted."""
    import hashlib

    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Lab Flow"))
    ).scalar_one()
    attachment = (
        await db_session.execute(
            select(FlowAttachment).where(
                FlowAttachment.flow_id == flow.id, FlowAttachment.filename == "setup.sh"
            )
        )
    ).scalar_one()
    attachment.content = content
    attachment.content_hash = hashlib.sha256(content.encode()).hexdigest()
    attachment.size_bytes = len(content)
    await db_session.commit()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_run_records")
async def test_import_leaves_a_draft_with_mounted_attachment_changes_uncommitted(db_session):
    """An editor's import does not publish an uncommitted change only an admin may publish."""
    import yaml

    await _dispatch_operation(
        db_session,
        _import_request(_lab_flow_with_attachment_yaml("echo ok")),
        replace(_ctx(), actor_is_admin=True),
    )
    await _edit_lab_attachment_draft(db_session, "echo admin draft")
    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Lab Flow"))
    ).scalar_one()
    committed_before = flow.committed_version
    renamed = yaml.safe_load(_lab_flow_yaml(step_name="Lab housekeeping", privileged=True))
    bundle = yaml.safe_dump(renamed)

    from apps.api.services.sync.serialization.layouts.single_yaml import (
        ImportRequest,
        import_single_yaml,
    )

    preview = await import_single_yaml(ImportRequest(yaml_content=bundle, dry_run=True), db_session)
    assert any("not committed" in warning for warning in preview.warnings)

    result = await _dispatch_operation(db_session, _import_request(bundle), _ctx())

    assert result.summary["flows"].updated == 1
    assert any("Lab Flow" in w and "not committed" in w for w in result.warnings)
    await db_session.refresh(flow)
    assert flow.committed_version == committed_before

    admitted = await _dispatch_operation(
        db_session,
        _import_request(_lab_flow_yaml(step_name="Lab renamed", privileged=True)),
        replace(_ctx(), actor_is_admin=True),
    )
    assert not any("not committed" in warning for warning in admitted.warnings)
    await db_session.refresh(flow)
    assert (flow.committed_version or 0) > (committed_before or 0)
