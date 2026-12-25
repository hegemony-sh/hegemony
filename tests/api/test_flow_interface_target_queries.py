# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Device-target fields that carry a query, resolved when the run starts.

Covers:
- parsing: unknown, empty and malformed filters are refused (never widened).
- the compiler and the field type: ``allow_query``, ``query_max_devices`` and a
  query default are checked when the interface is saved.
- run creation: a query becomes the devices it matches in the run's org (plus
  the shared org); no match or too many refuses the run with a 400; the query
  is kept in ``submitted_inputs_json``.
- preview resolve: a query is resolved the same way, errors instead of 400s.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, FlowDefinition, Run
from apps.api.routers.flow_interface import preview_resolve
from apps.api.schemas import (
    CompiledField,
    CompiledInterfaceContract,
    CompiledRow,
    CompiledSection,
    ConditionExpression,
    InterfaceGraph,
    InterfaceNode,
    InterfaceNodeData,
    InterfacePreviewResolveRequest,
)
from apps.api.services.flow_interface import compile_interface_graph, get_registry
from apps.api.services.flow_interface.field_types.core import InventoryDeviceField
from apps.api.services.flow_interface.target_queries import (
    field_allows_query,
    parse_target_query,
    query_limit,
)
from apps.api.services.runs import (
    _prepare_run_request_payload,
    _split_target_fields,
    _stored_query_targets,
    _target_queries_by_role,
)
from packages.core.enums import InterfaceNodeKind

#: Cases the form editor's own checks read too (apps/ui/e2e/form-rule-parity.spec.ts).
_RULE_CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "apps/ui/e2e/fixtures/form-rule-cases.json").read_text(
        encoding="utf-8"
    )
)


def _device(org_id, name, *, platform="ios-xe", tags=None):
    return Device(
        id=uuid4(),
        name=name,
        hostname=name,
        mgmt_host="10.0.0.10",
        mgmt_ips=["10.0.0.10"],
        platform=platform,
        tags=tags or {},
        org_id=org_id,
    )


def _contract(*, allow_query=True, default=None, max_devices=None) -> CompiledInterfaceContract:
    config: dict = {"option_source": {"kind": "inventory.devices"}}
    if allow_query is not None:
        config["allow_query"] = allow_query
    if max_devices is not None:
        config["query_max_devices"] = max_devices
    return CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["fleet"])])],
        fields={
            "fleet": CompiledField(
                type="inventory.device",
                label="Fleet",
                routes_to="related_targets",
                role="fleet",
                multiple=True,
                config=config,
                default_value=default,
            ),
        },
    )


async def _prepare(db_session, run_org_id, *, contract, params):
    return await _prepare_run_request_payload(
        db_session,
        contract=contract,
        related_targets={},
        params=params,
        created_by="schedule",
        user_subject=None,
        user_roles=None,
        run_id=uuid4(),
        flow_id=uuid4(),
        run_org_id=run_org_id,
    )


# ── Parsing ───────────────────────────────────────────────────────────────────


def test_parse_target_query_accepts_the_option_source_values():
    site_id = str(uuid4())
    assert parse_target_query(
        {"query": {"site_id": [site_id], "maintenance_state": "active", "sync_status": "stale"}}
    ) == {"site_id": [site_id], "maintenance_state": "active", "sync_status": "stale"}
    assert parse_target_query({"query": {"site_id": "__null__"}}) == {"site_id": "__null__"}


def test_parse_target_query_keeps_known_filters():
    assert parse_target_query(
        {"query": {"tag.role": ["edge", "core"], "platform": " ios-xe "}}
    ) == {"tag.role": ["edge", "core"], "platform": "ios-xe"}


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"query": {}}, "at least one filter"),
        ({"query": {"hostname": "a"}}, "unknown device query filter"),
        ({"query": {"tag.": "a"}}, "unknown device query filter"),
        ({"query": {"tag.role": ""}}, "non-empty text"),
        ({"query": {"tag.role": []}}, "1 to 100 values"),
        ({"query": {"platform": 3}}, "non-empty text"),
        ({"query": {"platform": "__null__"}}, "cannot be"),
        ({"query": {"site_id": ["__null__"]}}, "cannot be"),
        ({"query": {"site_id": "edge"}}, "takes site ids"),
        ({"query": {"maintenance_state": "sleeping"}}, "is one of"),
        ({"query": {"sync_status": ["active", "gone"]}}, "is one of"),
        ({"query": {"platform": "a"}, "extra": 1}, "and nothing else"),
        ({"query": "platform=a"}, "at least one filter"),
    ],
)
def test_parse_target_query_refuses_what_would_widen_or_break_it(raw, message):
    with pytest.raises(ValueError, match=message):
        parse_target_query(raw)


def test_query_limit_never_exceeds_the_platform_cap():
    field = _contract(max_devices=500).fields["fleet"]
    assert query_limit(field, 100) == 100
    assert query_limit(_contract(max_devices=5).fields["fleet"], 100) == 5
    assert query_limit(_contract().fields["fleet"], 100) == 100


# ── Interface definition ──────────────────────────────────────────────────────


def _graph(*, config: dict, default=None) -> InterfaceGraph:
    section = InterfaceNode(
        id="sec1",
        kind=InterfaceNodeKind.SECTION,
        position_x=0,
        position_y=0,
        data=InterfaceNodeData(label="Targets"),
    )
    field = InterfaceNode(
        id="fld1",
        kind=InterfaceNodeKind.FIELD,
        parent_id="sec1",
        position_x=10,
        position_y=10,
        data=InterfaceNodeData(
            field_id="fleet",
            field_type="inventory.device",
            label="Fleet",
            config={"option_source": {"kind": "inventory.devices"}, "multiple": True, **config},
            default_value=default,
        ),
    )
    return InterfaceGraph(nodes=[section, field], edges=[])


def _errors(problems) -> list[str]:
    return [p.message for p in problems if p.severity == "error"]


def test_compiler_accepts_a_query_default_on_a_field_that_allows_queries():
    contract, problems = compile_interface_graph(
        _graph(config={"allow_query": True}, default={"query": {"tag.role": "edge"}}),
        get_registry(),
    )
    assert _errors(problems) == []
    field = contract.fields["fleet"]
    assert field.default_value == {"query": {"tag.role": "edge"}}
    # The run-time checks read the compiled field's config.
    assert field_allows_query(field)


@pytest.mark.parametrize(
    ("config", "default", "message"),
    [
        ({}, {"query": {"tag.role": "edge"}}, "needs allow_query: true"),
        ({"allow_query": True}, {"query": {"maintenance_state": "sleeping"}}, "is one of"),
        ({"allow_query": True}, {"query": {"hostname": "x"}}, "unknown device query filter"),
        ({"allow_query": "yes"}, None, "allow_query must be true or false"),
        ({"allow_query": True, "query_max_devices": 0}, None, "query_max_devices"),
    ],
)
def test_compiler_refuses_bad_query_settings(config, default, message):
    _, problems = compile_interface_graph(_graph(config=config, default=default), get_registry())
    assert any(message in error for error in _errors(problems)), _errors(problems)


@pytest.mark.parametrize(
    ("config", "default", "ok"),
    [
        *(({"allow_query": True}, c["value"], c["ok"]) for c in _RULE_CASES["device_queries"]),
        *((c["config"], c["default"], c["ok"]) for c in _RULE_CASES["device_query_settings"]),
    ],
)
def test_compiler_agrees_with_the_form_editor_on_queries(config, default, ok):
    _, problems = compile_interface_graph(_graph(config=config, default=default), get_registry())
    assert (_errors(problems) == []) is ok, _errors(problems)


def test_device_field_type_checks_query_settings():
    field_type = InventoryDeviceField()
    assert field_type.validate_definition({"allow_query": True, "query_max_devices": 10}) == []
    assert field_type.validate_definition({"query_max_devices": True}) == [
        "query_max_devices must be a whole number of at least 1"
    ]


# ── Splitting the request ─────────────────────────────────────────────────────


def test_split_records_a_submitted_query_for_its_role():
    queries: dict = {}
    related, params, defaults = _split_target_fields(
        _contract(),
        {},
        {"fleet": {"query": {"tag.role": "edge"}}, "note": "x"},
        include_default_roles=True,
        target_queries=queries,
    )
    assert related == {}
    assert params == {"note": "x"}
    assert defaults == set()
    assert queries == {"fleet": ("fleet", {"tag.role": "edge"})}


def test_split_records_a_query_default():
    queries: dict = {}
    _split_target_fields(
        _contract(default={"query": {"platform": "eos"}}),
        {},
        {},
        target_queries=queries,
    )
    assert queries == {"fleet": ("fleet", {"platform": "eos"})}


def test_split_refuses_a_query_on_a_field_that_does_not_allow_it():
    with pytest.raises(ValueError, match="takes device ids, not a query"):
        _split_target_fields(
            _contract(allow_query=None),
            {},
            {"fleet": {"query": {"tag.role": "edge"}}},
            target_queries={},
        )


def test_split_refuses_a_query_where_the_caller_cannot_resolve_one():
    with pytest.raises(ValueError, match="takes device ids, not a query"):
        _split_target_fields(_contract(), {}, {"fleet": {"query": {"tag.role": "edge"}}})


def test_explicit_related_targets_win_over_a_query_default():
    device_id = uuid4()
    queries: dict = {}
    related, _ = _split_target_fields(
        _contract(default={"query": {"platform": "eos"}}),
        {"fleet": [device_id]},
        {},
        target_queries=queries,
    )
    assert related == {"fleet": [device_id]}
    assert queries == {}


# ── Run creation ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_query_targets_the_matching_devices_of_the_run_org(
    db_session: AsyncSession, default_org, second_org
):
    edge_b = _device(default_org.id, "edge-b", tags={"role": "edge"})
    edge_a = _device(default_org.id, "edge-a", tags={"role": "edge"})
    core = _device(default_org.id, "core-1", tags={"role": "core"})
    foreign = _device(second_org.id, "edge-foreign", tags={"role": "edge"})
    db_session.add_all([edge_b, edge_a, core, foreign])
    await db_session.commit()

    related, params, devices, _, submitted, _ = await _prepare(
        db_session,
        default_org.id,
        contract=_contract(),
        params={"fleet": {"query": {"tag.role": "edge"}}},
    )

    assert related == {"fleet": [edge_a.id, edge_b.id]}
    assert set(devices) == {edge_a.id, edge_b.id}
    assert "fleet" not in params
    assert submitted["fleet"] == {"query": {"tag.role": "edge"}}
    assert _target_queries_by_role(_contract(), submitted) == {"fleet": {"tag.role": "edge"}}


@pytest.mark.asyncio
async def test_query_default_is_resolved_at_each_run(db_session: AsyncSession, default_org):
    contract = _contract(default={"query": {"platform": "eos"}})
    first = _device(default_org.id, "eos-1", platform="eos")
    db_session.add(first)
    await db_session.commit()
    related, *_ = await _prepare(db_session, default_org.id, contract=contract, params={})
    assert related == {"fleet": [first.id]}

    second = _device(default_org.id, "eos-2", platform="eos")
    db_session.add(second)
    await db_session.commit()
    related, *_ = await _prepare(db_session, default_org.id, contract=contract, params={})
    assert related == {"fleet": [first.id, second.id]}


@pytest.mark.asyncio
async def test_query_that_matches_nothing_refuses_the_run(
    db_session: AsyncSession, default_org, second_org
):
    # The only match is in another org, so for this run it matches nothing.
    db_session.add(_device(second_org.id, "edge-foreign", tags={"role": "edge"}))
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await _prepare(
            db_session,
            default_org.id,
            contract=_contract(),
            params={"fleet": {"query": {"tag.role": "edge"}}},
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Target field 'fleet': the device query matched no devices"


@pytest.mark.asyncio
async def test_query_that_matches_too_many_refuses_the_run(db_session: AsyncSession, default_org):
    db_session.add_all(
        [_device(default_org.id, f"edge-{i}", tags={"role": "edge"}) for i in range(3)]
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await _prepare(
            db_session,
            default_org.id,
            contract=_contract(max_devices=2),
            params={"fleet": {"query": {"tag.role": "edge"}}},
        )
    assert exc_info.value.status_code == 400
    assert "matched 3 devices, more than the 2" in exc_info.value.detail


@pytest.mark.asyncio
async def test_query_on_a_field_without_allow_query_refuses_the_run(
    db_session: AsyncSession, default_org
):
    with pytest.raises(HTTPException) as exc_info:
        await _prepare(
            db_session,
            default_org.id,
            contract=_contract(allow_query=None),
            params={"fleet": {"query": {"tag.role": "edge"}}},
        )
    assert exc_info.value.status_code == 400
    assert "takes device ids, not a query" in exc_info.value.detail


@pytest.mark.asyncio
async def test_query_with_a_malformed_value_refuses_the_run(db_session: AsyncSession, default_org):
    with pytest.raises(HTTPException) as exc_info:
        await _prepare(
            db_session,
            default_org.id,
            contract=_contract(),
            params={"fleet": {"query": {"maintenance_state": "sleeping"}}},
        )
    assert exc_info.value.status_code == 400
    assert "device query filter 'maintenance_state' is one of" in exc_info.value.detail


@pytest.mark.asyncio
async def test_query_skips_soft_deleted_devices(db_session: AsyncSession, default_org):
    from datetime import UTC, datetime

    live = _device(default_org.id, "edge-live", tags={"role": "edge"})
    gone = _device(default_org.id, "edge-gone", tags={"role": "edge"})
    gone.deleted_at = datetime.now(UTC)
    db_session.add_all([live, gone])
    await db_session.commit()

    related, *_ = await _prepare(
        db_session,
        default_org.id,
        contract=_contract(),
        params={"fleet": {"query": {"tag.role": "edge"}}},
    )
    assert related == {"fleet": [live.id]}


def _two_queries_contract(*, spare_visible_when=None) -> CompiledInterfaceContract:
    def queried(role, default, visible_when=None):
        return CompiledField(
            type="inventory.device",
            label=role,
            routes_to="related_targets",
            role=role,
            multiple=True,
            config={"option_source": {"kind": "inventory.devices"}, "allow_query": True},
            default_value=default,
            visible_when=visible_when,
        )

    return CompiledInterfaceContract(
        sections=[
            CompiledSection(
                id="s", title="S", rows=[CompiledRow(field_ids=["mode", "fleet", "spare"])]
            )
        ],
        fields={
            "mode": CompiledField(type="core.text", label="Mode"),
            "fleet": queried("fleet", {"query": {"tag.role": "edge"}}),
            "spare": queried("spare", {"query": {"tag.role": "spare"}}, spare_visible_when),
        },
    )


@pytest.mark.asyncio
async def test_query_of_a_hidden_field_does_not_refuse_the_run(
    db_session: AsyncSession, default_org
):
    edge = _device(default_org.id, "edge-1", tags={"role": "edge"})
    db_session.add(edge)
    await db_session.commit()
    # "spare" matches no device, but it is shown only in advanced mode.
    contract = _two_queries_contract(
        spare_visible_when=ConditionExpression(field_id="mode", operator="eq", value="advanced")
    )

    related, *_ = await _prepare(
        db_session, default_org.id, contract=contract, params={"mode": "basic"}
    )
    assert related == {"fleet": [edge.id]}

    with pytest.raises(HTTPException) as exc_info:
        await _prepare(db_session, default_org.id, contract=contract, params={"mode": "advanced"})
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Target field 'spare': the device query matched no devices"


@pytest.mark.asyncio
async def test_queries_together_stay_within_the_run_target_cap(
    db_session: AsyncSession, default_org, monkeypatch
):
    from packages.core.settings import get_settings

    db_session.add_all(
        [_device(default_org.id, f"edge-{i}", tags={"role": "edge"}) for i in range(2)]
        + [_device(default_org.id, f"spare-{i}", tags={"role": "spare"}) for i in range(2)]
    )
    await db_session.commit()
    # Each query matches 2 devices, within the cap of 3; together they match 4.
    monkeypatch.setattr(get_settings(), "inventory_max_run_targets", 3)

    with pytest.raises(HTTPException) as exc_info:
        await _prepare(db_session, default_org.id, contract=_two_queries_contract(), params={})
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "the run would target 4 devices, more than the 3 allowed"

    monkeypatch.setattr(get_settings(), "inventory_max_run_targets", 4)
    related, *_ = await _prepare(
        db_session, default_org.id, contract=_two_queries_contract(), params={}
    )
    assert sum(len(ids) for ids in related.values()) == 4


@pytest.mark.asyncio
async def test_a_child_run_replay_keeps_the_targets_its_query_resolved_to(
    db_session: AsyncSession, default_org
):
    first = _device(default_org.id, "edge-a", tags={"role": "edge"})
    db_session.add(first)
    await db_session.commit()
    params = {"fleet": {"query": {"tag.role": "edge"}}}
    related, _, _, _, submitted, _ = await _prepare(
        db_session, default_org.id, contract=_contract(), params=params
    )
    child = Run(
        related_targets_json={role: [str(i) for i in ids] for role, ids in related.items()},
        submitted_inputs_json=submitted,
    )
    stored = _stored_query_targets(child, _contract())
    assert stored == {"fleet": ({"tag.role": "edge"}, [first.id])}

    # The inventory changes before the parent step retries.
    db_session.add(_device(default_org.id, "edge-b", tags={"role": "edge"}))
    await db_session.commit()

    async def replay(replayed):
        return await _prepare_run_request_payload(
            db_session,
            contract=_contract(),
            related_targets={},
            params=params,
            created_by="child",
            user_subject=None,
            user_roles=None,
            run_id=uuid4(),
            flow_id=uuid4(),
            run_org_id=default_org.id,
            replay_query_targets=replayed,
        )

    # Same query: the child's own targets, so the replay matches the run.
    assert (await replay(stored))[0] == {"fleet": [first.id]}
    # A different query is a different request and is resolved anew.
    other = {"fleet": ({"tag.role": "core"}, [first.id])}
    assert len((await replay(other))[0]["fleet"]) == 2


# ── Preview resolve ───────────────────────────────────────────────────────────


async def _flow_with_query_field(db_session: AsyncSession, org_id) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name=f"query-preview-{uuid4().hex[:8]}",
        org_id=org_id,
        definition_json={
            "form": _graph(config={"allow_query": True}).model_dump(mode="json"),
        },
        version=1,
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()
    return flow


@pytest.mark.asyncio
async def test_preview_resolves_a_query_to_the_matching_devices(
    db_session: AsyncSession, default_org
):
    edge = _device(default_org.id, "edge-1", tags={"role": "edge"})
    db_session.add(edge)
    await db_session.commit()
    flow = await _flow_with_query_field(db_session, default_org.id)

    response = await preview_resolve(
        flow_id=flow.id,
        body=InterfacePreviewResolveRequest(
            submitted_values={"fleet": {"query": {"tag.role": "edge"}}}
        ),
        principal=SimpleNamespace(sub="preview-user", all_roles=[]),
        org=SimpleNamespace(org_id=default_org.id),
        db=db_session,
    )

    assert response.errors == []
    assert response.related_targets == {"fleet": [str(edge.id)]}


@pytest.mark.asyncio
async def test_preview_reports_a_query_that_matches_nothing(db_session: AsyncSession, default_org):
    flow = await _flow_with_query_field(db_session, default_org.id)

    response = await preview_resolve(
        flow_id=flow.id,
        body=InterfacePreviewResolveRequest(
            submitted_values={"fleet": {"query": {"tag.role": "nowhere"}}}
        ),
        principal=SimpleNamespace(sub="preview-user", all_roles=[]),
        org=SimpleNamespace(org_id=default_org.id),
        db=db_session,
    )

    assert "Field 'fleet': the device query matched no devices" in response.errors
    assert response.related_targets == {"fleet": []}


def test_the_compiler_does_not_load_the_inventory_services() -> None:
    """Flow validation outside the API imports the compiler without any plugin SDK.

    A tool that validates flow bundles against a Hegemony checkout installs no
    inventory plugin SDK; the device-query resolver loads the option source only when it
    runs, so importing the compiler must not pull the inventory services in.
    """
    code = (
        "import sys\n"
        "import apps.api.services.flow_interface.compiler\n"
        "loaded = [m for m in ('apps.api.services.inventory', 'hegemony_inventory_sdk') if m in sys.modules]\n"
        "assert not loaded, loaded\n"
        "print('ok')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
