# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for GET /variable-contexts endpoint."""

from contextlib import contextmanager
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    FlowDefinition,
    FlowDefinitionVersion,
    Organization,
    Secret,
    SecretBackend,
    Variable,
)
from apps.api.routers.variable_contexts import (
    TemplateValidateRequest,
    VariableContextRequest,
    VariableContextResponse,
    _build_global_variables_scope,
    list_variable_contexts,
    list_variable_contexts_post,
    validate_template,
)
from apps.api.tenancy import current_org_id, shared_org_id
from packages.core.templates.resolver import create_jinja_env
from tests.tenancy_helpers import DEFAULT_ORG_CTX

# Handlers are invoked directly in this module; supply the default org context
# that RBACMiddleware would attach on a real request.
_ORG = DEFAULT_ORG_CTX

# ============================================================
# Helpers
# ============================================================


def _async_client(client):
    """Async stand-in for ``get_backend_client_for(db, backend)`` returning ``client``."""

    async def _get(_db, _backend):
        return client

    return _get


def _async_value(value):
    """Async stand-in returning ``value`` regardless of arguments."""

    async def _get(*_args, **_kwargs):
        return value

    return _get


def _make_variable(db: AsyncSession, name: str, *, description: str | None = None) -> Variable:
    v = Variable(
        id=uuid4(),
        org_id=None,
        name=name,
        value=f"val-{name}",
        description=description,
    )
    db.add(v)
    return v


def _make_secret(
    db: AsyncSession,
    name: str,
    *,
    backend: SecretBackend | None = None,
    folder: str = "orgs/default/secrets",
) -> Secret:
    s = Secret(
        id=uuid4(),
        org_id=None,
        name=name,
        backend_id=backend.id if backend else None,
        folder=folder,
    )
    db.add(s)
    return s


def _make_backend(
    db: AsyncSession, *, tag: str = "vault_local", scheme: str = "vault"
) -> SecretBackend:
    b = SecretBackend(
        id=uuid4(),
        tag=tag,
        scheme=scheme,
        name=f"Backend {tag}",
        type="vault_kv2",
        config={},
    )
    db.add(b)
    return b


# ============================================================
# No flow_id — returns global scopes
# ============================================================


@pytest.mark.asyncio
async def test_list_contexts_without_flow_id(db_session: AsyncSession):
    _make_variable(db_session, "site_id", description="Primary site ID")
    await db_session.commit()

    resp = await list_variable_contexts(org=_ORG, flow_id=None, context=None, db=db_session)
    assert isinstance(resp, VariableContextResponse)

    scope_names = [s.scope for s in resp.scopes]
    assert "global_variables" in scope_names
    assert "secrets" in scope_names
    assert "environment" not in scope_names
    assert "run_metadata" in scope_names
    assert "device_context" in scope_names
    # Flow-specific scopes should NOT be present
    assert "flow_inputs" not in scope_names
    assert "step_outputs" not in scope_names

    # Check the variable we just created shows up
    gv = next(s for s in resp.scopes if s.scope == "global_variables")
    names = [e.name for e in gv.variables]
    assert "site_id" in names
    entry = next(e for e in gv.variables if e.name == "site_id")
    assert entry.insert_text == "{{ vars['site_id'] }}"
    assert entry.description == "Primary site ID"


# ============================================================
# With flow_id — includes flow inputs + step outputs
# ============================================================


@pytest.mark.asyncio
async def test_list_contexts_with_flow_id(db_session: AsyncSession):
    flow = FlowDefinition(
        id=uuid4(),
        name="Test Flow",
        definition_json={
            "version": "1.0",
            "form": {
                "nodes": [
                    {
                        "id": "field_target_version",
                        "kind": "field",
                        "position_x": 0,
                        "position_y": 0,
                        "data": {
                            "field_id": "target_version",
                            "field_type": "core.text",
                            "label": "Target Version",
                            "description": "Target OS version",
                        },
                    },
                    {
                        "id": "field_dry_run",
                        "kind": "field",
                        "position_x": 0,
                        "position_y": 120,
                        "data": {
                            "field_id": "dry_run",
                            "field_type": "core.bool",
                            "label": "Dry Run",
                        },
                    },
                ],
                "edges": [],
            },
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {"id": "check_ssh", "type": "step", "name": "Check SSH"},
                    {"id": "apply_cfg", "type": "step", "name": "Apply Config"},
                    {"id": "end", "type": "terminal", "name": "End"},
                ],
                "edges": [],
            },
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG, flow_id=flow.id, node_id=None, context=None, db=db_session
    )
    scope_names = [s.scope for s in resp.scopes]

    # Flow-specific scopes should be present
    assert "flow_inputs" in scope_names
    assert "step_outputs" in scope_names

    # Check flow inputs
    fi = next(s for s in resp.scopes if s.scope == "flow_inputs")
    input_names = [e.name for e in fi.variables]
    assert "target_version" in input_names
    assert "dry_run" in input_names
    tv = next(e for e in fi.variables if e.name == "target_version")
    assert tv.insert_text == "{{ inputs['target_version'] }}"
    assert tv.description == "Target OS version"

    # Check step outputs — now grouped by node
    so = next(s for s in resp.scopes if s.scope == "step_outputs")
    assert so.groups is not None
    group_ids = [g.group_id for g in so.groups]
    assert "check_ssh" in group_ids
    assert "apply_cfg" in group_ids
    # start/end nodes should NOT produce groups
    assert "start" not in group_ids
    assert "end" not in group_ids
    # Verify entries within a group
    ssh_group = next(g for g in so.groups if g.group_id == "check_ssh")
    ssh_names = [e.name for e in ssh_group.entries]
    assert "check_ssh.summary" in ssh_names
    assert ssh_group.label == "Check SSH"


@pytest.mark.asyncio
async def test_flow_inputs_exclude_target_routed_interface_fields(db_session: AsyncSession):
    flow = FlowDefinition(
        id=uuid4(),
        name="Interface Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {"id": "end", "type": "terminal", "name": "End"},
                ],
                "edges": [],
            },
            "form": {
                "nodes": [
                    {
                        "id": "sec1",
                        "kind": "section",
                        "position_x": 0,
                        "position_y": 0,
                        "data": {"label": "Targets"},
                    },
                    {
                        "id": "dev1",
                        "kind": "field",
                        "parent_id": "sec1",
                        "position_x": 10,
                        "position_y": 10,
                        "data": {
                            "field_type": "inventory.device",
                            "label": "Primary device",
                            "config": {
                                "role": "primary",
                                "option_source": {"kind": "inventory.devices"},
                            },
                        },
                    },
                    {
                        "id": "txt1",
                        "kind": "field",
                        "parent_id": "sec1",
                        "position_x": 10,
                        "position_y": 120,
                        "data": {
                            "field_id": "change_ticket",
                            "field_type": "core.text",
                            "label": "Change ticket",
                        },
                    },
                ],
                "edges": [],
            },
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG, flow_id=flow.id, node_id=None, context=None, db=db_session
    )
    flow_inputs = next(s for s in resp.scopes if s.scope == "flow_inputs")
    names = [entry.name for entry in flow_inputs.variables]

    assert "change_ticket" in names
    assert "primary" not in names


@pytest.mark.asyncio
async def test_post_variable_contexts_uses_override_interface_graph_without_flow_id(
    db_session: AsyncSession,
):
    response = await list_variable_contexts_post(
        org=_ORG,
        body=VariableContextRequest(
            context="flow",
            definition_json={
                "graph": {"nodes": [], "edges": []},
                "form": {
                    "nodes": [
                        {
                            "id": "sec1",
                            "kind": "section",
                            "position_x": 0,
                            "position_y": 0,
                            "data": {"label": "Parameters"},
                        },
                        {
                            "id": "field1",
                            "kind": "field",
                            "parent_id": "sec1",
                            "position_x": 10,
                            "position_y": 10,
                            "data": {
                                "field_id": "change_ticket",
                                "field_type": "core.text",
                                "label": "Change ticket",
                            },
                        },
                    ],
                    "edges": [],
                },
            },
        ),
        db=db_session,
    )

    flow_inputs = next(scope for scope in response.scopes if scope.scope == "flow_inputs")
    assert [entry.name for entry in flow_inputs.variables] == ["change_ticket"]


@pytest.mark.asyncio
async def test_post_variable_contexts_override_interface_graph_replaces_persisted_one(
    db_session: AsyncSession,
):
    flow = FlowDefinition(
        id=uuid4(),
        name="Override Interface Flow",
        definition_json={
            "graph": {"nodes": [], "edges": []},
            "inputs": {
                "legacy_ticket": {
                    "type": "string",
                    "description": "Persisted legacy input",
                }
            },
            "form": {
                "nodes": [
                    {
                        "id": "sec1",
                        "kind": "section",
                        "position_x": 0,
                        "position_y": 0,
                        "data": {"label": "Persisted"},
                    },
                    {
                        "id": "field1",
                        "kind": "field",
                        "parent_id": "sec1",
                        "position_x": 10,
                        "position_y": 10,
                        "data": {
                            "field_id": "persisted_ticket",
                            "field_type": "core.text",
                            "label": "Persisted ticket",
                        },
                    },
                ],
                "edges": [],
            },
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    response = await list_variable_contexts_post(
        org=_ORG,
        body=VariableContextRequest(
            flow_id=flow.id,
            context="flow",
            definition_json={
                "form": {
                    "nodes": [
                        {
                            "id": "sec1",
                            "kind": "section",
                            "position_x": 0,
                            "position_y": 0,
                            "data": {"label": "Override"},
                        },
                        {
                            "id": "field1",
                            "kind": "field",
                            "parent_id": "sec1",
                            "position_x": 10,
                            "position_y": 10,
                            "data": {
                                "field_id": "override_ticket",
                                "field_type": "core.text",
                                "label": "Override ticket",
                            },
                        },
                    ],
                    "edges": [],
                }
            },
        ),
        db=db_session,
    )

    flow_inputs = next(scope for scope in response.scopes if scope.scope == "flow_inputs")
    names = [entry.name for entry in flow_inputs.variables]

    assert "override_ticket" in names
    assert "persisted_ticket" not in names
    assert "legacy_ticket" not in names


@pytest.mark.asyncio
async def test_validate_template_accepts_interface_only_input_references(
    db_session: AsyncSession,
):
    flow = FlowDefinition(
        id=uuid4(),
        name="Template Validation Flow",
        definition_json={
            "graph": {"nodes": [], "edges": []},
            "form": {
                "nodes": [
                    {
                        "id": "sec1",
                        "kind": "section",
                        "position_x": 0,
                        "position_y": 0,
                        "data": {"label": "Parameters"},
                    },
                    {
                        "id": "field1",
                        "kind": "field",
                        "parent_id": "sec1",
                        "position_x": 10,
                        "position_y": 10,
                        "data": {
                            "field_id": "change_ticket",
                            "field_type": "core.text",
                            "label": "Change ticket",
                        },
                    },
                ],
                "edges": [],
            },
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    response = await validate_template(
        body=TemplateValidateRequest(
            flow_id=flow.id,
            template="{{ inputs['change_ticket'] }}",
        ),
        db=db_session,
    )

    assert response.valid is True
    assert "Input 'change_ticket' not found in flow definition" not in response.warnings


@pytest.mark.asyncio
async def test_validate_template_accepts_control_flow_context(db_session: AsyncSession):
    """run.vars / loop / loops roots and steps.<control-flow-node> references
    must not be flagged as unknown (regression: set_vars expressions using
    run.vars warned "Unknown variable 'run'")."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Control Flow Validation Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "br", "type": "branch", "name": "B"},
                    {"id": "lp", "type": "loop", "name": "L"},
                    {
                        "id": "sv",
                        "type": "set_vars",
                        "name": "V",
                        "assignments": [{"name": "counter", "expr": "1"}],
                    },
                ],
                "edges": [],
            },
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    response = await validate_template(
        body=TemplateValidateRequest(
            flow_id=flow.id,
            template=(
                "{{ (run.vars.counter | default(0) | int) + loop.index }} "
                "{{ loops.lp.item }} {{ steps.br.output.chosen }} "
                "{{ steps.lp.output.results }} {{ steps.sv.output }}"
            ),
        ),
        db=db_session,
    )

    assert response.valid is True
    assert response.warnings == []


@pytest.mark.asyncio
async def test_validate_template_warns_on_unknown_run_var_and_namespace(
    db_session: AsyncSession,
):
    """run.vars.<name> must be set by some Set Variables node, and run.<other>
    is not a namespace at all — both warn (never error: static analysis)."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Run Vars Warning Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {
                        "id": "sv",
                        "type": "set_vars",
                        "name": "V",
                        "assignments": [{"name": "counter", "expr": "1"}],
                    },
                ],
                "edges": [],
            },
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    response = await validate_template(
        body=TemplateValidateRequest(
            flow_id=flow.id,
            template="{{ run.vars.attempts }} {{ run.foo }}",
        ),
        db=db_session,
    )

    assert response.valid is True
    assert any("'attempts' is not set by any Set Variables node" in w for w in response.warnings)
    assert any("Unknown run namespace 'run.foo'" in w for w in response.warnings)


def _flow_with_target_field() -> FlowDefinition:
    """A flow whose interface declares one target-routed device field."""
    return FlowDefinition(
        id=uuid4(),
        name="Targets Validation Flow",
        definition_json={
            "graph": {"nodes": [], "edges": []},
            "form": {
                "nodes": [
                    {
                        "id": "sec1",
                        "kind": "section",
                        "position_x": 0,
                        "position_y": 0,
                        "data": {"label": "Targets"},
                    },
                    {
                        "id": "field1",
                        "kind": "field",
                        "parent_id": "sec1",
                        "position_x": 10,
                        "position_y": 10,
                        "data": {
                            "field_id": "baseline_targets",
                            "field_type": "inventory.device",
                            "label": "Baseline targets",
                        },
                    },
                ],
                "edges": [],
            },
        },
        version=1,
    )


@pytest.mark.asyncio
async def test_validate_template_accepts_targets_references(db_session: AsyncSession):
    """{{ targets.<role> }} is the per-role device list the worker binds at run
    start (regression: loop items expressions over targets warned "Unknown
    variable 'targets'"). Roles declared by target-routed interface fields
    validate deeply; a role the contract doesn't declare warns."""
    flow = _flow_with_target_field()
    db_session.add(flow)
    await db_session.commit()

    response = await validate_template(
        body=TemplateValidateRequest(
            flow_id=flow.id,
            template="{{ targets.baseline_targets | map(attribute='name') | list }}",
        ),
        db=db_session,
    )
    assert response.valid is True
    assert response.warnings == []

    response = await validate_template(
        body=TemplateValidateRequest(flow_id=flow.id, template="{{ targets.wrong_role }}"),
        db=db_session,
    )
    assert response.valid is True
    assert any("Target role 'wrong_role' not found" in w for w in response.warnings)


@pytest.mark.asyncio
async def test_validate_template_targets_quiet_without_declared_roles(db_session: AsyncSession):
    """Flows without target-routed fields can still receive related_targets via
    raw API payloads, so role references lint quiet instead of warning."""
    response = await validate_template(
        body=TemplateValidateRequest(template="{{ targets.api_supplied_role }}"),
        db=db_session,
    )
    assert response.valid is True
    assert response.warnings == []


@pytest.mark.asyncio
async def test_picker_exposes_targets_scope_for_target_fields(db_session: AsyncSession):
    """Target-routed interface fields surface as a Target Devices scope
    ({{ targets['<role>'] }}), not under Flow Inputs."""
    flow = _flow_with_target_field()
    db_session.add(flow)
    await db_session.commit()

    response = await list_variable_contexts_post(
        org=_ORG,
        body=VariableContextRequest(flow_id=flow.id, context="flow"),
        db=db_session,
    )

    targets_scope = next(scope for scope in response.scopes if scope.scope == "targets")
    assert [entry.name for entry in targets_scope.variables] == ["targets.baseline_targets"]
    assert targets_scope.variables[0].insert_text == "{{ targets['baseline_targets'] }}"
    flow_inputs = next(scope for scope in response.scopes if scope.scope == "flow_inputs")
    assert "baseline_targets" not in [entry.name for entry in flow_inputs.variables]


# ============================================================
# Secrets scope: per-secret groups + real keys + fallback
# ============================================================


@pytest.mark.asyncio
async def test_secrets_scope_skips_secrets_without_enumerable_keys(
    db_session: AsyncSession, monkeypatch
):
    """Without a working backend client, the secret produces no enumerable
    keys and is therefore omitted from the picker entirely — we no longer
    emit a placeholder `<custom key>` entry."""
    backend = _make_backend(db_session, tag="aws_sm", scheme="aws")
    _make_secret(db_session, "api_key", backend=backend, folder="prod/keys")
    await db_session.commit()

    # Force backend client lookup to return None so no real keys are read.
    # NOTE: variable_contexts imports `get_backend_client_for` into its own
    # namespace (`from ..services.secret_clients import get_backend_client_for`), so
    # patching `secret_clients.get_backend_client_for` would not affect the binding the
    # endpoint actually uses. Patch the local binding instead.
    from apps.api.routers import variable_contexts

    monkeypatch.setattr(variable_contexts, "discover_unmanaged_backend_secrets", _async_value([]))
    monkeypatch.setattr(variable_contexts, "get_backend_client_for", _async_client(None))

    resp = await list_variable_contexts(org=_ORG, flow_id=None, context=None, db=db_session)
    secrets_scope = next(s for s in resp.scopes if s.scope == "secrets")

    assert secrets_scope.variables == []
    group_labels = [g.label for g in (secrets_scope.groups or [])]
    assert "api_key" not in group_labels


@pytest.mark.asyncio
async def test_secrets_scope_lists_real_backend_keys(db_session: AsyncSession, monkeypatch):
    """When the backend client returns keys, each key becomes its own
    ready-to-insert entry. No placeholder fallback is appended."""
    backend = _make_backend(db_session, tag="vault_local", scheme="vault")
    _make_secret(db_session, "device_ssh", backend=backend, folder="ssh/admin")
    await db_session.commit()

    class _StubClient:
        def read(self, folder: str) -> dict:
            assert folder == "ssh/admin"
            return {"username": "admin", "password": "s3cret"}

    from apps.api.routers import variable_contexts

    monkeypatch.setattr(variable_contexts, "discover_unmanaged_backend_secrets", _async_value([]))
    monkeypatch.setattr(variable_contexts, "get_backend_client_for", _async_client(_StubClient()))

    resp = await list_variable_contexts(org=_ORG, flow_id=None, context=None, db=db_session)
    secrets_scope = next(s for s in resp.scopes if s.scope == "secrets")
    assert secrets_scope.groups is not None
    group = next(g for g in secrets_scope.groups if g.label == "device_ssh")

    by_name = {e.name: e for e in group.entries}
    assert by_name["username"].insert_text == "{{ secret('vault://ssh/admin/username') }}"
    assert by_name["password"].insert_text == "{{ secret('vault://ssh/admin/password') }}"
    # No `<custom key>` fallback is emitted.
    assert "<custom key>" not in by_name


@pytest.mark.asyncio
async def test_secrets_scope_falls_back_when_backend_read_fails(
    db_session: AsyncSession, monkeypatch
):
    """If the backend client raises, the secret group is omitted entirely —
    the picker must never 5xx and must not show a useless empty group."""
    backend = _make_backend(db_session, tag="vault_local", scheme="vault")
    _make_secret(db_session, "broken", backend=backend, folder="ssh/broken")
    await db_session.commit()

    class _BoomClient:
        def read(self, folder: str) -> dict:
            raise RuntimeError("vault is down")

    from apps.api.routers import variable_contexts

    monkeypatch.setattr(variable_contexts, "discover_unmanaged_backend_secrets", _async_value([]))
    monkeypatch.setattr(variable_contexts, "get_backend_client_for", _async_client(_BoomClient()))

    resp = await list_variable_contexts(org=_ORG, flow_id=None, context=None, db=db_session)
    secrets_scope = next(s for s in resp.scopes if s.scope == "secrets")
    group_labels = [g.label for g in (secrets_scope.groups or [])]
    assert "broken" not in group_labels


@pytest.mark.asyncio
async def test_secrets_scope_skips_secrets_without_backend_scheme(db_session: AsyncSession):
    _make_secret(db_session, "orphaned_secret", backend=None, folder="prod/orphaned")
    await db_session.commit()

    resp = await list_variable_contexts(org=_ORG, flow_id=None, context=None, db=db_session)
    secrets_scope = next(s for s in resp.scopes if s.scope == "secrets")

    assert secrets_scope.variables == []
    group_labels = [g.label for g in (secrets_scope.groups or [])]
    assert "orphaned_secret" not in group_labels


@pytest.mark.asyncio
async def test_secrets_scope_includes_unmanaged_backend_secrets(
    db_session: AsyncSession, monkeypatch
):
    """Secrets that exist in a backend but were not created via Hegemony appear in
    the picker with their real keys, labelled with the backend tag."""
    backend = _make_backend(db_session, tag="opcloud", scheme="op")
    await db_session.commit()

    class _StubClient:
        def read(self, folder: str) -> dict:
            assert folder == "Engineering/database"
            return {"password": "s3cret"}

    from apps.api.routers import variable_contexts

    monkeypatch.setattr(
        variable_contexts,
        "discover_unmanaged_backend_secrets",
        _async_value([(backend, "Engineering/database")]),
    )
    monkeypatch.setattr(variable_contexts, "get_backend_client_for", _async_client(_StubClient()))

    resp = await list_variable_contexts(org=_ORG, flow_id=None, context=None, db=db_session)
    secrets_scope = next(s for s in resp.scopes if s.scope == "secrets")

    assert secrets_scope.groups
    unmanaged = next(g for g in secrets_scope.groups if g.group_id.startswith("unmanaged:"))
    assert unmanaged.label == "database (opcloud)"
    entry = unmanaged.entries[0]
    assert entry.name == "password"
    assert entry.insert_text == "{{ secret('op://Engineering/database/password') }}"


# ============================================================
# 404 for unknown flow_id
# ============================================================


@pytest.mark.asyncio
async def test_list_contexts_unknown_flow_returns_404(db_session: AsyncSession):
    with pytest.raises(HTTPException) as exc_info:
        await list_variable_contexts(org=_ORG, flow_id=uuid4(), context=None, db=db_session)
    assert exc_info.value.status_code == 404


# ============================================================
# Phase 2: context parameter tests
# ============================================================


@pytest.mark.asyncio
async def test_context_notification_returns_expected_scopes(db_session: AsyncSession):
    _make_variable(db_session, "host", description="SMTP host")
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG, flow_id=None, context="notification", db=db_session
    )
    scope_names = [s.scope for s in resp.scopes]

    # Destination-config fields resolve env()/secret()/vars (worker-side) only.
    assert "global_variables" in scope_names
    assert "secrets" in scope_names
    assert "environment" not in scope_names

    # Per-event fields belong to "notification_template", not destination config;
    # run/step metadata and flow/device scopes do not resolve here either.
    assert "notification_event_fields" not in scope_names
    assert "run_metadata" not in scope_names
    assert "step_metadata" not in scope_names
    assert "device_context" not in scope_names
    assert "flow_inputs" not in scope_names
    assert "step_outputs" not in scope_names


@pytest.mark.asyncio
async def test_context_notification_event_fields_entries(db_session: AsyncSession):
    resp = await list_variable_contexts(
        org=_ORG, flow_id=None, context="notification_template", db=db_session
    )
    nef = next(s for s in resp.scopes if s.scope == "notification_event_fields")
    entry_names = [e.name for e in nef.variables]

    # Structured run.* names only — no flat legacy aliases.
    for expected in [
        "event",
        "event_display",
        "ui_base_url",
        "run.name",
        "run.flow_name",
        "run.status",
        "run.flow_version",
        "run.started_at",
        "run.finished_at",
        "run.error_message",
        "run.failed_at_step_id",
        "target_lines",
    ]:
        assert expected in entry_names, f"Missing entry: {expected}"

    # approval.* only applies to approval nodes -- not run-event subscriptions.
    assert not any(name.startswith("approval.") for name in entry_names)

    # 'extra' is plumbing that no dispatch path populates -- it must NOT be
    # advertised (it would always render empty).
    assert "extra" not in entry_names

    for legacy in ["title", "body", "severity", "link", "flow_name", "run_id", "event_type"]:
        assert legacy not in entry_names, f"Legacy alias should be gone: {legacy}"


@pytest.mark.asyncio
async def test_context_approval_template_includes_approval_fields(db_session: AsyncSession):
    """The approval node context adds approval.* on top of the run-event fields."""
    resp = await list_variable_contexts(
        org=_ORG, flow_id=None, context="approval_template", db=db_session
    )
    nef = next(s for s in resp.scopes if s.scope == "notification_event_fields")
    entry_names = [e.name for e in nef.variables]

    for expected in [
        "event",
        "run.name",
        "run.status",
        "approval.title",
        "approval.message",
        "approval.status",
        "approval.decided_by",
        "approval.decision_comment",
        "target_lines",
    ]:
        assert expected in entry_names, f"Missing entry: {expected}"


@pytest.mark.asyncio
async def test_context_notification_step_adds_event_fields_and_step_outputs(
    db_session: AsyncSession,
):
    """The in-flow notification handler context = event fields + step outputs + vars/secret/env."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Notify Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {"id": "collect", "type": "step", "name": "Collect"},
                    {"id": "notify", "type": "step", "name": "Notify"},
                ],
                "edges": [
                    {"source": "start", "target": "collect"},
                    {"source": "collect", "target": "notify"},
                ],
            },
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG, flow_id=flow.id, node_id="notify", context="notification_step", db=db_session
    )
    scope_names = [s.scope for s in resp.scopes]

    assert "notification_event_fields" in scope_names
    assert "step_outputs" in scope_names
    assert "global_variables" in scope_names
    assert "secrets" in scope_names
    assert "environment" not in scope_names
    # Not a flow-config context: no run/step metadata, device, or flow inputs.
    assert "run_metadata" not in scope_names
    assert "device_context" not in scope_names
    assert "flow_inputs" not in scope_names

    # Step outputs are predecessor-filtered: 'collect' precedes 'notify'.
    step_scope = next(s for s in resp.scopes if s.scope == "step_outputs")
    group_ids = [g.group_id for g in (step_scope.groups or [])]
    assert "collect" in group_ids
    assert "notify" not in group_ids


@pytest.mark.asyncio
async def test_context_notification_step_includes_nested_child_outputs(
    db_session: AsyncSession,
):
    child_definition = {
        "graph": {"nodes": [], "edges": []},
        "outputs": {
            "ticket_id": {
                "label": "Ticket ID",
                "type": "string",
                "expression": "{{ inputs['change_ticket'] }}",
            }
        },
    }
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=child_definition,
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Notify Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {
                        "id": "launch-child",
                        "type": "step",
                        "name": "Launch Child",
                        "handler": "flow.run",
                        "params": {
                            "flow_id": str(child_flow.id),
                            "version": 1,
                            "wait_for_completion": True,
                        },
                    },
                    {"id": "notify", "type": "step", "name": "Notify"},
                ],
                "edges": [
                    {"source": "start", "target": "launch-child"},
                    {"source": "launch-child", "target": "notify"},
                ],
            },
        },
        version=1,
    )
    db_session.add_all([child_flow, child_version, parent_flow])
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG,
        flow_id=parent_flow.id,
        node_id="notify",
        context="notification_step",
        db=db_session,
    )

    step_scope = next(s for s in resp.scopes if s.scope == "step_outputs")
    launch_child_group = next(g for g in (step_scope.groups or []) if g.group_id == "launch-child")

    assert "launch-child.outputs.ticket_id" in {entry.name for entry in launch_child_group.entries}


@pytest.mark.asyncio
async def test_context_notification_step_resolves_latest_child_outputs_when_version_omitted(
    db_session: AsyncSession,
):
    child_definition = {
        "graph": {"nodes": [], "edges": []},
        "outputs": {
            "ticket_id": {
                "label": "Ticket ID",
                "type": "string",
                "expression": "{{ inputs['change_ticket'] }}",
            }
        },
    }
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=child_definition,
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Notify Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {
                        "id": "launch-child",
                        "type": "step",
                        "name": "Launch Child",
                        "handler": "flow.run",
                        "params": {
                            "flow_id": str(child_flow.id),
                            "wait_for_completion": True,
                        },
                    },
                    {"id": "notify", "type": "step", "name": "Notify"},
                ],
                "edges": [
                    {"source": "start", "target": "launch-child"},
                    {"source": "launch-child", "target": "notify"},
                ],
            },
        },
        version=1,
    )
    db_session.add_all([child_flow, child_version, parent_flow])
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG,
        flow_id=parent_flow.id,
        node_id="notify",
        context="notification_step",
        db=db_session,
    )

    step_scope = next(s for s in resp.scopes if s.scope == "step_outputs")
    launch_child_group = next(g for g in (step_scope.groups or []) if g.group_id == "launch-child")

    assert "launch-child.outputs.ticket_id" in {entry.name for entry in launch_child_group.entries}


@pytest.mark.asyncio
async def test_context_notification_step_resolves_child_outputs_by_flow_name(
    db_session: AsyncSession,
):
    """A ``flow_name`` reference contributes child outputs like a ``flow_id`` one.

    Imported bundles reference child flows by name (UUIDs are assigned per
    instance), so the picker must resolve those the same way the launcher does.
    """
    child_definition = {
        "graph": {"nodes": [], "edges": []},
        "outputs": {
            "ticket_id": {
                "label": "Ticket ID",
                "type": "string",
                "expression": "{{ inputs['change_ticket'] }}",
            }
        },
    }
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Flow",
        definition_json=child_definition,
        version=1,
        committed_version=1,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Notify Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {
                        "id": "launch-child",
                        "type": "step",
                        "name": "Launch Child",
                        "handler": "flow.run",
                        "params": {
                            "flow_name": "Child Flow",
                            "wait_for_completion": True,
                        },
                    },
                    {
                        "id": "launch-missing",
                        "type": "step",
                        "name": "Launch Missing",
                        "handler": "flow.run",
                        "params": {
                            "flow_name": "Nothing Named This",
                            "wait_for_completion": True,
                        },
                    },
                    {"id": "notify", "type": "step", "name": "Notify"},
                ],
                "edges": [
                    {"source": "start", "target": "launch-child"},
                    {"source": "launch-child", "target": "launch-missing"},
                    {"source": "launch-missing", "target": "notify"},
                ],
            },
        },
        version=1,
    )
    db_session.add_all([child_flow, child_version, parent_flow])
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG,
        flow_id=parent_flow.id,
        node_id="notify",
        context="notification_step",
        db=db_session,
    )

    step_scope = next(s for s in resp.scopes if s.scope == "step_outputs")
    groups = step_scope.groups or []
    launch_child_group = next(g for g in groups if g.group_id == "launch-child")
    assert "launch-child.outputs.ticket_id" in {entry.name for entry in launch_child_group.entries}

    # An unresolvable name resolves at run time; it contributes no child outputs.
    missing_group = next((g for g in groups if g.group_id == "launch-missing"), None)
    assert missing_group is None or "launch-missing.outputs.ticket_id" not in {
        entry.name for entry in missing_group.entries
    }


@pytest.mark.asyncio
async def test_context_child_outputs_by_flow_name_prefer_newest_flow(db_session: AsyncSession):
    """Name resolution picks the newest matching flow, mirroring launch time."""
    outputs_for = lambda key: {  # noqa: E731
        "graph": {"nodes": [], "edges": []},
        "outputs": {key: {"label": key, "type": "string", "expression": "{{ 'x' }}"}},
    }
    older = FlowDefinition(
        id=uuid4(),
        name="Twin Flow",
        definition_json=outputs_for("older_output"),
        version=1,
        committed_version=1,
    )
    newer = FlowDefinition(
        id=uuid4(),
        name="Twin Flow",
        definition_json=outputs_for("newer_output"),
        version=4,
        committed_version=4,
    )
    versions = [
        FlowDefinitionVersion(
            id=uuid4(),
            flow_id=older.id,
            version=1,
            definition_json=outputs_for("older_output"),
            schema_version=2,
            message="v1",
            created_by="tester",
        ),
        FlowDefinitionVersion(
            id=uuid4(),
            flow_id=newer.id,
            version=4,
            definition_json=outputs_for("newer_output"),
            schema_version=2,
            message="v4",
            created_by="tester",
        ),
    ]
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {
                        "id": "launch-child",
                        "type": "step",
                        "name": "Launch Child",
                        "handler": "flow.run",
                        "params": {"flow_name": "Twin Flow", "wait_for_completion": True},
                    },
                    {"id": "notify", "type": "step", "name": "Notify"},
                ],
                "edges": [
                    {"source": "start", "target": "launch-child"},
                    {"source": "launch-child", "target": "notify"},
                ],
            },
        },
        version=1,
    )
    db_session.add_all([older, newer, *versions, parent_flow])
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG,
        flow_id=parent_flow.id,
        node_id="notify",
        context="notification_step",
        db=db_session,
    )

    step_scope = next(s for s in resp.scopes if s.scope == "step_outputs")
    launch_child_group = next(g for g in (step_scope.groups or []) if g.group_id == "launch-child")
    names = {entry.name for entry in launch_child_group.entries}
    assert "launch-child.outputs.newer_output" in names
    assert "launch-child.outputs.older_output" not in names


def _template_var_roots(template: str) -> set[str]:
    """Extract the root identifiers a Jinja template references from the context.

    Loop-local names (``{% for line in target_lines %}``) are excluded -- only the
    roots that must come from the render context are returned.
    """
    import re

    loop_vars: set[str] = set()
    for decl in re.findall(r"\bfor\s+([\w,\s]+?)\s+in\s+", template):
        loop_vars.update(part.strip() for part in decl.split(","))

    roots: set[str] = set()
    roots |= set(re.findall(r"\{\{\s*([a-zA-Z_]\w*)", template))  # {{ expr }}
    roots |= set(re.findall(r"\{%\s*if\s+([a-zA-Z_]\w*)", template))  # {% if x %}
    roots |= set(re.findall(r"\bfor\s+[\w,\s]+?\s+in\s+([a-zA-Z_]\w*)", template))  # for .. in x
    return roots - loop_vars


async def _picker_roots(db: AsyncSession, context: str) -> set[str]:
    resp = await list_variable_contexts(org=_ORG, flow_id=None, context=context, db=db)
    nef = next(s for s in resp.scopes if s.scope == "notification_event_fields")
    return {e.name.split(".")[0] for e in nef.variables}


@pytest.mark.asyncio
async def test_notification_template_picker_covers_default_template_vars(db_session: AsyncSession):
    """Each default template's variables must be advertised by its own picker context.

    The flow/run default uses run-event fields (notification_template); the approval
    default additionally uses approval.* (approval_template).
    """
    from apps.api.services.approval_node_templates import APPROVAL_NOTIFICATION_DEFAULT_TEMPLATES
    from apps.api.services.flow_notification_templates import FLOW_NOTIFICATION_DEFAULT_TEMPLATES

    cases = [
        (FLOW_NOTIFICATION_DEFAULT_TEMPLATES, "notification_template"),
        (APPROVAL_NOTIFICATION_DEFAULT_TEMPLATES, "approval_template"),
    ]
    for templates, context in cases:
        picker_roots = await _picker_roots(db_session, context)
        for part in ("title", "body"):
            for root in _template_var_roots(templates[part]):
                assert root in picker_roots, (
                    f"Default template var '{root}' is not advertised in the '{context}' picker"
                )


@pytest.mark.asyncio
async def test_context_notification_template_returns_full_scope(db_session: AsyncSession):
    """Message templates resolve in one pass: event fields + vars/secrets/env."""
    _make_variable(db_session, "host")
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG, flow_id=None, context="notification_template", db=db_session
    )
    scope_names = [s.scope for s in resp.scopes]

    assert "notification_event_fields" in scope_names
    assert "global_variables" in scope_names
    assert "secrets" in scope_names
    assert "environment" not in scope_names
    # Run/step metadata are flow-execution scopes, not notification message scopes.
    assert "run_metadata" not in scope_names
    assert "step_metadata" not in scope_names


@pytest.mark.asyncio
async def test_context_destination_message_returns_title_body_only(db_session: AsyncSession):
    """The webhook payload_template only substitutes the rendered title/body."""
    resp = await list_variable_contexts(
        org=_ORG, flow_id=None, context="destination_message", db=db_session
    )
    scope_names = [s.scope for s in resp.scopes]

    assert scope_names == ["destination_message_fields"]
    assert [e.name for e in resp.scopes[0].variables] == ["title", "body"]


@pytest.mark.asyncio
async def test_context_config_returns_secret_capable_scopes(db_session: AsyncSession):
    _make_variable(db_session, "site_id")
    await db_session.commit()

    resp = await list_variable_contexts(org=_ORG, flow_id=None, context="config", db=db_session)
    scope_names = [s.scope for s in resp.scopes]

    assert "global_variables" in scope_names
    assert "secrets" in scope_names
    assert "environment" not in scope_names

    # API-rendered configuration values can reference secrets, but they do not
    # have per-run/flow/device execution context. Secret backend bootstrap
    # configuration remains the exception and should avoid a picker that offers
    # secret() refs because there may be no usable backend to resolve them yet.
    assert "run_metadata" not in scope_names
    assert "device_context" not in scope_names
    assert "notification_event_fields" not in scope_names


@pytest.mark.asyncio
async def test_context_device_includes_device_scope(db_session: AsyncSession):
    """device context returns config-like scopes plus device.* runtime fields.

    Device credential fields (password, enable secret) commonly reference
    `{{ secret('backend://...') }}`, so the picker must surface the Secrets
    scope. The picker also exposes device.* values used by device-oriented
    templates.
    """
    _make_variable(db_session, "dev_var")
    await db_session.commit()

    resp = await list_variable_contexts(org=_ORG, flow_id=None, context="device", db=db_session)
    scope_names = [s.scope for s in resp.scopes]

    assert "global_variables" in scope_names
    assert "secrets" in scope_names
    assert "environment" not in scope_names
    assert "device_context" in scope_names

    assert "run_metadata" not in scope_names


@pytest.mark.asyncio
async def test_context_flow_matches_default(db_session: AsyncSession):
    """context=flow should behave the same as the default flow context."""
    _make_variable(db_session, "test_var")
    await db_session.commit()

    resp = await list_variable_contexts(org=_ORG, flow_id=None, context="flow", db=db_session)
    scope_names = [s.scope for s in resp.scopes]

    assert "global_variables" in scope_names
    assert "secrets" in scope_names
    assert "environment" not in scope_names
    assert "run_metadata" in scope_names
    assert "device_context" in scope_names


# ============================================================
# Shared-organization read widening
# ============================================================


def _shared_org(db: AsyncSession) -> Organization:
    org = Organization(
        id=uuid4(), slug="shared", name="Shared Organization", is_active=True, is_shared=True
    )
    db.add(org)
    return org


@contextmanager
def _shared_fallback(shared_id):
    """Simulate RBACMiddleware's shared-org ContextVar wiring."""
    own_token = current_org_id.set(_ORG.org_id)
    shared_token = shared_org_id.set(shared_id)
    try:
        yield
    finally:
        shared_org_id.reset(shared_token)
        current_org_id.reset(own_token)


@pytest.mark.asyncio
async def test_global_variables_scope_merges_shared_org_variables(db_session: AsyncSession):
    """Shared-org variables show in the picker; the own org wins collisions.

    Regression: the picker used the strict own-org filter, so variables
    authored in the shared organization resolved at runtime (the worker
    merges shared → own) but were invisible in the UI.
    """
    shared = _shared_org(db_session)
    db_session.add_all(
        [
            Variable(id=uuid4(), org_id=_ORG.org_id, name="own_only", value="o"),
            Variable(id=uuid4(), org_id=shared.id, name="shared_only", value="s"),
            Variable(id=uuid4(), org_id=_ORG.org_id, name="both", value="own-wins"),
            Variable(id=uuid4(), org_id=shared.id, name="both", value="shadowed"),
        ]
    )
    await db_session.commit()

    with _shared_fallback(shared.id):
        scope = await _build_global_variables_scope(db_session, _ORG)

    by_name = {e.name: e for e in scope.variables}
    assert set(by_name) == {"own_only", "shared_only", "both"}
    # Shared-only entries are marked; collisions surface only the own value.
    assert by_name["shared_only"].description == "Shared organization variable"
    assert by_name["both"].preview == "own-wins"
    assert by_name["own_only"].description is None


@pytest.mark.asyncio
async def test_secrets_scope_includes_shared_org_secrets(db_session: AsyncSession, monkeypatch):
    """Shared-org secrets are pickable (runtime secret() confinement admits
    the shared namespace) and their group label carries a (shared) marker."""
    shared = _shared_org(db_session)
    backend = _make_backend(db_session, tag="vault_local", scheme="vault")
    _make_secret(db_session, "own_secret", backend=backend, folder="orgs/default/secrets/own")
    shared_secret = Secret(
        id=uuid4(),
        org_id=shared.id,
        name="shared_secret",
        backend_id=backend.id,
        folder="orgs/shared/secrets/common",
    )
    db_session.add(shared_secret)
    await db_session.commit()

    class _StubClient:
        def read(self, folder: str) -> dict:
            return {"token": "t"}

    from apps.api.routers import variable_contexts

    monkeypatch.setattr(variable_contexts, "discover_unmanaged_backend_secrets", _async_value([]))
    monkeypatch.setattr(variable_contexts, "get_backend_client_for", _async_client(_StubClient()))

    with _shared_fallback(shared.id):
        resp = await list_variable_contexts(org=_ORG, flow_id=None, context=None, db=db_session)

    secrets_scope = next(s for s in resp.scopes if s.scope == "secrets")
    labels = {g.label for g in (secrets_scope.groups or [])}
    assert "own_secret" in labels
    assert "shared_secret (shared)" in labels
    shared_group = next(g for g in secrets_scope.groups if g.label == "shared_secret (shared)")
    assert (
        shared_group.entries[0].insert_text
        == "{{ secret('vault://orgs/shared/secrets/common/token') }}"
    )


# ============================================================
# Step metadata: phase and kind are tags, not names of their own
# ============================================================


@pytest.mark.asyncio
async def test_step_metadata_offers_phase_and_kind_as_tag_entries(db_session: AsyncSession):
    """The conventional keys are picked as ``{{ tags.phase }}`` / ``{{ tags.kind }}``;
    there is no bare shorthand to offer."""
    resp = await list_variable_contexts(org=_ORG, flow_id=None, context=None, db=db_session)

    scope = next(s for s in resp.scopes if s.scope == "step_metadata")
    inserts = {e.insert_text for e in scope.variables}
    assert {"{{ tags.KEY }}", "{{ tags.phase }}", "{{ tags.kind }}"} <= inserts
    assert "{{ phase }}" not in inserts
    assert "{{ kind }}" not in inserts


@pytest.mark.asyncio
async def test_validate_template_treats_bare_phase_and_kind_as_unknown(db_session: AsyncSession):
    """``phase``/``kind`` are not well-known names; ``tags`` still is."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Bare Phase Flow",
        definition_json={"graph": {"nodes": [], "edges": []}},
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    response = await validate_template(
        body=TemplateValidateRequest(
            flow_id=flow.id,
            template="{{ phase }} {{ kind }} {{ tags.phase }}",
        ),
        db=db_session,
    )

    assert response.valid is True
    assert "Unknown variable 'phase'" in response.warnings
    assert "Unknown variable 'kind'" in response.warnings
    assert not any("'tags'" in warning for warning in response.warnings)


@pytest.mark.asyncio
async def test_validate_template_knows_the_tags_root_for_any_key(db_session: AsyncSession):
    """``tags`` is a well-known root for every key, not only the conventional two.

    The lint runs without a flow too (the editor validates unsaved graphs),
    so the root must be known on its own; a bare ``phase`` is still nothing.
    """
    response = await validate_template(
        body=TemplateValidateRequest(template="{{ tags.env }} {{ phase }}"),
        db=db_session,
    )

    assert response.valid is True
    assert "tags.env" in response.referenced_variables
    assert response.warnings == ["Unknown variable 'phase'"]


def _file_field(node_id: str, field_id: str, *, multiple: bool) -> dict:
    return {
        "id": node_id,
        "kind": "field",
        "parent_id": "sec1",
        "position_x": 10,
        "position_y": 10 if not multiple else 120,
        "data": {
            "field_id": field_id,
            "field_type": "files.repository_file",
            "label": field_id,
            "config": {"multiple": multiple},
        },
    }


@pytest.mark.asyncio
async def test_picker_lists_file_field_keys_and_declared_step_output_fields(
    db_session: AsyncSession, monkeypatch
):
    import apps.api.routers.variable_contexts as variable_contexts

    declared = (
        {"name": "size_bytes", "description": "Size of the stored file in bytes", "type": "int"},
        {"name": "file.path", "description": "Nested key", "type": "string"},
        {"name": "items", "description": "Named like a dict method", "type": "list"},
    )

    class _Info:
        output_fields = declared

    class _NoOutput:
        output_fields = ()

    installed = {"acme.download": _Info(), "acme.sleep": _NoOutput()}
    monkeypatch.setattr(variable_contexts, "get_handler_type", installed.get)
    flow = FlowDefinition(
        id=uuid4(),
        name="File Flow",
        definition_json={
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {"id": "dl", "type": "step", "name": "Download", "handler": "acme.download"},
                    {"id": "sh", "type": "step", "name": "Shell", "handler": "acme.unknown"},
                    {"id": "zz", "type": "step", "name": "Sleep", "handler": "acme.sleep"},
                    {"id": "end", "type": "terminal", "name": "End"},
                ],
                "edges": [],
            },
            "form": {
                "nodes": [
                    {
                        "id": "sec1",
                        "kind": "section",
                        "position_x": 0,
                        "position_y": 0,
                        "data": {"label": "Files"},
                    },
                    _file_field("f1", "firmware", multiple=False),
                    _file_field("f2", "configs", multiple=True),
                ],
                "edges": [],
            },
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    resp = await list_variable_contexts(
        org=_ORG, flow_id=flow.id, node_id=None, context=None, db=db_session
    )

    inputs = {e.name: e for e in next(s for s in resp.scopes if s.scope == "flow_inputs").variables}
    assert inputs["firmware.size_bytes"].insert_text == "{{ inputs['firmware'].size_bytes }}"
    assert inputs["firmware.size_bytes"].type == "int"
    for key in ("repository", "path", "folder", "filename", "sha256", "metadata"):
        assert f"firmware.{key}" in inputs
    # A field taking several files holds a list: its entries read the first.
    assert inputs["configs[0].filename"].insert_text == "{{ inputs['configs'][0].filename }}"
    assert inputs["configs[0].filename"].description.startswith("First file: ")

    groups = {
        g.group_id: g for g in next(s for s in resp.scopes if s.scope == "step_outputs").groups
    }
    dl = {e.name: e for e in groups["dl"].entries}
    assert dl["dl.output.size_bytes"].insert_text == "{{ steps['dl'].output['size_bytes'] }}"
    assert dl["dl.output.size_bytes"].description == "Size of the stored file in bytes"
    assert dl["dl.output.file.path"].insert_text == "{{ steps['dl'].output['file']['path'] }}"
    # The inserted text reads the key, even one named like a dict method.
    env = create_jinja_env()
    step_output = {"output": {"items": ["a", "b"], "file": {"path": "fw/a.bin"}}}
    for name, expected in (("items", "['a', 'b']"), ("file.path", "fw/a.bin")):
        template = env.from_string(dl[f"dl.output.{name}"].insert_text)
        assert template.render(steps={"dl": step_output}) == expected
    # Declared fields replace the generic stdout/stderr guesses ...
    assert "dl.output.stdout" not in dl
    # ... which stay only for a step type not installed here ...
    sh = {e.name for e in groups["sh"].entries}
    assert {"sh.output.stdout", "sh.output.stderr"} <= sh
    # ... while an installed step that outputs nothing offers no output keys.
    zz = {e.name for e in groups["zz"].entries}
    assert not {name for name in zz if name.startswith("zz.output.")}
