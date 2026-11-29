# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tag suggestions: what the org already writes, plus the conventional keys.

Step tags are free-typed, so this endpoint exists only to make the keys in use
discoverable. It must never look like a vocabulary: it reports, it does not
constrain.
"""

from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import Response
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition
from apps.api.routers.flows.step_tags import get_step_tag_keys
from packages.core.step_tags import DEFAULT_TAG_KEYS


def _flow(db: AsyncSession, *, name: str, nodes: list[dict], deleted_at=None) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name=name,
        definition_json={"version": "2.0", "graph": {"nodes": nodes, "edges": []}},
        version=1,
        deleted_at=deleted_at,
    )
    db.add(flow)
    return flow


@pytest.mark.asyncio
async def test_builtin_keys_are_always_offered_with_their_defaults_first(db_session: AsyncSession):
    """An org with no tags yet still sees phase and kind, with their usual values."""
    response = await get_step_tag_keys(response=Response(), db=db_session)

    by_key = {entry.key: entry for entry in response.keys}
    assert by_key["phase"].builtin is True
    assert by_key["phase"].values == list(DEFAULT_TAG_KEYS["phase"])
    assert by_key["kind"].builtin is True
    assert by_key["kind"].values == list(DEFAULT_TAG_KEYS["kind"])


@pytest.mark.asyncio
async def test_keys_and_values_come_from_the_org_s_own_flows(db_session: AsyncSession):
    _flow(
        db_session,
        name="tagged",
        nodes=[
            {"id": "a", "type": "step", "tags": {"env": "prod", "team": "net"}},
            {"id": "b", "type": "step", "tags": {"env": "staging"}},
        ],
    )
    await db_session.commit()

    response = await get_step_tag_keys(response=Response(), db=db_session)

    by_key = {entry.key: entry for entry in response.keys}
    assert by_key["env"].builtin is False
    assert sorted(by_key["env"].values) == ["prod", "staging"]
    assert by_key["team"].values == ["net"]


@pytest.mark.asyncio
async def test_a_saved_draft_with_no_committed_version_is_suggested(db_session: AsyncSession):
    """Save Draft is enough: the endpoint reads the current definition, not the last commit.

    The editor invalidates its suggestion cache after every draft save on the
    strength of this — a tag typed and saved a moment ago must already be on
    offer in the next step's editor.
    """
    flow = FlowDefinition(
        id=uuid4(),
        name="draft only",
        definition_json={
            "version": "2.0",
            "graph": {
                "nodes": [{"id": "a", "type": "step", "tags": {"team": "net"}}],
                "edges": [],
            },
        },
        version=1,
        committed_version=None,
        draft_updated_at=datetime.now(UTC),
    )
    db_session.add(flow)
    await db_session.commit()

    response = await get_step_tag_keys(response=Response(), db=db_session)

    by_key = {entry.key: entry for entry in response.keys}
    assert by_key["team"].builtin is False
    assert by_key["team"].values == ["net"]


@pytest.mark.asyncio
async def test_retired_fields_are_not_tags(db_session: AsyncSession):
    """Only ``tags`` counts.

    Migration 053 rewrote stored ``labels``/``phase``/``kind`` into it; a row
    that somehow still carries them contributes nothing.
    """
    _flow(
        db_session,
        name="labelled",
        nodes=[{"id": "a", "type": "step", "labels": {"env": "prod", "phase": "rollout"}}],
    )
    _flow(
        db_session,
        name="phased",
        nodes=[{"id": "a", "type": "step", "phase": "VERIFY", "kind": "reboot"}],
    )
    await db_session.commit()

    response = await get_step_tag_keys(response=Response(), db=db_session)

    by_key = {entry.key: entry for entry in response.keys}
    assert "env" not in by_key
    assert by_key["phase"].values == list(DEFAULT_TAG_KEYS["phase"])
    assert by_key["kind"].values == list(DEFAULT_TAG_KEYS["kind"])


@pytest.mark.asyncio
async def test_org_values_under_a_builtin_key_are_ordered_by_use(db_session: AsyncSession):
    _flow(
        db_session,
        name="phased",
        nodes=[
            {"id": "a", "type": "step", "tags": {"phase": "canary"}},
            {"id": "b", "type": "step", "tags": {"phase": "canary"}},
            {"id": "c", "type": "step", "tags": {"phase": "soak"}},
        ],
    )
    await db_session.commit()

    response = await get_step_tag_keys(response=Response(), db=db_session)

    phase = next(entry for entry in response.keys if entry.key == "phase")
    assert phase.values == [*DEFAULT_TAG_KEYS["phase"], "canary", "soak"]


@pytest.mark.asyncio
async def test_deleted_flows_do_not_suggest_their_tags(db_session: AsyncSession):
    _flow(
        db_session,
        name="gone",
        nodes=[{"id": "a", "type": "step", "tags": {"retired": "yes"}}],
        deleted_at=datetime.now(UTC),
    )
    await db_session.commit()

    response = await get_step_tag_keys(response=Response(), db=db_session)

    assert all(entry.key != "retired" for entry in response.keys)


@pytest.mark.asyncio
async def test_builtin_keys_lead_then_usage_then_name(db_session: AsyncSession):
    _flow(
        db_session,
        name="tagged",
        nodes=[
            {"id": "a", "type": "step", "tags": {"env": "prod", "zone": "a", "team": "net"}},
            {"id": "b", "type": "step", "tags": {"zone": "b"}},
        ],
    )
    await db_session.commit()

    response = await get_step_tag_keys(response=Response(), db=db_session)

    assert [entry.key for entry in response.keys] == ["phase", "kind", "zone", "env", "team"]


@pytest.mark.asyncio
async def test_the_static_path_is_routed_before_the_flow_id_catch_all(
    api_client: httpx.AsyncClient,
):
    """``GET /flows/step-tag-keys`` must answer with suggestions over HTTP.

    The lifecycle router owns ``GET /flows/{flow_id}``; if it registered first,
    Starlette would hand this request to it and FastAPI would 422 on parsing
    ``step-tag-keys`` as a UUID -- the editor would then have no suggestions
    at all. Calling the handler directly cannot see that, so this test goes
    through the app. (The UI reaches the same route as ``/api/flows/...``
    through its reverse proxy; the app itself mounts it without the prefix.)
    """
    response = await api_client.get("/flows/step-tag-keys")

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    by_key = {entry["key"]: entry for entry in response.json()["keys"]}
    assert by_key["phase"]["builtin"] is True
    assert by_key["phase"]["values"] == list(DEFAULT_TAG_KEYS["phase"])
    assert by_key["kind"]["builtin"] is True
