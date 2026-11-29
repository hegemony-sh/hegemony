# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Turning a flow's Manual trigger off: its own route, its own bit, and a
bundle that carries it.

The switch behaves like the other three triggers' on/off state rather than like
flow settings, which is what its own route buys: it must not disturb the draft
it is not editing. These also pin the two places its default matters -- a
duplicate of a subflow is still a subflow, and an exchange file only carries the
key when the flow is closed, so no existing repository sees churn.
"""

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.routers.flows import (
    create_flow,
    delete_flow,
    duplicate_flow,
    list_flows,
    set_flow_manual_runs,
)
from apps.api.schemas import (
    FlowDefinitionCreate,
    FlowGraphDefinition,
    FlowGraphEdge,
    FlowGraphNode,
    FlowGraphNodeType,
    FlowManualRunsUpdate,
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


class TestTheSwitchThroughTheApi:
    @pytest.mark.asyncio
    async def test_a_new_flow_allows_manual_runs(self, db_session: AsyncSession) -> None:
        """Opt-in restriction: every flow that existed before this feature, and
        every flow made after it, starts hand-startable."""
        created = await create_flow(_flow_create("Ordinary Flow"), _principal(), db_session)
        assert created.manual_runs_enabled is True

    @pytest.mark.asyncio
    async def test_turning_it_off_and_on_round_trips(self, db_session: AsyncSession) -> None:
        created = await create_flow(_flow_create("Device Subflow"), _principal(), db_session)

        closed = await set_flow_manual_runs(
            created.id, FlowManualRunsUpdate(manual_runs_enabled=False), _principal(), db_session
        )
        assert closed.manual_runs_enabled is False

        reopened = await set_flow_manual_runs(
            created.id, FlowManualRunsUpdate(manual_runs_enabled=True), _principal(), db_session
        )
        assert reopened.manual_runs_enabled is True

    @pytest.mark.asyncio
    async def test_the_list_reports_the_switch(self, db_session: AsyncSession) -> None:
        """The flow cards' Run buttons read the list, not the detail."""
        closed = await create_flow(_flow_create("Device Subflow"), _principal(), db_session)
        await create_flow(_flow_create("Entry Point"), _principal(), db_session)
        await set_flow_manual_runs(
            closed.id, FlowManualRunsUpdate(manual_runs_enabled=False), _principal(), db_session
        )

        by_name = {item.name: item for item in await list_flows(db_session)}
        assert by_name["Device Subflow"].manual_runs_enabled is False
        assert by_name["Entry Point"].manual_runs_enabled is True

    @pytest.mark.asyncio
    async def test_it_does_not_touch_the_draft(self, db_session: AsyncSession) -> None:
        """The reason this is its own route, and not part of the flow save.

        The Manual card sits beside the schedule and webhook cards, whose
        pause/enable toggles take effect with no commit. Routing this through
        the full update would rewrite the definition and stamp
        ``draft_updated_at``, so closing a trigger would read as an unsaved
        edit in the editor.
        """
        created = await create_flow(_flow_create("Device Subflow"), _principal(), db_session)
        before = created.draft_updated_at

        closed = await set_flow_manual_runs(
            created.id, FlowManualRunsUpdate(manual_runs_enabled=False), _principal(), db_session
        )

        assert closed.draft_updated_at == before
        assert closed.definition_json == created.definition_json

    @pytest.mark.asyncio
    async def test_a_deleted_flow_cannot_be_switched(self, db_session: AsyncSession) -> None:
        created = await create_flow(_flow_create("Doomed Flow"), _principal(), db_session)
        await delete_flow(created.id, _principal(), db_session)

        with pytest.raises(HTTPException) as excinfo:
            await set_flow_manual_runs(
                created.id,
                FlowManualRunsUpdate(manual_runs_enabled=False),
                _principal(),
                db_session,
            )
        assert excinfo.value.status_code == 404

    @pytest.mark.asyncio
    async def test_a_duplicate_inherits_the_switch(self, db_session: AsyncSession) -> None:
        """Unlike the pin, which a duplicate deliberately drops: a copy of a
        subflow is still a subflow and must not become hand-startable."""
        created = await create_flow(_flow_create("Device Subflow"), _principal(), db_session)
        await set_flow_manual_runs(
            created.id, FlowManualRunsUpdate(manual_runs_enabled=False), _principal(), db_session
        )

        copy = await duplicate_flow(created.id, _principal(), db_session)
        assert copy.manual_runs_enabled is False


class TestTheSwitchInTheExchangeFormat:
    def test_a_closed_flow_writes_the_key(self) -> None:
        rendered = render_flow_exploded_files(
            flow_name="Device Subflow",
            flow_description=None,
            flow_tags=None,
            flow_manual_runs_enabled=False,
            flow_definition={"graph": {"nodes": [], "edges": []}},
            attachments={},
            git_settings=None,
            notification_subscriptions=None,
            flow_defaults=None,
        )
        assert b"manual_runs_enabled: false" in rendered["flow.yaml"]

    def test_an_open_flow_writes_no_key(self) -> None:
        """No churn for existing repositories: manual runs are the default, so
        only the refusal is written down."""
        for open_value in (True, None):
            rendered = render_flow_exploded_files(
                flow_name="Ordinary Flow",
                flow_description=None,
                flow_tags=None,
                flow_manual_runs_enabled=open_value,
                flow_definition={"graph": {"nodes": [], "edges": []}},
                attachments={},
                git_settings=None,
                notification_subscriptions=None,
                flow_defaults=None,
            )
            assert b"manual_runs_enabled" not in rendered["flow.yaml"]

    def test_a_definitions_own_key_cannot_shadow_the_flag(self) -> None:
        """``manual_runs_enabled`` is envelope metadata the reader pops back
        out, so a definition carrying its own top-level key must not win --
        which would turn a closed flow hand-startable on the way back in."""
        rendered = render_flow_exploded_files(
            flow_name="Shadowed Flow",
            flow_description=None,
            flow_tags=None,
            flow_manual_runs_enabled=None,
            flow_definition={
                "graph": {"nodes": [], "edges": []},
                "manual_runs_enabled": False,
            },
            attachments={},
            git_settings=None,
            notification_subscriptions=None,
            flow_defaults=None,
        )
        assert b"manual_runs_enabled" not in rendered["flow.yaml"]

    def test_a_closed_flow_round_trips_as_closed(self, tmp_path) -> None:
        write_flow_exploded(
            tmp_path,
            flow_name="subflow",
            flow_description=None,
            flow_manual_runs_enabled=False,
            flow_definition={"graph": {"nodes": [], "edges": []}},
            attachments={},
            git_settings=None,
            notification_subscriptions=None,
            flow_defaults=None,
        )
        bundle, _attachments = read_flow_exploded(tmp_path, flow_dir="subflow")
        assert bundle.manual_runs_enabled is False

    def test_an_open_flow_round_trips_as_open(self, tmp_path) -> None:
        """Absent must read as "allowed" -- that is what every bundle written
        before this field says."""
        write_flow_exploded(
            tmp_path,
            flow_name="plain",
            flow_description=None,
            flow_manual_runs_enabled=True,
            flow_definition={"graph": {"nodes": [], "edges": []}},
            attachments={},
            git_settings=None,
            notification_subscriptions=None,
            flow_defaults=None,
        )
        bundle, _attachments = read_flow_exploded(tmp_path, flow_dir="plain")
        assert bundle.manual_runs_enabled is None

    def test_an_invalid_value_is_rejected_rather_than_guessed(self, tmp_path) -> None:
        """A hand-edited file must fail loudly, not silently reopen a trigger."""
        flow_dir = tmp_path / "flows" / "broken"
        flow_dir.mkdir(parents=True)
        (flow_dir / "flow.yaml").write_text(
            "name: broken\nmanual_runs_enabled: nope\ngraph:\n  nodes: []\n  edges: []\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="manual_runs_enabled"):
            read_flow_exploded(tmp_path, flow_dir="broken")
