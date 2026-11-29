# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow tags: persistence through create/update/duplicate, list, and YAML.

Tags are the flow list's grouping axis. They are plain metadata - the same
key=value map devices and sites carry - so the rules are the ones a reader
would guess: an update replaces the whole set, a duplicate keeps them, and an
untagged flow is an empty map rather than NULL.
"""

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.routers.flows import create_flow, duplicate_flow, list_flows, update_flow
from apps.api.schemas import (
    FlowDefinitionCreate,
    FlowGraphDefinition,
    FlowGraphEdge,
    FlowGraphNode,
    FlowGraphNodeType,
)
from apps.api.services.sync.serialization.layouts.exploded import (
    render_flow_exploded_files,
    write_flow_exploded,
)


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["operator"])


def _flow_create(name: str, tags: dict[str, Any] | None = None) -> FlowDefinitionCreate:
    """Build a minimal create request, with tags left out when none are given.

    Omitted rather than passed as an empty map on purpose: that is the path
    `test_flow_created_without_tags_has_an_empty_map` exercises, and it is the
    schema default that has to fill the field.
    """
    graph = FlowGraphDefinition(
        nodes=[
            FlowGraphNode(id="start", type=FlowGraphNodeType.START, name="Start"),
            FlowGraphNode(id="end", type=FlowGraphNodeType.TERMINAL, name="End"),
        ],
        edges=[
            FlowGraphEdge.model_validate(
                {"source": "start", "source_outcome": "start", "target": "end"}
            )
        ],
    )
    if tags is None:
        return FlowDefinitionCreate(name=name, graph=graph)
    return FlowDefinitionCreate(name=name, graph=graph, tags=tags)


class TestFlowTagPersistence:
    @pytest.mark.asyncio
    async def test_create_stores_tags_and_list_returns_them(self, db_session: AsyncSession) -> None:
        created = await create_flow(
            _flow_create("Tagged Flow", {"team": "netops", "risk": "high"}),
            _principal(),
            db_session,
        )
        assert created.tags == {"team": "netops", "risk": "high"}

        listed = await list_flows(db_session)
        by_name = {item.name: item for item in listed}
        assert by_name["Tagged Flow"].tags == {"team": "netops", "risk": "high"}

    @pytest.mark.asyncio
    async def test_flow_created_without_tags_has_an_empty_map(
        self, db_session: AsyncSession
    ) -> None:
        created = await create_flow(_flow_create("Untagged Flow"), _principal(), db_session)
        assert created.tags == {}

    @pytest.mark.asyncio
    async def test_update_replaces_the_whole_tag_set(self, db_session: AsyncSession) -> None:
        created = await create_flow(
            _flow_create("Retagged Flow", {"team": "netops", "risk": "high"}),
            _principal(),
            db_session,
        )

        # The editor always submits the full set, so a key left out is a
        # removal - not an untouched key.
        updated = await update_flow(
            created.id,
            _flow_create("Retagged Flow", {"team": "datacentre"}),
            _principal(),
            db_session,
        )
        assert updated.tags == {"team": "datacentre"}

    @pytest.mark.asyncio
    async def test_update_without_tags_clears_them(self, db_session: AsyncSession) -> None:
        created = await create_flow(
            _flow_create("Cleared Flow", {"team": "netops"}), _principal(), db_session
        )
        updated = await update_flow(
            created.id, _flow_create("Cleared Flow"), _principal(), db_session
        )
        assert updated.tags == {}

    @pytest.mark.asyncio
    async def test_duplicate_carries_the_tags_over(self, db_session: AsyncSession) -> None:
        created = await create_flow(
            _flow_create("Template Flow", {"team": "netops", "risk": "low"}),
            _principal(),
            db_session,
        )
        copy = await duplicate_flow(created.id, _principal(), db_session)
        assert copy.tags == {"team": "netops", "risk": "low"}


class TestFlowTagsInExportedYaml:
    def test_tags_are_written_into_the_flow_file(self) -> None:
        rendered = render_flow_exploded_files(
            flow_name="Tagged Flow",
            flow_description="Has tags",
            flow_tags={"team": "netops"},
            flow_definition={"graph": {"nodes": [], "edges": []}},
            attachments={},
            git_settings=None,
            notification_subscriptions=None,
            flow_defaults=None,
        )
        assert b"tags:" in rendered["flow.yaml"]
        assert b"team: netops" in rendered["flow.yaml"]

    def test_an_untagged_flow_writes_no_tags_key(self) -> None:
        """No churn for existing repositories: a flow with no tags exports
        exactly the file it exported before flows had tags."""
        for empty in ({}, None):
            rendered = render_flow_exploded_files(
                flow_name="Plain Flow",
                flow_description=None,
                flow_tags=empty,
                flow_definition={"graph": {"nodes": [], "edges": []}},
                attachments={},
                git_settings=None,
                notification_subscriptions=None,
                flow_defaults=None,
            )
            assert b"tags:" not in rendered["flow.yaml"]

    def test_a_definitions_own_tags_key_cannot_shadow_the_flow_tags(self) -> None:
        """`tags` is envelope metadata that the reader pops back out, so a
        definition carrying its own top-level `tags` - an imported bundle can,
        since FlowBundle.definition is an open dict - must not end up written
        as the flow's tags."""
        rendered = render_flow_exploded_files(
            flow_name="Shadowed Flow",
            flow_description=None,
            flow_tags={"team": "netops"},
            flow_definition={"graph": {"nodes": [], "edges": []}, "tags": {"team": "imposter"}},
            attachments={},
            git_settings=None,
            notification_subscriptions=None,
            flow_defaults=None,
        )
        assert b"team: netops" in rendered["flow.yaml"]
        assert b"imposter" not in rendered["flow.yaml"]

    def test_tags_round_trip_through_the_exploded_layout(self, tmp_path) -> None:
        from apps.api.services.sync.serialization.layouts.exploded import read_flow_exploded

        write_flow_exploded(
            tmp_path,
            flow_name="round-trip",
            flow_description="Round trips",
            flow_tags={"team": "netops", "risk": "high"},
            flow_definition={"graph": {"nodes": [], "edges": []}},
            attachments={},
        )
        bundle, _attachments = read_flow_exploded(tmp_path, flow_dir="round-trip")

        assert bundle.tags == {"team": "netops", "risk": "high"}
        # The envelope must not leak into the definition, or a pull would
        # import the tag map as flow graph.
        assert "tags" not in bundle.definition
