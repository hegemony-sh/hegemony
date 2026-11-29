# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The one-time instance bootstrap import leaves an audit entry."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from apps.api.audit_context import bind_audit_context, system_audit_context
from apps.api.models import AuditLog
from apps.api.schemas_config_exchange import ConfigExchangePlanCounts
from apps.api.services.startup_bootstrap import (
    BOOTSTRAP_ACTOR,
    BOOTSTRAP_LAYOUT,
    BOOTSTRAP_TRANSPORT,
    _record_bootstrap_run,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "outcome"), [("success", "success"), ("noop", "success"), ("failed", "failure")]
)
async def test_bootstrap_run_is_recorded(db_session, status, outcome):
    with bind_audit_context(system_audit_context("bootstrap")):
        correlation_id = await _record_bootstrap_run(
            db_session,
            started_at=datetime.now(UTC),
            status=status,
            counts=ConfigExchangePlanCounts(),
            summary={"sites": {"created": 1}},
            files=[{"name": "10-sites.yaml", "bytes": 12}],
            content_sha256="ab" * 32,
            warnings=[],
            errors=["boom"] if status == "failed" else [],
        )
        await db_session.commit()

    row = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.event_type == "config_exchange.import")
        )
    ).scalar_one()
    assert row.action == "import"
    assert row.outcome == outcome
    assert row.resource_type == "config_exchange"
    assert row.resource_id == correlation_id
    assert row.org_id is None
    assert row.actor_sub == BOOTSTRAP_ACTOR
    assert row.actor_auth_method == "system"
    details = row.details_json
    assert details["status"] == status
    assert details["layout"] == BOOTSTRAP_LAYOUT
    assert details["transport"] == BOOTSTRAP_TRANSPORT
    assert details["files"] == [{"name": "10-sites.yaml", "bytes": 12}]
    assert details["content_sha256"] == "ab" * 32
    assert details["errors"] == (["boom"] if status == "failed" else [])
