# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Canvas notes on the flow graph: schema, validation, export, and execution.

Notes (``graph.annotations``) are Markdown text blocks authors place on the
editor canvas. They are purely visual: saved, versioned and exported with the
graph, but never sent to the run engine. Every write path checks them - the
editor save, the free-form draft save and imports. The API guards on form
notes (the interface graph's ``note`` nodes) are covered here too.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import FlowDefinition, FlowDefinitionVersion
from apps.api.routers.flows import create_flow, update_flow
from apps.api.schemas import (
    FLOW_ANNOTATION_TEXT_MAX_LENGTH,
    FlowAnnotation,
    FlowDefinitionCreate,
    InterfaceGraph,
    RunCreate,
    graph_annotation_errors,
)
from apps.api.services.flow_serializer import (
    deserialize_flow_definition,
    normalize_for_comparison,
    serialize_flow_definition,
)
from apps.api.services.runs import create_run_from_request, graph_for_engine


def _note(**overrides) -> dict:
    return {
        "id": "note_1",
        "text": "Read me first",
        "position_x": 10,
        "position_y": 20,
        **overrides,
    }


def _graph(annotations=None, extra_nodes=None) -> dict:
    graph: dict = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {"id": "end", "type": "terminal", "name": "E", "terminal_status": "success"},
            *(extra_nodes or []),
        ],
        "edges": [{"source": "start", "source_outcome": "start", "target": "end"}],
    }
    if annotations is not None:
        graph["annotations"] = annotations
    return graph


def _flow_create(name: str, annotations=None, extra_nodes=None) -> FlowDefinitionCreate:
    return FlowDefinitionCreate.model_validate(
        {"name": name, "graph": _graph(annotations, extra_nodes)}
    )


class TestAnnotationSchema:
    def test_defaults(self):
        note = FlowAnnotation.model_validate({"id": "n1"})
        dumped = note.model_dump(mode="json")
        assert dumped == {
            "id": "n1",
            "kind": "text",
            "text": "",
            "color": "yellow",
            "position_x": 0.0,
            "position_y": 0.0,
            "width": None,
            "height": None,
            "scope_id": None,
        }

    def test_rejects_text_over_the_limit(self):
        with pytest.raises(ValidationError):
            FlowAnnotation.model_validate(_note(text="x" * (FLOW_ANNOTATION_TEXT_MAX_LENGTH + 1)))

    def test_rejects_colon_in_id(self):
        with pytest.raises(ValidationError):
            FlowAnnotation.model_validate(_note(id="a:b"))

    def test_rejects_unknown_colour_and_kind(self):
        with pytest.raises(ValidationError):
            FlowAnnotation.model_validate(_note(color="pink"))
        with pytest.raises(ValidationError):
            FlowAnnotation.model_validate(_note(kind="image"))

    def test_rejects_out_of_bounds_and_non_finite_positions(self):
        with pytest.raises(ValidationError):
            FlowAnnotation.model_validate(_note(position_x=100_001))
        for bad in ("nan", "inf"):
            with pytest.raises(ValidationError):
                FlowAnnotation.model_validate(_note(position_y=float(bad)))

    def test_rejects_more_than_200_notes(self):
        notes = [_note(id=f"n{i}") for i in range(201)]
        with pytest.raises(ValidationError, match="at most 200"):
            _flow_create("Too many notes", annotations=notes)


class TestAnnotationGraphValidation:
    def test_accepts_notes(self):
        flow = _flow_create("Noted", annotations=[_note(), _note(id="note_2")])
        assert [note.id for note in flow.graph.annotations] == ["note_1", "note_2"]

    def test_absent_annotations_default_to_empty(self):
        assert _flow_create("Plain").graph.annotations == []

    def test_rejects_duplicate_note_ids(self):
        with pytest.raises(ValidationError, match="duplicate note id 'note_1'"):
            _flow_create("Dup", annotations=[_note(), _note()])

    def test_rejects_note_id_used_by_a_node(self):
        with pytest.raises(ValidationError, match="already used by a node"):
            _flow_create("Clash", annotations=[_note(id="start")])

    def test_rejects_scope_that_is_not_a_container(self):
        with pytest.raises(ValidationError, match="not a group or loop node"):
            _flow_create("Bad scope", annotations=[_note(scope_id="end")])
        with pytest.raises(ValidationError, match="not a group or loop node"):
            _flow_create("Missing scope", annotations=[_note(scope_id="nowhere")])

    def test_accepts_scope_in_a_group(self):
        group = {"id": "grp", "type": "group", "name": "Group"}
        flow = _flow_create("Grouped", annotations=[_note(scope_id="grp")], extra_nodes=[group])
        assert flow.graph.annotations[0].scope_id == "grp"


class TestAnnotationSerialization:
    def test_flow_without_notes_exports_without_the_key(self):
        compact = serialize_flow_definition({"graph": _graph()})
        assert "annotations" not in compact["graph"]

    def test_empty_note_list_is_dropped(self):
        compact = serialize_flow_definition({"graph": _graph(annotations=[])})
        assert "annotations" not in compact["graph"]

    def test_unset_optional_fields_are_dropped_and_notes_sorted(self):
        stored = _flow_create(
            "Sorted", annotations=[_note(id="b_note"), _note(id="a_note")]
        ).graph.model_dump(mode="json")
        compact = serialize_flow_definition({"graph": stored})
        notes = compact["graph"]["annotations"]
        assert [note["id"] for note in notes] == ["a_note", "b_note"]
        assert "width" not in notes[0]
        assert "scope_id" not in notes[0]
        assert notes[0]["text"] == "Read me first"
        assert notes[0]["color"] == "yellow"

    def test_normalize_is_a_fixed_point(self):
        definition = {"graph": _graph(annotations=[_note(width=240, height=160)])}
        once = normalize_for_comparison(definition)
        assert normalize_for_comparison(once) == once


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["operator"])


class TestAnnotationPersistence:
    @pytest.mark.asyncio
    async def test_notes_round_trip_through_create_and_update(
        self, db_session: AsyncSession
    ) -> None:
        created = await create_flow(
            _flow_create("Noted Flow", annotations=[_note(color="blue")]),
            _principal(),
            db_session,
        )
        (note,) = created.definition_json["graph"]["annotations"]
        assert note["text"] == "Read me first"
        assert note["color"] == "blue"

        updated = await update_flow(
            created.id, _flow_create("Noted Flow"), _principal(), db_session
        )
        # Removing the last note removes the key, as if notes never existed.
        assert "annotations" not in updated.definition_json["graph"]

    @pytest.mark.asyncio
    async def test_a_flow_without_notes_stores_no_annotations_key(
        self, db_session: AsyncSession
    ) -> None:
        created = await create_flow(_flow_create("Plain Flow"), _principal(), db_session)
        assert "annotations" not in created.definition_json["graph"]


class TestRawAnnotationValidation:
    """``graph_annotation_errors``: the check for drafts and imports."""

    def test_absent_or_valid_notes_pass(self):
        assert graph_annotation_errors(_graph()) == []
        assert graph_annotation_errors(_graph(annotations=[_note()])) == []
        assert graph_annotation_errors(None) == []

    def test_rejects_a_note_list_that_is_not_a_list(self):
        assert graph_annotation_errors(_graph(annotations={"id": "n"})) == [
            "Graph annotations must be a list"
        ]

    def test_rejects_a_malformed_note(self):
        (error,) = graph_annotation_errors(_graph(annotations=["not a note"]))
        assert error.startswith("Note 0:")
        (error,) = graph_annotation_errors(_graph(annotations=[_note(color="pink")]))
        assert error.startswith("Note 0: color:")

    def test_rejects_duplicate_clashing_and_unparented_ids(self):
        errors = graph_annotation_errors(
            _graph(annotations=[_note(), _note(), _note(id="start"), _note(id="x", scope_id="end")])
        )
        assert "Graph contains duplicate note id 'note_1'" in errors
        assert "Note id 'start' is already used by a node" in errors
        assert any("not a group or loop node" in error for error in errors)

    def test_import_rejects_malformed_notes(self):
        with pytest.raises(ValueError, match="Invalid graph annotations"):
            deserialize_flow_definition({"graph": _graph(annotations=[_note(), _note()])})

    def test_import_keeps_valid_notes(self):
        hydrated = deserialize_flow_definition({"graph": _graph(annotations=[_note()])})
        assert hydrated["graph"]["annotations"][0]["id"] == "note_1"

    @pytest.mark.asyncio
    async def test_draft_save_rejects_malformed_notes(self, api_client, sample_flow):
        response = await api_client.post(
            f"/flows/{sample_flow.id}/draft",
            json={
                "definition_json": {"schema_version": 2, "graph": _graph(annotations="oops")},
                "schema_version": 2,
            },
        )
        assert response.status_code == 422
        assert "Graph annotations must be a list" in response.json()["detail"]


def _form_with_note(text: str) -> dict:
    return {
        "nodes": [
            {
                "id": "tip",
                "kind": "note",
                "data": {"label": "Before you start", "description": text},
            }
        ],
        "edges": [],
    }


class TestFormNoteGuards:
    def test_form_note_text_is_capped(self):
        InterfaceGraph.model_validate(_form_with_note("x" * FLOW_ANNOTATION_TEXT_MAX_LENGTH))
        with pytest.raises(ValidationError, match="longer than 4000 characters"):
            InterfaceGraph.model_validate(
                _form_with_note("x" * (FLOW_ANNOTATION_TEXT_MAX_LENGTH + 1))
            )

    def test_the_cap_applies_to_notes_only(self):
        long_description = "x" * (FLOW_ANNOTATION_TEXT_MAX_LENGTH + 1)
        InterfaceGraph.model_validate(
            {
                "nodes": [
                    {
                        "id": "f",
                        "kind": "field",
                        "data": {"field_id": "host", "description": long_description},
                    }
                ]
            }
        )

    @pytest.mark.asyncio
    async def test_create_and_update_reject_env_refs_in_form_notes(
        self, db_session: AsyncSession
    ) -> None:
        bad_form = _form_with_note("Token is {{ env('API_TOKEN') }}")
        with pytest.raises(HTTPException) as created:
            await create_flow(
                FlowDefinitionCreate.model_validate(
                    {"name": "Env Note", "graph": _graph(), "form": bad_form}
                ),
                _principal(),
                db_session,
            )
        assert created.value.status_code == 422

        flow = await create_flow(_flow_create("Env Note Later"), _principal(), db_session)
        with pytest.raises(HTTPException) as updated:
            await update_flow(
                flow.id,
                FlowDefinitionCreate.model_validate(
                    {"name": "Env Note Later", "graph": _graph(), "form": bad_form}
                ),
                _principal(),
                db_session,
            )
        assert updated.value.status_code == 422


class TestAnnotationsStayOutOfTheEngine:
    def test_graph_for_engine_drops_notes_and_keeps_the_rest(self):
        graph = _graph(annotations=[_note()])
        graph["max_parallelism"] = 5
        engine_graph = graph_for_engine(graph)
        assert "annotations" not in engine_graph
        assert engine_graph["max_parallelism"] == 5
        assert engine_graph["nodes"] is graph["nodes"]
        # The stored graph is left untouched.
        assert graph["annotations"]

    @pytest.mark.asyncio
    async def test_workflow_start_payload_has_no_notes(
        self, db_session, default_org, monkeypatch
    ) -> None:
        calls: list[dict] = []

        class _FakeTemporalClient:
            async def start_workflow(self, name, payload, **kwargs):
                calls.append(payload)
                return SimpleNamespace(result_run_id="temporal-run-1")

        async def _fake_get_temporal_client():
            return _FakeTemporalClient()

        monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)

        definition = {"graph": _graph(annotations=[_note()])}
        flow = FlowDefinition(
            id=uuid4(),
            name="Noted Run",
            definition_json=definition,
            version=1,
            committed_version=1,
            org_id=default_org.id,
        )
        version = FlowDefinitionVersion(
            id=uuid4(),
            flow_id=flow.id,
            version=1,
            definition_json=definition,
            schema_version=2,
            message="v1",
            created_by="tester",
        )
        db_session.add_all([flow, version])
        await db_session.commit()

        await create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
            created_by="tester",
            run_org_id=default_org.id,
        )

        (payload,) = calls
        assert "annotations" not in payload["graph"]
        assert [node["id"] for node in payload["graph"]["nodes"]] == ["start", "end"]
