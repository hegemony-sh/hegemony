# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pinning a flow: its own route, its own bit, and a bundle that carries it.

A pin belongs to the flow rather than to the browser looking at it, which is
what lets demo data ship a deployment whose lab-provisioning flow is already
on the first shelf. These pin down the two consequences of that choice: the
toggle must not disturb the draft it is not editing, and the pin must survive
a round trip through the exchange format.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.routers.flows import create_flow, delete_flow, list_flows, set_flow_pinned
from apps.api.schemas import (
    FlowDefinitionCreate,
    FlowGraphDefinition,
    FlowGraphEdge,
    FlowGraphNode,
    FlowGraphNodeType,
    FlowPinUpdate,
)
from apps.api.services.sync.serialization.layouts.exploded import (
    read_flow_exploded,
    render_flow_exploded_files,
    write_flow_exploded,
)


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["operator"])


def _flow_create(name: str) -> FlowDefinitionCreate:
    return FlowDefinitionCreate(
        name=name,
        graph=FlowGraphDefinition(
            nodes=[
                FlowGraphNode(id="start", type=FlowGraphNodeType.START, name="Start"),
                FlowGraphNode(id="end", type=FlowGraphNodeType.TERMINAL, name="End"),
            ],
            edges=[
                FlowGraphEdge.model_validate(
                    {"source": "start", "source_outcome": "start", "target": "end"}
                )
            ],
        ),
    )


class TestPinningThroughTheApi:
    @pytest.mark.asyncio
    async def test_a_new_flow_is_not_pinned(self, db_session: AsyncSession) -> None:
        created = await create_flow(_flow_create("Quiet Flow"), _principal(), db_session)
        assert created.pinned is False

    @pytest.mark.asyncio
    async def test_pinning_and_unpinning_round_trip(self, db_session: AsyncSession) -> None:
        created = await create_flow(_flow_create("Lab Provision"), _principal(), db_session)

        pinned = await set_flow_pinned(
            created.id, FlowPinUpdate(pinned=True), _principal(), db_session
        )
        assert pinned.pinned is True

        unpinned = await set_flow_pinned(
            created.id, FlowPinUpdate(pinned=False), _principal(), db_session
        )
        assert unpinned.pinned is False

    @pytest.mark.asyncio
    async def test_the_list_reports_the_pin(self, db_session: AsyncSession) -> None:
        created = await create_flow(_flow_create("Lab Provision"), _principal(), db_session)
        await create_flow(_flow_create("Rare Migration"), _principal(), db_session)
        await set_flow_pinned(created.id, FlowPinUpdate(pinned=True), _principal(), db_session)

        by_name = {item.name: item for item in await list_flows(db_session)}
        assert by_name["Lab Provision"].pinned is True
        assert by_name["Rare Migration"].pinned is False

    @pytest.mark.asyncio
    async def test_pinning_does_not_touch_the_draft(self, db_session: AsyncSession) -> None:
        """The reason this is its own route rather than a flow save.

        Routing a pin through the full update would rewrite the definition and
        stamp ``draft_updated_at``, so a card moved on the list would show up
        as an unsaved edit in the editor.
        """
        created = await create_flow(_flow_create("Lab Provision"), _principal(), db_session)
        before = created.draft_updated_at

        pinned = await set_flow_pinned(
            created.id, FlowPinUpdate(pinned=True), _principal(), db_session
        )

        assert pinned.draft_updated_at == before
        assert pinned.definition_json == created.definition_json

    @pytest.mark.asyncio
    async def test_a_deleted_flow_cannot_be_pinned(self, db_session: AsyncSession) -> None:
        from fastapi import HTTPException

        created = await create_flow(_flow_create("Doomed Flow"), _principal(), db_session)
        await delete_flow(created.id, _principal(), db_session)

        with pytest.raises(HTTPException) as excinfo:
            await set_flow_pinned(created.id, FlowPinUpdate(pinned=True), _principal(), db_session)
        assert excinfo.value.status_code == 404


class TestPinInTheExchangeFormat:
    def test_a_pinned_flow_writes_the_key(self) -> None:
        rendered = render_flow_exploded_files(
            flow_name="Lab Provision",
            flow_description=None,
            flow_tags=None,
            flow_pinned=True,
            flow_definition={"graph": {"nodes": [], "edges": []}},
            attachments={},
            git_settings=None,
            notification_subscriptions=None,
            flow_defaults=None,
        )
        assert b"pinned: true" in rendered["flow.yaml"]

    def test_an_unpinned_flow_writes_no_key(self) -> None:
        """No churn for existing repositories: a flow nobody pinned exports
        exactly the file it exported before flows could be pinned."""
        for unpinned in (False, None):
            rendered = render_flow_exploded_files(
                flow_name="Plain Flow",
                flow_description=None,
                flow_tags=None,
                flow_pinned=unpinned,
                flow_definition={"graph": {"nodes": [], "edges": []}},
                attachments={},
                git_settings=None,
                notification_subscriptions=None,
                flow_defaults=None,
            )
            assert b"pinned" not in rendered["flow.yaml"]

    def test_a_definitions_own_pinned_key_cannot_shadow_the_flags(self) -> None:
        """`pinned` is envelope metadata the reader pops back out, so a
        definition carrying its own top-level `pinned` must not win."""
        rendered = render_flow_exploded_files(
            flow_name="Shadowed Flow",
            flow_description=None,
            flow_tags=None,
            flow_pinned=True,
            flow_definition={"graph": {"nodes": [], "edges": []}, "pinned": False},
            attachments={},
            git_settings=None,
            notification_subscriptions=None,
            flow_defaults=None,
        )
        assert b"pinned: true" in rendered["flow.yaml"]
        assert b"pinned: false" not in rendered["flow.yaml"]

    def test_a_definitions_reserved_keys_never_survive_the_merge(self) -> None:
        """The case the "only write when set" rule alone does not cover.

        With no tags and an unpinned flow nothing is written after the merge,
        so a definition carrying its own `tags` or `pinned` used to survive
        into the file - and the reader pops both back out as the flow's own
        metadata, turning an unpinned flow pinned on the way back in.
        """
        for tags, pinned in ((None, None), ({}, False)):
            rendered = render_flow_exploded_files(
                flow_name="Plain Flow",
                flow_description=None,
                flow_tags=tags,
                flow_pinned=pinned,
                flow_definition={
                    "graph": {"nodes": [], "edges": []},
                    "tags": {"team": "imposter"},
                    "pinned": True,
                },
                attachments={},
                git_settings=None,
                notification_subscriptions=None,
                flow_defaults=None,
            )
            body = rendered["flow.yaml"]
            assert b"pinned" not in body
            assert b"imposter" not in body
            assert b"tags" not in body

    def test_an_unpinned_flow_round_trips_as_unpinned(self, tmp_path) -> None:
        """The other half of the same rule, end to end."""
        write_flow_exploded(
            tmp_path,
            flow_name="plain",
            flow_description=None,
            flow_pinned=False,
            flow_definition={"graph": {"nodes": [], "edges": []}, "pinned": True},
            attachments={},
        )
        bundle, _attachments = read_flow_exploded(tmp_path, flow_dir="plain")

        assert not bundle.pinned
        assert "pinned" not in bundle.definition

    def test_the_pin_round_trips_through_the_exploded_layout(self, tmp_path) -> None:
        write_flow_exploded(
            tmp_path,
            flow_name="round-trip",
            flow_description="Round trips",
            flow_tags={"team": "netops"},
            flow_pinned=True,
            flow_definition={"graph": {"nodes": [], "edges": []}},
            attachments={},
        )
        bundle, _attachments = read_flow_exploded(tmp_path, flow_dir="round-trip")

        assert bundle.pinned is True
        # The envelope must not leak into the definition, or a pull would
        # import the flag as flow graph.
        assert "pinned" not in bundle.definition
