# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Persistence of the flow-level network (egress) policy.

The admission-gate semantics (narrowing vs widening) live in
``tests/api/test_flow_container_security.py``; this module covers the schema
coherence rules and the create/update round-trip, including the invariant
that an all-defaults policy is not persisted at all.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.routers.flows import create_flow, update_flow
from apps.api.schemas import (
    FlowDefinitionCreate,
    FlowEgressPolicy,
    FlowGraphDefinition,
    FlowGraphEdge,
    FlowGraphNode,
    FlowGraphNodeType,
    FlowNetworkPolicy,
)


def _principal(*roles: str) -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=list(roles))


def _flow_create(
    name: str, network_policy: FlowNetworkPolicy | None = None
) -> FlowDefinitionCreate:
    return FlowDefinitionCreate(
        name=name,
        graph=FlowGraphDefinition(
            nodes=[
                FlowGraphNode(id="start", type=FlowGraphNodeType.START, name="Start"),
                FlowGraphNode(id="end", type=FlowGraphNodeType.TERMINAL, name="End"),
            ],
            edges=[FlowGraphEdge(source="start", source_outcome="start", target="end")],
        ),
        network_policy=network_policy,
    )


# ── Schema coherence ──────────────────────────────────────────────────────────


def test_deny_all_takes_no_rules() -> None:
    with pytest.raises(ValidationError, match="does not take allow/deny rules"):
        FlowEgressPolicy(mode="deny-all", deny=["10.0.0.0/8"])


def test_allow_listed_requires_allow_rules() -> None:
    with pytest.raises(ValidationError, match="requires at least one allow rule"):
        FlowEgressPolicy(mode="allow-listed")


def test_open_takes_no_allow_rules() -> None:
    with pytest.raises(ValidationError, match="does not take allow rules"):
        FlowEgressPolicy(mode="open", allow=["10.0.0.0/8"])


def test_rules_are_validated_and_stripped() -> None:
    policy = FlowEgressPolicy(mode="allow-listed", allow=[" 172.20.30.0/24 "])
    assert policy.allow == ["172.20.30.0/24"]
    with pytest.raises(ValidationError, match="invalid egress rule"):
        FlowEgressPolicy(mode="allow-listed", allow=["not a rule"])


# ── Persistence round-trip ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_active_policy_round_trips_through_create_and_update(
    db_session: AsyncSession,
) -> None:
    policy = FlowNetworkPolicy(
        egress=FlowEgressPolicy(mode="allow-listed", allow=["172.20.30.0/24", "dind:3000"])
    )
    created = await create_flow(
        _flow_create("Egress Flow", policy), _principal("operator"), db_session
    )
    assert created.definition_json["network_policy"] == policy.model_dump()

    updated = await update_flow(
        created.id,
        _flow_create("Egress Flow", FlowNetworkPolicy(egress=FlowEgressPolicy(mode="deny-all"))),
        _principal("operator"),
        db_session,
    )
    assert updated.definition_json["network_policy"]["egress"]["mode"] == "deny-all"


@pytest.mark.asyncio
async def test_inert_policy_is_not_persisted(db_session: AsyncSession) -> None:
    created = await create_flow(
        _flow_create("Open Flow", FlowNetworkPolicy()), _principal("operator"), db_session
    )
    assert "network_policy" not in created.definition_json


@pytest.mark.asyncio
async def test_update_without_policy_clears_it(db_session: AsyncSession) -> None:
    policy = FlowNetworkPolicy(egress=FlowEgressPolicy(mode="deny-all"))
    created = await create_flow(
        _flow_create("Transient Flow", policy), _principal("operator"), db_session
    )
    assert "network_policy" in created.definition_json

    updated = await update_flow(
        created.id, _flow_create("Transient Flow"), _principal("operator"), db_session
    )
    assert "network_policy" not in updated.definition_json


@pytest.mark.asyncio
async def test_open_with_deny_rules_is_active_and_persisted(db_session: AsyncSession) -> None:
    policy = FlowNetworkPolicy(egress=FlowEgressPolicy(mode="open", deny=["169.254.169.254/32"]))
    created = await create_flow(
        _flow_create("Deny Flow", policy), _principal("operator"), db_session
    )
    assert created.definition_json["network_policy"] == policy.model_dump()
