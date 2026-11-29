# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Scheduled platform sync exports are audited like manual ones.

The engine used to emit its ``platform_sync.operation`` entries only when
``trigger_source`` was ``MANUAL``, so everything the scheduler did left no
trace. Now every export is recorded, the trigger is in the details, and the
maintenance job runs as ``system:scheduler``.
"""

import ast
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.audit_context import bind_audit_context, current_audit_context, system_audit_context
from apps.api.models import AuditLog
from apps.api.services.maintenance.jobs import platform_sync_export
from apps.api.services.sync.platform.engine.audit import _emit_sync_operation_audit
from apps.api.services.sync.platform.engine.lease import OperationResult
from packages.core.enums import (
    PlatformSyncRunStatus,
    PlatformSyncTriggerSource,
)
from tests.maintenance.test_platform_sync_jobs import _create_profile, _create_repo

ENGINE_DIR = Path(__file__).resolve().parents[3] / "apps/api/services/sync/platform/engine"


def _is_manual_guard(node: ast.If) -> bool:
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.comparators) != 1:
        return False
    left, right = test.left, test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "trigger_source"
        and isinstance(right, ast.Attribute)
        and right.attr == "MANUAL"
    )


@pytest.mark.parametrize("module", sorted(path.name for path in ENGINE_DIR.glob("*.py")))
def test_no_audit_emit_is_gated_on_a_manual_trigger(module: str):
    tree = ast.parse((ENGINE_DIR / module).read_text())
    guarded = [
        f"{module}:{node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.If)
        and _is_manual_guard(node)
        and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "_emit_sync_operation_audit"
            for body_node in node.body
            for call in ast.walk(body_node)
        )
    ]
    assert guarded == [], f"audit emits gated on a manual trigger: {guarded}"


@pytest.mark.asyncio
async def test_scheduled_operation_entry_names_the_scheduler_and_the_trigger(db_session):
    repo = await _create_repo(db_session)
    profile = await _create_profile(db_session, repo_id=repo.id)

    with bind_audit_context(system_audit_context("scheduler")):
        await _emit_sync_operation_audit(
            db_session,
            action="export",
            outcome="attempt",
            profile=profile,
            run=None,
            trigger_source=PlatformSyncTriggerSource.SCHEDULE,
            actor_sub=None,
            actor_username=None,
            message="schedule export requested",
        )

    row = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.event_type == "platform_sync.operation")
        )
    ).scalar_one()
    assert row.action == "export"
    assert row.outcome == "attempt"
    assert row.resource_type == "platform_sync_profile"
    assert row.resource_id == str(profile.id)
    assert row.resource_name == profile.name
    assert row.org_id == profile.org_id
    assert row.actor_sub == "system:scheduler"
    assert row.actor_username == "system:scheduler"
    assert row.actor_auth_method == "system"
    assert row.details_json["trigger_source"] == "schedule"
    assert row.details_json["operation"] == "export"
    assert row.details_json["message"] == "schedule export requested"


@pytest.mark.asyncio
async def test_scheduled_export_job_runs_as_the_scheduler(db_session, monkeypatch):
    repo = await _create_repo(db_session)
    await _create_profile(db_session, repo_id=repo.id)
    await db_session.commit()
    monkeypatch.setattr(
        platform_sync_export,
        "get_settings",
        lambda: SimpleNamespace(maintenance_platform_sync_batch_size=10),
    )

    seen = []

    async def fake_engine(db, *, profile_id, trigger_source, actor_user_id, requested_by):
        seen.append((trigger_source, current_audit_context.get()))
        return OperationResult(run_id=uuid4(), status=PlatformSyncRunStatus.NOOP, message="noop")

    monkeypatch.setattr(platform_sync_export, "export_profile", fake_engine)

    await platform_sync_export.run(db_session, datetime.now(UTC))

    assert len(seen) == 1
    trigger_source, context = seen[0]
    assert trigger_source == PlatformSyncTriggerSource.SCHEDULE
    assert context is not None
    assert context.actor_sub == "system:scheduler"
    assert context.auth_method is not None and context.auth_method.value == "system"
    assert current_audit_context.get() is None


def test_an_unexpected_exception_is_not_quoted_into_the_entry():
    """An audit entry outlives the incident and travels wherever the log ships.

    A PlatformSyncError's detail is classified text and is passed through; an
    unexpected exception's str() is whatever the failing library put there.
    """
    from apps.api.services.sync.platform.engine.lease import _audit_error_message

    leaked = "could not connect to postgresql://admin:hunter2@db:5432/hegemony"
    message = _audit_error_message(RuntimeError(leaked))
    assert "hunter2" not in message
    assert "RuntimeError" in message, "the entry still names what failed"


def test_no_engine_path_puts_raw_exception_text_in_an_audit_message():
    """A static check, so a new except-block cannot quietly reintroduce it."""
    import ast
    from pathlib import Path as _Path

    engine = _Path("apps/api/services/sync/platform/engine")
    offenders: list[str] = []
    for source in sorted(engine.glob("*.py")):
        tree = ast.parse(source.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                if keyword.arg != "message":
                    continue
                value = keyword.value
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id == "_error_text"
                ):
                    offenders.append(f"{source.name}:{value.lineno}")
    assert offenders == [], f"raw exception text in an audit message: {offenders}"
