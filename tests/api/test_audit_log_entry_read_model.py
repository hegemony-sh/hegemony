# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the audit entry read model (``AuditLogEntry``).

Rows written before ``resource_name`` existed get a display name derived from
their recorded state; a stored name always wins; the single-entry route 404s
on an unknown id.
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException

from apps.api.models import AuditLog as AuditLogModel
from apps.api.routers.audit_log import get_audit_log
from apps.api.schemas import AuditLogEntry
from tests.tenancy_helpers import DEFAULT_ORG_CTX


def _row(**overrides) -> AuditLogModel:
    values = {
        "id": uuid4(),
        "ts": datetime.now(UTC),
        "event_type": "entity.updated",
        "actor_sub": "sub-1",
        "actor_username": "alice",
        "resource_type": "device",
        "resource_id": str(uuid4()),
        "action": "update",
        "outcome": "success",
        "details_json": {},
    }
    values.update(overrides)
    return AuditLogModel(**values)


def test_resource_name_is_derived_from_recorded_state_when_absent():
    entry = AuditLogEntry.model_validate(
        _row(details_json={"before": {"name": "old"}, "after": {"name": "edge-1"}})
    )
    assert entry.resource_name == "edge-1"

    entry = AuditLogEntry.model_validate(_row(details_json={"before": {"hostname": "h1"}}))
    assert entry.resource_name == "h1"


def test_stored_resource_name_wins_over_derivation():
    entry = AuditLogEntry.model_validate(
        _row(resource_name="stored", details_json={"after": {"name": "derived"}})
    )
    assert entry.resource_name == "stored"


def test_no_name_anywhere_stays_none_and_auth_method_round_trips():
    entry = AuditLogEntry.model_validate(_row(details_json={}, actor_auth_method="pat"))
    assert entry.resource_name is None
    assert entry.actor_auth_method == "pat"
    assert AuditLogEntry.model_validate(_row(details_json=None)).resource_name is None


@pytest.mark.asyncio
async def test_get_audit_log_unknown_id_is_404(db_session):
    with pytest.raises(HTTPException) as excinfo:
        await get_audit_log(audit_id=uuid4(), org=DEFAULT_ORG_CTX, db=db_session)
    assert excinfo.value.status_code == 404
