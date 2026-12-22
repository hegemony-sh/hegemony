# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``params`` is the one place for a step's handler settings.

``config`` is the older key. The worker still merges it under ``params``
(``{**config, **params}``), but the editor reads ``params`` alone, so a flow
imported or written by hand with settings under ``config`` ran fine and opened
with its fields empty. Every save and import now moves those settings into
``params`` (a key in both keeps its ``params`` value), and an import or a
YAML-tab check says which steps had them.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import FlowDefinition
from apps.api.routers.flows import check_flow_yaml, get_flow_yaml_preview, update_flow
from apps.api.routers.flows.lifecycle import _graph_definition_json
from apps.api.schemas import FlowDefinitionCreate, FlowGraphDefinition, FlowYamlCheckRequest
from apps.api.schemas_config_exchange import CURRENT_SCHEMA_VERSION, ImportRequest
from apps.api.services.flow_serializer import (
    deserialize_flow_definition,
    legacy_step_config_warnings,
    normalize_for_comparison,
    serialize_flow_definition,
)
from apps.api.services.sync.serialization.layouts.single_yaml import import_single_yaml

DEPRECATED = "under the deprecated 'config' key"


def _graph(step: dict[str, Any]) -> dict[str, Any]:
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start", "position_x": 0, "position_y": 0},
                {"position_x": 300, "position_y": 0, **step},
                {
                    "id": "done",
                    "type": "terminal",
                    "name": "Done",
                    "terminal_status": "success",
                    "position_x": 600,
                    "position_y": 0,
                },
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "s"},
                {"source": "s", "source_outcome": "success", "target": "done"},
            ],
        }
    }


def _step(handler: str = "probe.connectivity", **extra: Any) -> dict[str, Any]:
    return {"id": "s", "type": "step", "name": "Check", "handler": handler, **extra}


def _node(definition: dict[str, Any], node_id: str = "s") -> dict[str, Any]:
    graph = definition.get("graph", definition)
    return next(node for node in graph["nodes"] if node["id"] == node_id)


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["admin"])


# ── Hydrating a definition (import, Git pull, YAML tab) ──────────────────────


class TestHydrateFoldsConfigIntoParams:
    def test_config_only_settings_move_to_params(self) -> None:
        hydrated = deserialize_flow_definition(_graph(_step(config={"attempts": 3})))

        node = _node(hydrated)
        assert node["params"] == {"attempts": 3}
        assert not node.get("config")

    def test_params_win_over_config(self) -> None:
        hydrated = deserialize_flow_definition(
            _graph(_step(config={"attempts": 3, "hostname": "a"}, params={"attempts": 5}))
        )

        assert _node(hydrated)["params"] == {"attempts": 5, "hostname": "a"}

    def test_container_run_config_is_left_for_admission(self) -> None:
        """container.run reads params alone: its config never ran, so it does not move."""
        hydrated = deserialize_flow_definition(
            _graph(_step("container.run", config={"image": "x"}, params={"image": "alpine"}))
        )

        node = _node(hydrated)
        assert node["params"] == {"image": "alpine"}
        assert node["config"] == {"image": "x"}

    def test_container_options_stay_in_config_on_other_steps(self) -> None:
        """Admission refuses (save) or drops (import) them there; moving them would admit them."""
        hydrated = deserialize_flow_definition(
            _graph(_step(config={"attempts": 3, "privileged": True}))
        )

        node = _node(hydrated)
        assert node["params"] == {"attempts": 3}
        assert node["config"] == {"privileged": True}

    def test_steps_sharing_one_config_through_a_yaml_alias_each_keep_it(self) -> None:
        """A YAML alias hands both steps the same dict, and deepcopy keeps the sharing."""
        shared = {"attempts": 3}
        definition = _graph(_step(config=shared))
        definition["graph"]["nodes"].append(
            {
                "id": "t",
                "type": "step",
                "name": "Again",
                "handler": "probe.connectivity",
                "config": shared,
            }
        )

        hydrated = deserialize_flow_definition(definition)

        assert _node(hydrated, "s")["params"] == {"attempts": 3}
        assert _node(hydrated, "t")["params"] == {"attempts": 3}

    def test_a_legacy_file_compares_equal_to_its_current_twin(self) -> None:
        """A Git file still using config must not read as a change on every pull."""
        legacy = normalize_for_comparison(_graph(_step(config={"attempts": 3})))
        current = normalize_for_comparison(_graph(_step(params={"attempts": 3})))

        assert legacy == current


class TestLegacyConfigWarnings:
    def test_names_the_step_and_its_keys(self) -> None:
        warnings = legacy_step_config_warnings(
            _graph(_step(config={"hostname": "a", "attempts": 3})), flow_name="F"
        )

        assert len(warnings) == 1
        assert "step 'Check'" in warnings[0]
        assert "attempts, hostname" in warnings[0]
        assert DEPRECATED in warnings[0]

    @pytest.mark.parametrize(
        "step",
        [
            _step(params={"attempts": 3}),
            _step(config={}),
            _step("container.run", config={"image": "x"}),
        ],
    )
    def test_silent_when_nothing_moves(self, step: dict[str, Any]) -> None:
        assert legacy_step_config_warnings(_graph(step), flow_name="F") == []


# ── Exporting a flow (Configuration Exchange, Git push, YAML tab) ───────────


class TestExportFoldsConfigIntoParams:
    def test_a_stored_config_exports_under_params(self) -> None:
        """A flow saved before the fold existed exports canonical, and stays stored as it was."""
        stored = _graph(_step(config={"attempts": 3, "hostname": "a"}, params={"attempts": 5}))

        exported = serialize_flow_definition(stored)

        node = _node(exported)
        assert node["params"] == {"attempts": 5, "hostname": "a"}
        assert "config" not in node
        assert _node(stored)["config"] == {"attempts": 3, "hostname": "a"}
        # So importing the platform's own export does not warn.
        assert legacy_step_config_warnings(exported, flow_name="F") == []

    def test_container_run_config_still_exports_as_stored(self) -> None:
        exported = serialize_flow_definition(_graph(_step("container.run", config={"image": "x"})))

        assert _node(exported)["config"] == {"image": "x"}


# ── Saving a flow ────────────────────────────────────────────────────────────


def test_save_stores_config_settings_under_params() -> None:
    graph = FlowGraphDefinition.model_validate(
        _graph(_step(config={"attempts": 3, "hostname": "a"}, params={"attempts": 5}))["graph"]
    )

    node = _node(_graph_definition_json(graph) or {})

    assert node["params"] == {"attempts": 5, "hostname": "a"}
    assert node["config"] == {}


@pytest.mark.asyncio
async def test_a_save_through_the_api_moves_config_to_params(db_session: AsyncSession) -> None:
    flow = FlowDefinition(name="Legacy", definition_json={"schema_version": 2}, version=1)
    db_session.add(flow)
    await db_session.commit()

    await update_flow(
        flow_id=flow.id,
        request=FlowDefinitionCreate.model_validate(
            {"name": "Legacy", **_graph(_step(config={"attempts": 3}))}
        ),
        principal=_principal(),
        db=db_session,
    )

    await db_session.refresh(flow)
    node = _node(flow.definition_json)
    assert node["params"] == {"attempts": 3}
    assert node["config"] == {}


@pytest.mark.asyncio
async def test_the_yaml_tab_warns_about_config(db_session: AsyncSession) -> None:
    flow = FlowDefinition(
        name="Legacy", definition_json=_graph(_step(params={"attempts": 3})), version=1
    )
    db_session.add(flow)
    await db_session.commit()
    preview = (await get_flow_yaml_preview(flow_id=flow.id, version=None, db=db_session)).body
    data = yaml.safe_load(preview)
    node = _node(data["flows"][0]["definition"])
    node["config"] = node.pop("params")

    check = await check_flow_yaml(
        flow_id=flow.id,
        request=FlowYamlCheckRequest(yaml=yaml.safe_dump(data, sort_keys=False)),
        principal=_principal(),
        db=db_session,
    )

    assert check.valid, check.errors
    messages = [w.message for w in check.warnings if not w.blocks_commit]
    assert any(DEPRECATED in m and "attempts" in m for m in messages), messages
    # The same settings, only under the canonical key: nothing to save.
    assert check.changed is False


async def test_the_yaml_tab_still_refuses_malformed_params(db_session: AsyncSession) -> None:
    """A list under params is a mistake to report, not a slot for config to fill."""
    flow = FlowDefinition(
        name="Typo", definition_json=_graph(_step(params={"attempts": 3})), version=1
    )
    db_session.add(flow)
    await db_session.commit()
    preview = (await get_flow_yaml_preview(flow_id=flow.id, version=None, db=db_session)).body
    data = yaml.safe_load(preview)
    node = _node(data["flows"][0]["definition"])
    node["config"] = node.pop("params")
    node["params"] = ["attempts"]

    check = await check_flow_yaml(
        flow_id=flow.id,
        request=FlowYamlCheckRequest(yaml=yaml.safe_dump(data, sort_keys=False)),
        principal=_principal(),
        db=db_session,
    )

    assert not check.valid
    assert any("params" in e.message for e in check.errors), check.errors


# ── Configuration Exchange import ────────────────────────────────────────────


async def _import(db: AsyncSession, *, dry_run: bool) -> Any:
    bundle = {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "flows": [
            {
                "name": "legacy-flow",
                "definition": copy.deepcopy(
                    _graph(_step("general.noop", config={"delay_seconds": 2}))
                ),
            }
        ],
    }
    request = ImportRequest(
        yaml_content=yaml.dump(bundle, default_flow_style=False), dry_run=dry_run
    )
    return await import_single_yaml(request, db, created_by=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_import_warns_about_each_step_using_config(
    db_session: AsyncSession, dry_run: bool
) -> None:
    result = await _import(db_session, dry_run=dry_run)

    assert result.success, result
    assert not result.flows.errors, result.flows.errors
    matching = [w for w in result.warnings if DEPRECATED in w]
    assert len(matching) == 1, result.warnings
    assert "legacy-flow" in matching[0]
    assert "delay_seconds" in matching[0]


@pytest.mark.asyncio
async def test_import_stores_config_settings_under_params(db_session: AsyncSession) -> None:
    await _import(db_session, dry_run=False)

    flow = await db_session.scalar(
        select(FlowDefinition).where(FlowDefinition.name == "legacy-flow")
    )
    assert flow is not None
    node = _node(flow.definition_json)
    assert node["params"] == {"delay_seconds": 2}
    assert not node.get("config")
