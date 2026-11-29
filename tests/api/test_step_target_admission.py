# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Targets a step's handler does not take, at save, import and validation.

A handler declares the targets its steps take (``targeting``: roles, IP
addresses, more than one role). Saving and importing refuse IP targets on a
handler that takes none and a second role on a handler that takes one; role
targets on a handler that takes no roles are only a validation warning.
"""

from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import FlowDefinition as FlowDefinitionModel
from apps.api.routers.flows import _ensure_known_step_handlers
from apps.api.routers.flows.lifecycle import validate_flow
from apps.api.services.egress_admission import (
    EgressImportError,
    clamp_container_egress_for_import,
)
from hegemony_step_sdk import HandlerTargeting
from tests.tenancy_helpers import DEFAULT_ORG_CTX

IP = {"type": "ip", "addresses": ["192.0.2.10"]}


def _role(name: str) -> dict[str, str]:
    return {"type": "role", "role": name}


def _definition(handler: str, selectors: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {
                    "id": "step-1",
                    "type": "step",
                    "name": "Act",
                    "handler": handler,
                    "target_selectors": selectors,
                    "params": {},
                },
                {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
                {
                    "id": "end-fail",
                    "type": "terminal",
                    "name": "End Fail",
                    "terminal_status": "failure",
                },
            ],
            "edges": [
                {"id": "e1", "source": "start", "source_outcome": "start", "target": "step-1"},
                {"id": "e2", "source": "step-1", "source_outcome": "success", "target": "end"},
                {
                    "id": "e3",
                    "source": "step-1",
                    "source_outcome": "failure",
                    "target": "end-fail",
                },
            ],
        },
    }


class _SingleTargetHandler:
    handler_id = "acme.single_target"
    targeting = HandlerTargeting(roles=True, ips=True, multi_role=False)


@pytest.fixture
def _single_target_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.core.step_handlers import registry

    registry.ensure_handlers_loaded()
    monkeypatch.setitem(
        registry._HANDLER_TYPES,
        _SingleTargetHandler.handler_id,
        registry._type_info_from_class(_SingleTargetHandler),
    )


# ── Saving ───────────────────────────────────────────────────────────────────


def test_save_refuses_ip_targets_on_a_handler_that_takes_none() -> None:
    # netcli.execute declares ips=False.
    with pytest.raises(HTTPException) as exc_info:
        _ensure_known_step_handlers(_definition("netcli.execute", [_role("core"), IP]))

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == (
        "Targets the step's handler does not take: Act: netcli.execute takes no IP targets"
    )


def test_save_accepts_ip_targets_on_a_handler_that_takes_them() -> None:
    _ensure_known_step_handlers(_definition("probe.connectivity", [_role("core"), IP]))


@pytest.mark.usefixtures("_single_target_handler")
def test_save_refuses_a_second_role_on_a_single_target_handler() -> None:
    with pytest.raises(HTTPException) as exc_info:
        _ensure_known_step_handlers(
            _definition("acme.single_target", [_role("core"), _role("edge")])
        )

    assert exc_info.value.status_code == 400
    assert "Act: acme.single_target takes one target role, not 2 (core, edge)" in str(
        exc_info.value.detail
    )


@pytest.mark.usefixtures("_single_target_handler")
def test_save_accepts_one_role_on_a_single_target_handler() -> None:
    # The same role twice is still one role.
    _ensure_known_step_handlers(_definition("acme.single_target", [_role("core"), _role("core")]))


def test_save_accepts_roles_on_a_handler_that_takes_none() -> None:
    """Only a warning: the roles still fill ``{{ device }}`` in the step's settings."""
    _ensure_known_step_handlers(_definition("container.run", [_role("lab_devices")]))


@pytest.mark.asyncio
async def test_save_draft_refuses_ip_targets_on_a_handler_that_takes_none(
    db_session: AsyncSession,
) -> None:
    """The editor's save path refuses them, not only the helper."""
    from apps.api.routers.flow_versions import DraftRequest, save_draft

    flow = FlowDefinitionModel(
        id=uuid4(), name="Draft Flow", description="", definition_json={}, version=1
    )
    db_session.add(flow)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await save_draft(
            flow_id=flow.id,
            request=DraftRequest(definition_json=_definition("shell.execute", [IP])),
            org=DEFAULT_ORG_CTX,
            principal=Principal(sub="user-1", username="user", realm_roles=["admin"]),
            db=db_session,
        )

    assert exc_info.value.status_code == 400
    assert "Act: shell.execute takes no IP targets" in str(exc_info.value.detail)
    await db_session.refresh(flow)
    assert flow.definition_json == {}, "the refused draft must not have been written"


# ── Importing (git pull, bundles, configuration exchange) ────────────────────


def test_import_refuses_ip_targets_on_a_handler_that_takes_none() -> None:
    with pytest.raises(EgressImportError, match="Act: netcli.execute takes no IP targets"):
        clamp_container_egress_for_import(_definition("netcli.execute", [IP]))


@pytest.mark.usefixtures("_single_target_handler")
def test_import_refuses_a_second_role_on_a_single_target_handler() -> None:
    with pytest.raises(EgressImportError, match="takes one target role, not 2"):
        clamp_container_egress_for_import(
            _definition("acme.single_target", [_role("core"), _role("edge")])
        )


def test_import_keeps_roles_on_a_handler_that_takes_none() -> None:
    definition = _definition("container.run", [_role("lab_devices")])

    clamped, reports = clamp_container_egress_for_import(definition)

    assert clamped is definition
    assert reports == []


# ── Flow validation ──────────────────────────────────────────────────────────


async def _validate(db: AsyncSession, definition: dict[str, Any]):
    flow = FlowDefinitionModel(
        id=uuid4(), name=f"flow-{uuid4().hex[:8]}", definition_json=definition, version=1
    )
    db.add(flow)
    await db.commit()
    return await validate_flow(flow.id, db)


@pytest.mark.asyncio
async def test_validation_reports_ip_targets_the_handler_does_not_take(
    db_session: AsyncSession,
) -> None:
    validation = await _validate(db_session, _definition("netcli.execute", [IP]))

    assert validation.valid is False
    assert "Node 'step-1': netcli.execute takes no IP targets" in validation.errors


@pytest.mark.asyncio
async def test_validation_warns_about_roles_on_a_handler_that_takes_none(
    db_session: AsyncSession,
) -> None:
    validation = await _validate(db_session, _definition("container.run", [_role("lab_devices")]))

    assert validation.warnings == [
        "Node 'step-1': container.run takes no target roles; the step's roles still "
        "fill {{ device }} and {{ devices }} in its settings"
    ]
    assert not any("target" in error for error in validation.errors)


@pytest.mark.asyncio
async def test_validation_is_quiet_about_targets_the_handler_takes(
    db_session: AsyncSession,
) -> None:
    validation = await _validate(db_session, _definition("probe.connectivity", [_role("a"), IP]))

    assert not any("target" in message for message in validation.errors + validation.warnings)
