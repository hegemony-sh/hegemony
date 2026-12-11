# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run inputs are data unless the flow's editor says otherwise.

The worker renders a templated run input with the helpers the flow's own
steps have. These pin who may submit one (someone who may edit the flow),
what it may never use (``secret()``, ``env()``, ``file()``), and the sources
whose values are never rendered at all (a webhook's payload, a parent flow's
values). Undeclared inputs are covered too: refused by hand, dropped otherwise.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from apps.api.auth.permissions import RoutePermission
from apps.api.auth.principal import Principal
from apps.api.models import FileRepository, FlowDefinition, FlowDefinitionVersion, StoredFile
from apps.api.schemas import RunCreate, ScheduleCreate, ScheduleUpdate
from apps.api.services import run_input_templates
from apps.api.services.run_input_templates import (
    literal_input_keys,
    may_template_run_inputs,
    resolved_file_input_keys,
    template_errors,
    templated_fields,
)
from apps.api.services.runs import create_run_from_request
from apps.api.tenancy import OrgContext
from packages.core import ScheduleType
from packages.core.enums import RunTriggerSource
from tests.tenancy_helpers import DEFAULT_ORG_ID, DEFAULT_ORG_NAME, DEFAULT_ORG_SLUG


def _http_request(auth_method: str = "jwt") -> Request:
    """The HTTP request the route reads the sign-in method from."""
    http_request = Request({"type": "http", "method": "POST", "path": "/runs", "headers": []})
    http_request.state.auth_method = auth_method
    return http_request


_HTTP_REQUEST = _http_request()

# ── What counts as a template, and what it may not use ───────────────────────


def test_a_template_anywhere_in_a_value_marks_its_input():
    params = {
        "plain": "no braces here",
        "top": "{{ run_id }}",
        "nested": {"deep": ["a", {"deeper": "{% if x %}y{% endif %}"}]},
        # A text field turns an object into one string, keys included.
        "in_a_key": {"{{ run_id }}": "x"},
        "number": 5,
    }
    assert templated_fields(params) == ["in_a_key", "nested", "top"]


@pytest.mark.parametrize(
    "value",
    [
        "{{ secret('orgs/default/db') }}",
        "{{ env('HOME') }}",
        "{{ file('token') }}",
        "x{{ secret ( 'a' ) }}y",
        "{% set s = secret %}{{ s('orgs/default/db') }}",
        {"nested": ["{{ secret('a') }}"]},
        {"{{ secret('a') }}": "x"},
        # A commands list renders as one template, so a call split across its
        # lines is still found.
        ["{% set s =", "secret %}{{ s('a') }}"],
    ],
)
def test_a_template_that_names_a_protected_helper_is_refused(value):
    (error,) = template_errors({"field": value})
    assert "Field 'field'" in error
    assert "secret(), env() or file()" in error


@pytest.mark.parametrize(
    "value",
    [
        "{{ inputs.secret }}",
        "{{ vars.env }}",
        "{{ steps.read.file }}",
        "secret('a') without braces is just text",
        "{{ unclosed",
    ],
)
def test_a_template_that_does_not_name_a_helper_passes(value):
    assert template_errors({"field": value}) == []


def test_only_submitted_values_are_literal():
    """A null takes the field's default, which its author wrote."""
    assert literal_input_keys({"a": "{{ x }}", "b": None, "c": 0}) == ["a", "c"]


# ── Who may submit a template ────────────────────────────────────────────────


def _org(role: str | None) -> OrgContext:
    return OrgContext(
        org_id=DEFAULT_ORG_ID,
        org_slug=DEFAULT_ORG_SLUG,
        org_name=DEFAULT_ORG_NAME,
        role=role,
        is_platform_admin=False,
    )


def _member(role: str) -> Principal:
    return Principal(sub=f"{role}-1", username=role, realm_roles=[])


@pytest.mark.parametrize(
    ("role", "allowed"),
    [
        ("admin", True),
        ("editor", True),
        ("operator", False),
        ("auditor", False),
        ("viewer", False),
    ],
)
def test_templating_follows_the_flow_edit_permission(role, allowed):
    assert may_template_run_inputs(_member(role), _org(role), uuid4()) is allowed


def test_templating_moves_with_an_allocation_of_flow_manage(monkeypatch):
    def _admin_only(method: str, path: str) -> RoutePermission:
        assert (method, path.rsplit("/", 1)[0]) == ("PUT", "/flows")
        return RoutePermission(
            path_pattern="/flows/{flow_id}", policy="roles", required_roles=frozenset({"admin"})
        )

    monkeypatch.setattr(run_input_templates, "lookup_permission", _admin_only)
    assert may_template_run_inputs(_member("editor"), _org("editor"), uuid4()) is False
    assert may_template_run_inputs(_member("admin"), _org("admin"), uuid4()) is True


# ── Run creation ─────────────────────────────────────────────────────────────


def _field(field_id: str, field_type: str, **data: Any) -> dict[str, Any]:
    return {
        "id": f"n_{field_id}",
        "kind": "field",
        "position_x": 0,
        "position_y": 0,
        "data": {"field_id": field_id, "field_type": field_type, "label": field_id, **data},
    }


def _definition(*, with_interface: bool, empty_interface: bool = False) -> dict[str, Any]:
    definition: dict[str, Any] = {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "end", "type": "terminal", "status": "SUCCESS"},
            ],
            "edges": [
                {"id": "e1", "source": "start", "target": "end", "source_outcome": "success"}
            ],
        }
    }
    if empty_interface:
        definition["form"] = {"nodes": [], "edges": []}
    elif with_interface:
        definition["form"] = {
            "nodes": [
                _field("message", "core.text"),
                _field("count", "core.number"),
                _field("greeting", "core.text", default_value="Hello from {{ flow_name }}"),
            ],
            "edges": [],
        }
    return definition


@pytest.fixture
def fake_temporal(monkeypatch):
    calls: list[dict[str, Any]] = []

    class _FakeTemporalClient:
        async def start_workflow(self, name, payload, **kwargs):
            calls.append(payload)
            return SimpleNamespace(result_run_id="temporal-run-1")

    async def _fake_get_temporal_client():
        return _FakeTemporalClient()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _fake_get_temporal_client)
    return calls


async def _flow(
    db_session, org_id, *, with_interface: bool = True, empty_interface: bool = False
) -> FlowDefinition:
    definition = _definition(with_interface=with_interface, empty_interface=empty_interface)
    flow = FlowDefinition(
        id=uuid4(),
        name=f"Inputs {uuid4().hex[:6]}",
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


async def _start(db_session, flow, org_id, params, source, **kwargs):
    return await create_run_from_request(
        db_session,
        RunCreate(flow_id=flow.id, params=params),
        created_by="tester",
        run_org_id=org_id,
        trigger_source=source,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_a_manual_run_refuses_a_template_from_someone_who_may_not_edit_the_flow(
    db_session, default_org, fake_temporal
):
    flow = await _flow(db_session, default_org.id)
    with pytest.raises(HTTPException) as exc:
        await _start(
            db_session, flow, default_org.id, {"message": "{{ run_id }}"}, RunTriggerSource.MANUAL
        )
    assert exc.value.status_code == 403
    assert "message" in str(exc.value.detail)
    assert fake_temporal == []


@pytest.mark.asyncio
async def test_an_editors_template_is_rendered_by_the_worker(
    db_session, default_org, fake_temporal
):
    flow = await _flow(db_session, default_org.id)
    await _start(
        db_session,
        flow,
        default_org.id,
        {"message": "{{ run_id }}"},
        RunTriggerSource.MANUAL,
        may_template_inputs=True,
    )
    (payload,) = fake_temporal
    assert payload["resolved_inputs"]["message"] == "{{ run_id }}"
    assert payload["literal_input_keys"] == []


@pytest.mark.parametrize(
    "source", [RunTriggerSource.MANUAL, RunTriggerSource.SCHEDULE, RunTriggerSource.RUN_NOW]
)
@pytest.mark.asyncio
async def test_no_one_may_submit_a_template_that_reads_a_secret(
    db_session, default_org, fake_temporal, source
):
    flow = await _flow(db_session, default_org.id)
    with pytest.raises(HTTPException) as exc:
        await _start(
            db_session,
            flow,
            default_org.id,
            {"message": "{{ secret('orgs/default/db') }}"},
            source,
            may_template_inputs=True,
        )
    assert exc.value.status_code == 400
    assert "secret(), env() or file()" in str(exc.value.detail)
    assert fake_temporal == []


@pytest.mark.parametrize("source", [RunTriggerSource.WEBHOOK, RunTriggerSource.FLOW])
@pytest.mark.asyncio
async def test_webhook_and_parent_values_are_data(db_session, default_org, fake_temporal, source):
    """Sent on as text and marked literal, so the worker never renders them."""
    flow = await _flow(db_session, default_org.id)
    text = "{{ secret('orgs/default/db') }}"
    await _start(db_session, flow, default_org.id, {"message": text, "count": None}, source)
    (payload,) = fake_temporal
    assert payload["resolved_inputs"]["message"] == text
    assert payload["literal_input_keys"] == ["message"]
    # The author's default stays a template the worker renders.
    assert payload["resolved_inputs"]["greeting"] == "Hello from {{ flow_name }}"


@pytest.mark.asyncio
async def test_a_webhook_value_is_checked_as_the_text_it_is(db_session, default_org, fake_temporal):
    """A template no longer excuses a value from its field's checks."""
    flow = await _flow(db_session, default_org.id)
    with pytest.raises(HTTPException) as exc:
        await _start(
            db_session, flow, default_org.id, {"count": "{{ 3 }}"}, RunTriggerSource.WEBHOOK
        )
    assert exc.value.status_code == 400
    assert "count" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_a_webhook_to_a_flow_without_an_interface_sends_its_whole_body_as_data(
    db_session, default_org, fake_temporal
):
    flow = await _flow(db_session, default_org.id, with_interface=False)
    await _start(
        db_session,
        flow,
        default_org.id,
        {"action": "{{ env('HOME') }}", "ref": "main"},
        RunTriggerSource.WEBHOOK,
    )
    (payload,) = fake_temporal
    assert payload["params"] == {"action": "{{ env('HOME') }}", "ref": "main"}
    assert payload["literal_input_keys"] == ["action", "ref"]


@pytest.mark.parametrize(("may_template", "status"), [(False, 403), (True, 400)])
@pytest.mark.asyncio
async def test_a_template_in_an_object_key_is_caught(
    db_session, default_org, fake_temporal, may_template, status
):
    """The text field turns the object into one string, which the worker would render."""
    flow = await _flow(db_session, default_org.id)
    with pytest.raises(HTTPException) as exc:
        await _start(
            db_session,
            flow,
            default_org.id,
            {"message": {"{{ secret('orgs/default/db') }}": "x"}},
            RunTriggerSource.MANUAL,
            may_template_inputs=may_template,
        )
    assert exc.value.status_code == status
    assert fake_temporal == []


@pytest.mark.asyncio
async def test_a_flow_whose_interface_declares_nothing_drops_a_manual_runs_inputs(
    db_session, default_org, fake_temporal
):
    """A rerun can carry values the flow no longer has a field for."""
    flow = await _flow(db_session, default_org.id, empty_interface=True)
    await _start(db_session, flow, default_org.id, {"retired": "old"}, RunTriggerSource.MANUAL)
    (payload,) = fake_temporal
    assert payload["params"] == {}


@pytest.mark.asyncio
async def test_a_manual_run_refuses_an_input_the_flow_does_not_declare(
    db_session, default_org, fake_temporal
):
    flow = await _flow(db_session, default_org.id)
    with pytest.raises(HTTPException) as exc:
        await _start(
            db_session,
            flow,
            default_org.id,
            {"message": "hi", "steps": "spoofed"},
            RunTriggerSource.MANUAL,
        )
    assert exc.value.status_code == 400
    assert "steps" in str(exc.value.detail)


@pytest.mark.parametrize(
    "source",
    [
        RunTriggerSource.WEBHOOK,
        RunTriggerSource.SCHEDULE,
        RunTriggerSource.RUN_NOW,
        RunTriggerSource.FLOW,
    ],
)
@pytest.mark.asyncio
async def test_other_sources_drop_an_input_the_flow_does_not_declare(
    db_session, default_org, fake_temporal, source
):
    flow = await _flow(db_session, default_org.id)
    await _start(db_session, flow, default_org.id, {"message": "hi", "steps": "spoofed"}, source)
    (payload,) = fake_temporal
    assert payload["params"] == {"message": "hi"}


# ── The routes ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_run_route_passes_on_whether_the_caller_may_edit_the_flow(
    db_session, monkeypatch
):
    from apps.api.routers import runs as runs_router

    seen: dict[str, Any] = {}

    async def _fake_create(*_args, **kwargs):
        seen.update(kwargs)
        raise HTTPException(status_code=418, detail="stop here")

    monkeypatch.setattr(runs_router, "create_run_from_request", _fake_create)
    with pytest.raises(HTTPException):
        await runs_router.create_run(
            RunCreate(flow_id=uuid4()),
            _member("auditor"),
            _org("auditor"),
            force=False,
            http_request=_HTTP_REQUEST,
            step_mode=False,
            db=db_session,
        )
    assert seen["may_template_inputs"] is False


@pytest.mark.asyncio
async def test_a_schedule_refuses_a_template_from_someone_who_may_not_edit_the_flow(
    db_session, default_org
):
    """An operator runs flows but does not edit them (flow:manage is editor's)."""
    from apps.api.routers.schedules import create_schedule

    flow = await _flow(db_session, default_org.id)
    request = ScheduleCreate(
        name="Nightly",
        flow_id=flow.id,
        schedule_type=ScheduleType.RECURRING,
        cron_expression="0 3 * * *",
        params={"message": "{{ run_id }}"},
    )
    with pytest.raises(HTTPException) as exc:
        await create_schedule(
            request=request, principal=_member("operator"), org=_org("operator"), db=db_session
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_a_schedule_refuses_a_template_that_reads_a_secret(db_session, default_org):
    from apps.api.routers.schedules import create_schedule, update_schedule

    flow = await _flow(db_session, default_org.id)
    secret_params = {"message": "{{ secret('orgs/default/db') }}"}
    request = ScheduleCreate(
        name="Nightly",
        flow_id=flow.id,
        schedule_type=ScheduleType.RECURRING,
        cron_expression="0 3 * * *",
        params=secret_params,
    )
    admin, org = _member("admin"), _org("admin")
    with pytest.raises(HTTPException) as exc:
        await create_schedule(request=request, principal=admin, org=org, db=db_session)
    assert exc.value.status_code == 400

    schedule = await create_schedule(
        request=request.model_copy(update={"params": {"message": "{{ run_id }}"}}),
        principal=admin,
        org=org,
        db=db_session,
    )
    with pytest.raises(HTTPException) as exc:
        await update_schedule(
            schedule.id,
            ScheduleUpdate(params=secret_params),
            principal=admin,
            org=org,
            db=db_session,
        )
    assert exc.value.status_code == 400


# -- Repository files are data ---------------------------------------------------

_FILE_REPO = "Firmware"
#: Metadata whoever uploaded the file wrote: text, never a template.
_TEMPLATED_METADATA = {"note": "{{ secret('vault://ops/root/password') }}"}


async def _file_flow(db_session, org_id, *extra_fields: dict[str, Any]) -> FlowDefinition:
    """A flow whose run form has a file field, by default the uploaded file."""
    repo = FileRepository(
        id=uuid4(),
        org_id=org_id,
        name=_FILE_REPO,
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix="files",
    )
    stored = StoredFile(
        id=uuid4(),
        org_id=org_id,
        file_repository_id=repo.id,
        type="file",
        filename="cat9k.bin",
        content_type="application/octet-stream",
        size_bytes=1234,
        sha256="ab" * 32,
        object_key=f"files/{uuid4().hex}",
        source="upload",
        folder_path="fw",
        attributes=dict(_TEMPLATED_METADATA),
        created_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db_session.add_all([repo, stored])
    await db_session.commit()
    definition = _definition(with_interface=False)
    definition["form"] = {
        "nodes": [
            _field(
                "firmware",
                "files.repository_file",
                default_value={"repository": _FILE_REPO, "path": "fw/cat9k.bin"},
            ),
            _field("other", "files.repository_file"),
            *extra_fields,
        ],
        "edges": [],
    }
    flow = FlowDefinition(
        id=uuid4(),
        name=f"Files {uuid4().hex[:6]}",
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
async def test_a_default_file_with_template_like_metadata_is_never_rendered(
    db_session, default_org, fake_temporal
):
    # The default names a file nobody submitted: its name and metadata come
    # from whoever uploaded it, and must reach steps as plain text.
    flow = await _file_flow(db_session, default_org.id)

    await _start(db_session, flow, default_org.id, {}, RunTriggerSource.MANUAL)

    (payload,) = fake_temporal
    firmware = payload["resolved_inputs"]["firmware"]
    assert firmware["metadata"] == _TEMPLATED_METADATA
    assert firmware["filename"] == "cat9k.bin"
    assert payload["literal_input_keys"] == ["firmware"]


@pytest.mark.asyncio
async def test_picking_a_file_whose_details_hold_braces_is_not_a_template(
    db_session, default_org, fake_temporal
):
    # Someone who may not edit the flow picks the file: the braces in its
    # metadata are the uploader's text, not the submitter's template.
    flow = await _file_flow(db_session, default_org.id)

    await _start(
        db_session,
        flow,
        default_org.id,
        {"other": {"repository": _FILE_REPO, "path": "fw/cat9k.bin"}},
        RunTriggerSource.MANUAL,
    )

    (payload,) = fake_temporal
    assert payload["literal_input_keys"] == ["firmware", "other"]


def test_only_looked_up_files_are_data():
    field_types = {"fw": "files.repository_file", "many": "files.repository_file", "t": "core.text"}
    looked_up = {"repository": "R", "path": "a.bin", "file_id": str(uuid4())}

    assert resolved_file_input_keys(
        field_types,
        {
            "fw": looked_up,
            "many": [looked_up, looked_up],
            # A text input is not a file, whatever it holds.
            "t": looked_up,
        },
    ) == ["fw", "many"]
    # A template the API left for the worker has no file id: still renderable.
    assert resolved_file_input_keys(field_types, {"fw": "{{ inputs.x }}"}) == []
    assert (
        resolved_file_input_keys(
            field_types, {"many": [looked_up, {"repository": "{{ vars.R }}", "path": "a.bin"}]}
        )
        == []
    )
    assert resolved_file_input_keys(field_types, {"fw": None, "many": []}) == []


@pytest.mark.asyncio
async def test_a_list_mixing_a_file_and_a_template_carries_no_uploader_text(
    db_session, default_org, fake_temporal
):
    # The worker renders the list for its template, so the looked-up file in
    # it gives its reference only, never its metadata.
    flow = await _file_flow(
        db_session,
        default_org.id,
        _field("many", "files.repository_file", config={"multiple": True}),
    )

    await _start(
        db_session,
        flow,
        default_org.id,
        {
            "many": [
                {"repository": _FILE_REPO, "path": "fw/cat9k.bin"},
                {"repository": "{{ flow_name }}", "path": "x.bin"},
            ]
        },
        RunTriggerSource.MANUAL,
        may_template_inputs=True,
    )

    (payload,) = fake_temporal
    many = payload["resolved_inputs"]["many"]
    assert "metadata" not in many[0]
    assert many[1] == {"repository": "{{ flow_name }}", "path": "x.bin"}
    assert "many" not in payload["literal_input_keys"]
