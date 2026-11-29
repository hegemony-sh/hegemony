# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""An edited flow records the diff of its definition, not only that it changed.

The snapshots store the definition as a digest, so the field diff can only say
``definition_json`` changed. These drive the two routes an author actually
uses — the editor's save (``PUT /flows/{id}``) and the versioning draft save —
through the real app and check the entry carries a readable patch.
"""

import pytest
from sqlalchemy import select

from apps.api.models import AuditLog


async def _flow_rows(db_session) -> list[AuditLog]:
    result = await db_session.execute(
        select(AuditLog).where(AuditLog.resource_type == "flow").order_by(AuditLog.ts)
    )
    return list(result.scalars().all())


def _graph(*, step_name: str = "Probe", with_notify: bool = False) -> dict:
    nodes = [
        {"id": "start", "type": "start", "name": "Start"},
        {"id": "probe", "type": "step", "name": step_name, "handler": "general.noop", "params": {}},
    ]
    edges = [{"source": "start", "source_outcome": "start", "target": "probe"}]
    if with_notify:
        nodes.append(
            {
                "id": "notify",
                "type": "step",
                "name": "Notify",
                "handler": "general.noop",
                "params": {},
            }
        )
        edges.append({"source": "probe", "source_outcome": "success", "target": "notify"})
    return {"nodes": nodes, "edges": edges}


def _update_payload(name: str, graph: dict) -> dict:
    return {"name": name, "graph": graph, "execution_affinity": "distributed"}


class TestEditorSave:
    """``PUT /flows/{flow_id}`` — what the graph editor's Save actually calls."""

    @pytest.mark.asyncio
    async def test_an_edit_names_the_steps_and_edges_it_changed(
        self, api_client, db_session, sample_flow
    ):
        name = sample_flow.name
        first = await api_client.put(
            f"/flows/{sample_flow.id}", json=_update_payload(name, _graph())
        )
        assert first.status_code == 200, first.text

        second = await api_client.put(
            f"/flows/{sample_flow.id}",
            json=_update_payload(name, _graph(step_name="Probe v2", with_notify=True)),
        )
        assert second.status_code == 200, second.text

        details = (await _flow_rows(db_session))[-1].details_json
        patch = details["definition_diff"]["patch"]
        assert details["definition_diff"]["format"] == "unified-yaml"
        # The rename reads as a replaced line, the new step as added lines.
        assert "-      name: Probe" in patch
        assert "+      name: Probe v2" in patch
        assert "+      id: notify" in patch
        assert "+      target: notify" in patch

        # The digest stays as the integrity anchor: the patch says what
        # changed, the digest says the stored definition is exactly this one.
        digest_change = details["changes"]["definition_json"]
        assert set(digest_change["from"]) == {"sha256", "bytes"}
        assert digest_change["from"]["sha256"] != digest_change["to"]["sha256"]

    @pytest.mark.asyncio
    async def test_a_rename_that_left_the_graph_alone_carries_no_summary(
        self, api_client, db_session, sample_flow
    ):
        graph = _graph()
        assert (
            await api_client.put(f"/flows/{sample_flow.id}", json=_update_payload("First", graph))
        ).status_code == 200
        assert (
            await api_client.put(f"/flows/{sample_flow.id}", json=_update_payload("Second", graph))
        ).status_code == 200

        details = (await _flow_rows(db_session))[-1].details_json
        assert "definition_diff" not in details, (
            "the definition did not change, so there is nothing to diff"
        )
        assert details["changes"]["name"] == {"from": "First", "to": "Second"}


class TestDraftSave:
    """``POST /flows/{flow_id}/draft`` — the versioning panel's save."""

    @pytest.mark.asyncio
    async def test_a_saved_draft_names_what_it_changed(self, api_client, db_session, sample_flow):
        base = {"schema_version": 2, "graph": _graph()}
        assert (
            await api_client.post(
                f"/flows/{sample_flow.id}/draft",
                json={"definition_json": base, "schema_version": 2},
            )
        ).status_code == 200

        edited = {"schema_version": 2, "graph": _graph(with_notify=True)}
        assert (
            await api_client.post(
                f"/flows/{sample_flow.id}/draft",
                json={"definition_json": edited, "schema_version": 2},
            )
        ).status_code == 200

        details = (await _flow_rows(db_session))[-1].details_json
        assert details["operation"] == "save_draft"
        patch = details["definition_diff"]["patch"]
        assert "+      id: notify" in patch
        assert "+      target: notify" in patch
