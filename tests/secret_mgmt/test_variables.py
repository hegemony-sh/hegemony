# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for DB-backed variables and internal variables endpoint."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException

from apps.api.auth.principal import Principal
from apps.api.models import Variable
from apps.api.routers.internal import get_variables_internal
from apps.api.routers.variables import (
    create_variable,
    delete_variable,
    list_variables,
    permanent_delete_variable,
    restore_variable,
    update_variable,
)
from apps.api.schemas import VariableCreate, VariableUpdate
from tests.tenancy_helpers import DEFAULT_ORG_CTX

pytest_plugins = ["tests.conftest_db"]


@pytest.fixture
def mock_admin_principal() -> Principal:
    return Principal(
        sub="test-admin-123",
        username="admin",
        email="admin@example.com",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest.mark.asyncio
async def test_variables_crud_happy_path(db_session, mock_admin_principal: Principal):
    created = await create_variable(
        request=VariableCreate(name="SMTP_HOST", value="smtp.example.com", description="SMTP host"),
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    assert created.name == "SMTP_HOST"
    assert created.value == "smtp.example.com"

    listed = await list_variables(org=DEFAULT_ORG_CTX, db=db_session)
    assert len(listed) == 1
    assert listed[0].name == "SMTP_HOST"

    updated = await update_variable(
        variable_id=created.id,
        request=VariableUpdate(value="smtp.internal.example.com"),
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    assert updated.value == "smtp.internal.example.com"

    deleted = await delete_variable(
        variable_id=created.id,
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    assert deleted.status == "deleted"

    active_after_delete = await list_variables(
        org=DEFAULT_ORG_CTX, db=db_session, include_deleted=False, deleted_only=False
    )
    deleted_after_delete = await list_variables(
        org=DEFAULT_ORG_CTX, db=db_session, include_deleted=False, deleted_only=True
    )
    all_after_delete = await list_variables(
        org=DEFAULT_ORG_CTX, db=db_session, include_deleted=True, deleted_only=False
    )
    assert len(active_after_delete) == 0
    assert len(deleted_after_delete) == 1
    assert [v.id for v in all_after_delete] == [created.id]

    restored = await restore_variable(
        variable_id=created.id,
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    assert restored.name == "SMTP_HOST"

    await delete_variable(
        variable_id=created.id,
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    permanently_deleted = await permanent_delete_variable(
        variable_id=created.id,
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    assert permanently_deleted.status == "deleted"


@pytest.mark.asyncio
async def test_variables_support_typed_values(db_session, mock_admin_principal: Principal):
    created = await create_variable(
        request=VariableCreate(
            name="TYPED_CONFIG",
            value={"retries": 3, "enabled": True, "threshold": 0.5, "hosts": ["a", "b"]},
            description="typed config",
        ),
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert isinstance(created.value, dict)
    assert created.value["retries"] == 3
    assert created.value["enabled"] is True
    assert created.value["threshold"] == 0.5
    assert created.value["hosts"] == ["a", "b"]


@pytest.mark.asyncio
async def test_internal_variables_endpoint_returns_name_value_map(db_session):
    db_session.add_all(
        [
            Variable(
                id=uuid4(),
                org_id=None,
                name="API_BASE_URL",
                value="https://api.example.com",
                description="Test variable",
                created_at=datetime.now(UTC),
                created_by="tests",
            ),
            Variable(
                id=uuid4(),
                org_id=None,
                name="MAX_RETRIES",
                value=5,
                description="Retry count",
                created_at=datetime.now(UTC),
                created_by="tests-2",
            ),
        ]
    )
    await db_session.commit()

    payload = await get_variables_internal(db=db_session)
    assert payload.variables == {
        "API_BASE_URL": "https://api.example.com",
        "MAX_RETRIES": 5,
    }


@pytest.mark.asyncio
async def test_create_variable_duplicate_name_conflict(db_session, mock_admin_principal: Principal):
    await create_variable(
        request=VariableCreate(name="DUPLICATE_NAME", value="first", description=None),
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    with pytest.raises(HTTPException) as exc:
        await create_variable(
            request=VariableCreate(name="DUPLICATE_NAME", value="second", description=None),
            principal=mock_admin_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Variable with this name already exists"


@pytest.mark.asyncio
async def test_update_variable_rejects_null_value(db_session, mock_admin_principal: Principal):
    created = await create_variable(
        request=VariableCreate(name="NULL_UPDATE", value="initial", description=None),
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    with pytest.raises(HTTPException) as exc:
        await update_variable(
            variable_id=created.id,
            request=VariableUpdate(value=None),
            principal=mock_admin_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Variable value cannot be null"


@pytest.mark.asyncio
async def test_update_variable_rejects_empty_payload(db_session, mock_admin_principal: Principal):
    created = await create_variable(
        request=VariableCreate(name="EMPTY_UPDATE", value="initial", description=None),
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    with pytest.raises(HTTPException) as exc:
        await update_variable(
            variable_id=created.id,
            request=VariableUpdate(),
            principal=mock_admin_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 400
    assert "No fields to update" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_restore_variable_requires_soft_deleted_state(
    db_session, mock_admin_principal: Principal
):
    created = await create_variable(
        request=VariableCreate(name="RESTORE_PRECOND", value="x", description=None),
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    with pytest.raises(HTTPException) as exc:
        await restore_variable(
            variable_id=created.id,
            principal=mock_admin_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Variable is not deleted"


@pytest.mark.asyncio
async def test_permanent_delete_requires_soft_deleted_state(
    db_session, mock_admin_principal: Principal
):
    created = await create_variable(
        request=VariableCreate(name="PERM_PRECOND", value="x", description=None),
        principal=mock_admin_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    with pytest.raises(HTTPException) as exc:
        await permanent_delete_variable(
            variable_id=created.id,
            principal=mock_admin_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 400
    assert "soft-deleted first" in str(exc.value.detail)
