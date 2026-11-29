# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The flow egress policy actually reaches the code that enforces it.

Both ends of the egress feature are covered elsewhere — persistence in
``test_flow_network_policy.py``, admission in ``test_flow_container_security.py``,
enforcement in ``tests/worker/test_egress_*`` — but the *carriage* between them
was not, and it is a silent-fail-open path: a policy that never arrives is
indistinguishable from ``open`` at every point downstream
(``resolve_effective_egress(None, {})`` is open, which skips container
enforcement entirely and makes the worker-side gate a no-op). Losing either
assignment pinned here would disable every flow egress policy in the product
while every other test still passed.

Hop 1 (here): flow definition -> the Temporal workflow start payload.
Hop 2 (tests/worker/test_egress_gate.py): workflow input -> StepInput.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api.models import FlowDefinition, FlowDefinitionVersion
from apps.api.schemas import RunCreate
from apps.api.services.runs import create_run_from_request

_POLICY = {"egress": {"mode": "allow-listed", "allow": ["172.20.30.0/24:22/tcp"], "deny": []}}


def _graph_definition(network_policy: dict | None) -> dict:
    definition: dict = {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "end", "type": "terminal", "status": "SUCCESS"},
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "start",
                    "target": "end",
                    "source_outcome": "success",
                },
            ],
        }
    }
    if network_policy is not None:
        definition["network_policy"] = network_policy
    return definition


@pytest.fixture
def fake_temporal(monkeypatch):
    """Capture start_workflow calls instead of talking to Temporal."""
    calls: list[dict] = []

    class _FakeTemporalClient:
        async def start_workflow(self, name, payload, **kwargs):
            calls.append({"name": name, "payload": payload, **kwargs})
            return SimpleNamespace(result_run_id="temporal-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)
    return calls


async def _make_committed_flow(db_session, org_id, name, network_policy):
    definition = _graph_definition(network_policy)
    flow = FlowDefinition(
        id=uuid4(),
        name=name,
        definition_json=definition,
        version=1,
        committed_version=1,
        org_id=org_id,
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
    return flow


@pytest.mark.asyncio
async def test_network_policy_rides_the_workflow_start_payload(
    db_session, default_org, fake_temporal
):
    flow = await _make_committed_flow(db_session, default_org.id, "Policied Flow", _POLICY)

    await create_run_from_request(
        db_session,
        RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
        created_by="tester",
        run_org_id=default_org.id,
    )

    (call,) = fake_temporal
    # Verbatim: the worker re-parses it with resolve_effective_egress, so any
    # reshaping here changes the enforced policy.
    assert call["payload"]["network_policy"] == _POLICY


@pytest.mark.asyncio
async def test_flow_without_policy_sends_none(db_session, default_org, fake_temporal):
    flow = await _make_committed_flow(db_session, default_org.id, "Open Flow", None)

    await create_run_from_request(
        db_session,
        RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
        created_by="tester",
        run_org_id=default_org.id,
    )

    (call,) = fake_temporal
    # The key must still be present: the workflow's dataclass default is None,
    # so a *missing* key and an explicit None agree — but only an explicit key
    # proves the assignment survived a refactor.
    assert "network_policy" in call["payload"]
    assert call["payload"]["network_policy"] is None
