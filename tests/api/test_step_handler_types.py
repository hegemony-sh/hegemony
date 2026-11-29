# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the step-handler-types endpoint and handler config validation.

Mirrors ``tests/api/test_settings_secret_backend_types.py`` for the analogous
secret-backend-types route. The endpoint replaces the hand-maintained
``handlerSchemas.ts``: the flow editor renders each handler's config form from
``config_schema`` served here.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.main import app
from apps.api.models import FlowDefinition
from apps.api.routers.flows.handler_types import get_step_handler_types
from apps.api.routers.flows.lifecycle import (
    _step_handler_config_errors,
    _step_timeout_warnings,
    validate_flow,
)

#: The committed step-handler catalog. `task docs:verify-fixtures` holds it to a
#: live dump of the installed wheels, and a pin bump regenerates it, so it is the
#: reviewed list of handlers the endpoint must serve -- kept once, not copied here.
FIXTURE = Path(__file__).resolve().parents[2] / "apps/ui/e2e/fixtures/step-handler-types.json"
_FIXTURE_ITEMS = json.loads(FIXTURE.read_text(encoding="utf-8"))["items"]
EXPECTED_VISIBLE = {item["handler_id"] for item in _FIXTURE_ITEMS if not item["hidden"]}
EXPECTED_HIDDEN = {item["handler_id"] for item in _FIXTURE_ITEMS if item["hidden"]}


def test_the_fixture_is_a_real_catalog() -> None:
    """An empty or mangled fixture would make the comparisons below vacuous."""
    assert EXPECTED_VISIBLE, f"{FIXTURE} lists no visible handler"
    assert not EXPECTED_VISIBLE & EXPECTED_HIDDEN
    assert len(EXPECTED_VISIBLE | EXPECTED_HIDDEN) == len(_FIXTURE_ITEMS), "duplicate handler ids"


@pytest.mark.asyncio
async def test_step_handler_types_returns_all_registered_handlers() -> None:
    response = await get_step_handler_types()

    by_id = {item.handler_id: item for item in response.items}
    assert set(by_id) == EXPECTED_VISIBLE | EXPECTED_HIDDEN
    assert {i for i, item in by_id.items() if item.hidden} == EXPECTED_HIDDEN
    # control.approval and control.pause are engine-level node types, never handlers
    assert "control.approval" not in by_id
    assert "control.pause" not in by_id


@pytest.mark.asyncio
async def test_endpoint_wins_over_the_flow_id_catch_all_route() -> None:
    """Served over the real app, not a direct function call.

    ``GET /flows/{flow_id}`` lives in the same router tree; Starlette matches in
    registration order, so if lifecycle registered first this path would 422 on
    the UUID parse and the editor's step picker would render empty.
    """
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/flows/step-handler-types")

    assert response.status_code == 200, response.text
    payload = response.json()
    handler_ids = {item["handler_id"] for item in payload["items"]}
    assert handler_ids == EXPECTED_VISIBLE | EXPECTED_HIDDEN


@pytest.mark.asyncio
async def test_step_handler_types_metadata_and_schemas() -> None:
    response = await get_step_handler_types()

    for item in response.items:
        assert item.supported_kinds, item.handler_id
        # JSON-serializable end to end (no mappingproxy leftovers from the frozen registry)
        json.dumps(item.config_schema)
        json.dumps(item.default_config)
        if not item.hidden:
            assert item.display_name != item.handler_id, item.handler_id
            assert item.category, item.handler_id
            assert item.config_schema.get("properties"), item.handler_id

    execute = next(i for i in response.items if i.handler_id == "netcli.execute")
    assert execute.targeting.roles is True
    assert execute.targeting.ips is False
    commands = execute.config_schema["properties"]["commands"]
    assert commands["x_widget"] == "commands"

    container = next(i for i in response.items if i.handler_id == "container.run")
    assert container.targeting.roles is False
    assert container.config_schema["properties"]["image"]


@pytest.mark.asyncio
async def test_check_type_options_are_injected_from_the_probe_registry() -> None:
    """check_type is registry-driven: the endpoint fills its enum from installed probes.

    probe.connectivity offers every installed probe; monitor.connectivity is
    additionally intersected with MonitorCheckId (its check ids persist in
    enum-typed API/DB columns).
    """
    from packages.core import probes as probe_registry
    from packages.core.enums import MonitorCheckId

    response = await get_step_handler_types()
    by_id = {item.handler_id: item for item in response.items}
    all_probes = sorted(probe_registry.list_probe_ids())
    assert all_probes, "no probes registered — the probe wheel should be installed for tests"

    probe_prop = by_id["probe.connectivity"].config_schema["properties"]["check_type"]
    assert probe_prop["x_options_source"] == "probes"
    assert sorted(probe_prop["enum"]) == all_probes  # injected, not a hardcoded Literal

    enum_values = {member.value for member in MonitorCheckId}
    monitor_prop = by_id["monitor.connectivity"].config_schema["properties"]["check_type"]
    assert monitor_prop["x_options_source"] == "monitor_checks"
    assert sorted(monitor_prop["enum"]) == [p for p in all_probes if p in enum_values]


def test_validate_rejects_unknown_registry_driven_option() -> None:
    """x_options_source fields are validated at save time against the registry."""
    node = {"params": {"check_type": "tcp_bogus", "port": 22}}  # mistyped check
    errors = _step_handler_config_errors("n1", "probe.connectivity", node)
    assert errors and "tcp_bogus" in errors[0] and "available option" in errors[0]

    # Valid value passes; absent value falls back to the model default.
    assert (
        _step_handler_config_errors(
            "n1", "probe.connectivity", {"params": {"check_type": "tcp_connect"}}
        )
        == []
    )
    assert _step_handler_config_errors("n1", "monitor.connectivity", {"params": {}}) == []


def test_validate_rejects_unknown_handler() -> None:
    errors = _step_handler_config_errors("n1", "acme.bogus", {"params": {}})
    assert errors == ["Node 'n1': Unknown handler 'acme.bogus'"]


def test_validate_accepts_known_handler_with_valid_config() -> None:
    node = {"params": {"commands": ["show version"]}}
    assert _step_handler_config_errors("n1", "netcli.execute", node) == []


def test_validate_flags_invalid_config_via_config_model() -> None:
    # container.run reads params only; image is required by its config model
    node = {"params": {"command": ["echo hi"]}, "config": {"image": "ignored:latest"}}
    errors = _step_handler_config_errors("n1", "container.run", node)
    assert errors and "image" in errors[0]


@pytest.mark.parametrize(
    ("handler", "params"),
    [
        # A boolean, whole numbers and a fixed choice: the handler reads the
        # rendered text as the setting's type when the step runs.
        ("container.run", {"image": "alpine:3", "cache_image": "{{ inputs.cache }}"}),
        ("probe.wait_reachable", {"max_wait_seconds": "{{ inputs.wait }}"}),
        ("probe.http", {"method": "{{ inputs.method }}", "attempts": "{{ inputs.n }}"}),
        ("monitor.connectivity", {"port": "{{ inputs.port }}"}),
        ("shell.execute", {"commands": ["uptime"], "fail_fast": "{{ inputs.ff }}"}),
        (
            "flow.run",
            {
                "flow_id": "3fbb61f4-6a3e-4a8b-9a1e-000000000000",
                "version": "{{ inputs.v }}",
                "field_mappings": {},
                "target_mappings": {},
            },
        ),
        # A text setting with a format of its own, checked with its default.
        (
            "tf.plan",
            {"source_dir": "terraform", "state": "ephemeral", "lock_timeout": "{{ inputs.t }}"},
        ),
    ],
)
def test_validation_takes_a_template_in_a_single_value_setting(
    handler: str, params: dict[str, Any]
) -> None:
    assert _step_handler_config_errors("n1", handler, {"params": params}) == []


@pytest.mark.parametrize(
    ("handler", "params", "fragment"),
    [
        # One template filling a list renders to text, which the step refuses too.
        ("shell.execute", {"commands": "{{ inputs.commands }}"}, "commands"),
        # Host-access options are admitted before rendering: they must be written out.
        ("container.run", {"image": "alpine:3", "privileged": "{{ inputs.p }}"}, "privileged"),
        # Not a template: still checked as written.
        ("probe.wait_reachable", {"max_wait_seconds": "soon"}, "max_wait_seconds"),
    ],
)
def test_validation_still_reports_what_fails_when_the_step_runs(
    handler: str, params: dict[str, Any], fragment: str
) -> None:
    errors = _step_handler_config_errors("n1", handler, {"params": params})
    assert any(fragment in error for error in errors), errors


def test_validate_merges_config_under_params_for_regular_handlers() -> None:
    # flow.notify requires destination_id; provided via config (params overlay empty)
    node = {"config": {"destination_id": "dest-1"}, "params": {}}
    assert _step_handler_config_errors("n1", "flow.notify", node) == []
    assert _step_handler_config_errors("n1", "flow.notify", {"params": {}})


@pytest.fixture
def own_limit_handler() -> Iterator[str]:
    """Register a handler that declares its own time limit field."""
    from packages.core.step_handlers import registry as step_handler_registry

    class OwnLimitHandler:
        handler_id = "acme.ownlimit"
        supported_kinds = ("ACTION",)
        default_timeout_seconds = 900
        run_timeout_field = "timeout_seconds"
        run_timeout_margin_seconds = 90

        def validate_config(self, config: dict) -> list[str]:
            return []

    step_handler_registry.register_handler_class(OwnLimitHandler)
    try:
        yield OwnLimitHandler.handler_id
    finally:
        step_handler_registry._HANDLER_TYPES.pop(OwnLimitHandler.handler_id, None)


@pytest.mark.asyncio
async def test_step_handler_types_serve_timeout_metadata(own_limit_handler: str) -> None:
    response = await get_step_handler_types()
    by_id = {item.handler_id: item for item in response.items}

    own_limit = by_id[own_limit_handler]
    assert own_limit.default_timeout_seconds == 900
    assert own_limit.run_timeout_field == "timeout_seconds"
    assert own_limit.run_timeout_margin_seconds == 90

    assert by_id["tf.apply"].default_timeout_seconds == 3600
    # Handlers without the attributes get the defaults.
    execute = by_id["netcli.execute"]
    assert execute.default_timeout_seconds is None
    assert execute.run_timeout_field is None
    assert execute.run_timeout_margin_seconds == 60


def test_validation_warns_when_the_override_is_shorter_than_the_own_limit(
    own_limit_handler: str,
) -> None:
    node = {"policy": {"timeout_sec": 330}, "params": {"timeout_seconds": 1800}}

    assert _step_timeout_warnings("n1", own_limit_handler, node) == [
        "Node 'n1': the timeout override (330 s) is shorter than 'timeout_seconds' plus "
        "90 s, so the step's timeout is raised to 1890 s"
    ]


@pytest.mark.parametrize(
    "node",
    [
        {"policy": {"timeout_sec": 1890}, "params": {"timeout_seconds": 1800}},
        {"policy": {}, "params": {"timeout_seconds": 1800}},
        {"params": {"timeout_seconds": 1800}},
        {"policy": {"timeout_sec": 330}, "params": {"timeout_seconds": "{{ params.t }}"}},
        {"policy": {"timeout_sec": 330}, "params": {}},
    ],
)
def test_validation_does_not_warn_without_a_shorter_override(
    own_limit_handler: str, node: dict
) -> None:
    assert _step_timeout_warnings("n1", own_limit_handler, node) == []


def test_validation_warns_when_the_flow_default_cuts_a_long_handler_short(
    own_limit_handler: str,
) -> None:
    """The flow default replaces the handler default; say so when it is shorter."""
    assert _step_timeout_warnings("n1", "flow.run", {}, 300) == [
        "Node 'n1': the flow's default step timeout (300 s) is shorter than the flow.run "
        "handler's own default (7200 s), so the step is stopped after 300 s; set the "
        "step's timeout override to give it longer"
    ]
    # The step's own time limit raises the timeout, but not to the default.
    node = {"params": {"timeout_seconds": 400}}
    assert _step_timeout_warnings("n1", own_limit_handler, node, 300) == [
        "Node 'n1': the flow's default step timeout (300 s) is shorter than the "
        "acme.ownlimit handler's own default (900 s), so the step is stopped after 490 s; "
        "set the step's timeout override to give it longer"
    ]


@pytest.mark.parametrize(
    ("handler", "node", "flow_timeout"),
    [
        # An override is the step's own choice.
        ("flow.run", {"policy": {"timeout_sec": 300}}, 300),
        # No flow default, or one at least the handler default.
        ("flow.run", {}, None),
        ("flow.run", {}, 7200),
        ("flow.run", {}, 0),
        ("flow.run", {}, True),
        # The own time limit raises the timeout past the handler default.
        ("acme.ownlimit", {"params": {"timeout_seconds": 1800}}, 300),
        # No declared default to cut short.
        ("netcli.execute", {}, 30),
        ("acme.bogus", {}, 30),
    ],
)
def test_validation_does_not_warn_when_the_flow_default_is_long_enough(
    own_limit_handler: str, handler: str, node: dict, flow_timeout: object
) -> None:
    assert _step_timeout_warnings("n1", handler, node, flow_timeout) == []


def test_validation_does_not_warn_for_handlers_without_an_own_limit() -> None:
    node = {"policy": {"timeout_sec": 30}, "params": {"timeout_seconds": 1800}}

    assert _step_timeout_warnings("n1", "netcli.execute", node) == []
    assert _step_timeout_warnings("n1", "acme.bogus", node) == []


@pytest.mark.asyncio
async def test_validate_flow_reports_the_timeout_warning(
    own_limit_handler: str, db_session: AsyncSession
) -> None:
    step = {
        "id": "job",
        "type": "step",
        "name": "Job",
        "handler": own_limit_handler,
        "params": {"timeout_seconds": 1800},
        "policy": {"timeout_sec": 330},
    }
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            step,
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "job"},
            {"id": "e2", "source": "job", "source_outcome": "success", "target": "end"},
        ],
        "start_node_id": "start",
    }
    flow = FlowDefinition(
        id=uuid4(),
        name="timeout-flow",
        definition_json={"version": "2.0", "inputs": {}, "graph": graph},
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is True, validation.errors
    assert any("raised to 1890 s" in warning for warning in validation.warnings)


@pytest.mark.asyncio
async def test_validate_flow_reports_a_flow_default_shorter_than_the_handler_default(
    own_limit_handler: str, db_session: AsyncSession
) -> None:
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            {"id": "job", "type": "step", "name": "Job", "handler": own_limit_handler},
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "job"},
            {"id": "e2", "source": "job", "source_outcome": "success", "target": "end"},
        ],
        "start_node_id": "start",
    }
    flow = FlowDefinition(
        id=uuid4(),
        name="flow-default-timeout",
        definition_json={
            "version": "2.0",
            "inputs": {},
            "graph": graph,
            "step_timeout_seconds": 300,
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is True, validation.errors
    assert any(
        "flow's default step timeout (300 s)" in warning and "stopped after 300 s" in warning
        for warning in validation.warnings
    ), validation.warnings
