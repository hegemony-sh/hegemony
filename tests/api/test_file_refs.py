# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""File references: a file named by repository and path.

Covers parsing, the lookup (own organization first, then the shared one), the
internal file-link API taking a reference, the ``files.repository_file`` form
field, and the guard that keeps a referenced file from being deleted.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    FileRepository,
    FlowDefinition,
    Organization,
    Run,
    StepRun,
    StoredFile,
)
from apps.api.services.file_refs import (
    FILE_VALUE_FIELDS,
    FileRef,
    FileRefError,
    definition_references_file_ref,
    parse_file_ref,
    resolve_file_ref,
)
from apps.api.services.flow_interface.base import RequestContext
from apps.api.services.flow_interface.field_types.files import RepositoryFileField
from apps.api.services.flow_interface.registry import get_registry
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core import get_settings
from packages.core.enums import RunStatus, StepStatus
from tests.service_tokens import use_service_tokens
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars

INTERNAL_TOKEN = "internal-test-token"
HEADERS = {"Authorization": f"Bearer {INTERNAL_TOKEN}"}
REPO = "Firmware"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    settings = get_settings()
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)
    monkeypatch.setattr(settings, "api_external_url", "https://hegemony.example.com/api")


async def _org(db: AsyncSession, slug: str, *, is_shared: bool = False) -> Organization:
    org = Organization(id=uuid4(), slug=slug, name=slug, is_active=True, is_shared=is_shared)
    db.add(org)
    await db.commit()
    return org


async def _repo(db: AsyncSession, org_id: UUID, name: str = REPO) -> FileRepository:
    repo = FileRepository(
        id=uuid4(),
        org_id=org_id,
        name=name,
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix="files",
        is_default=False,
    )
    db.add(repo)
    await db.commit()
    return repo


async def _file(
    db: AsyncSession,
    repo: FileRepository,
    filename: str,
    *,
    folder: str = "",
    metadata: dict[str, Any] | None = None,
) -> StoredFile:
    stored = StoredFile(
        id=uuid4(),
        org_id=repo.org_id,
        file_repository_id=repo.id,
        type="file",
        filename=filename,
        content_type="application/octet-stream",
        size_bytes=1234,
        sha256="ab" * 32,
        sha512="ef" * 64,
        md5="cd" * 16,
        object_key=f"files/{uuid4().hex}/{filename}",
        source="upload",
        folder_path=folder,
        attributes=dict(metadata or {}),
        created_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db.add(stored)
    await db.commit()
    return stored


# ── Parsing ───────────────────────────────────────────────────────────────────


def test_a_reference_is_a_repository_and_a_path():
    ref = parse_file_ref({"repository": " Firmware ", "path": "/iosxe/17.9/cat9k.bin"})

    assert ref == FileRef(repository="Firmware", path="iosxe/17.9/cat9k.bin")
    assert ref.folder == "iosxe/17.9"
    assert ref.filename == "cat9k.bin"
    assert ref.as_value() == {
        "repository": "Firmware",
        "path": "iosxe/17.9/cat9k.bin",
        "folder": "iosxe/17.9",
        "filename": "cat9k.bin",
    }


def test_a_file_in_the_root_has_its_name_as_its_path():
    ref = parse_file_ref({"repository": REPO, "path": "boot.cfg"})

    assert ref.folder == ""
    assert ref.filename == "boot.cfg"


def test_a_reference_may_be_json_text_and_carry_extra_keys():
    ref = parse_file_ref('{"repository": "Firmware", "path": "a/b.bin", "filename": "b.bin"}')

    assert ref == FileRef(repository="Firmware", path="a/b.bin")


@pytest.mark.parametrize(
    "value",
    [
        None,
        "Firmware/a.bin",
        "{not json",
        ["Firmware", "a.bin"],
        {"path": "a.bin"},
        {"repository": " ", "path": "a.bin"},
        {"repository": REPO},
        {"repository": REPO, "path": "/"},
        {"repository": REPO, "path": "a/../b.bin"},
        {"repository": REPO, "path": "a//b.bin"},
        {"repository": REPO, "path": "a\\b.bin"},
        {"repository": REPO, "path": 7},
    ],
)
def test_what_is_not_a_reference_is_refused(value):
    with pytest.raises(FileRefError):
        parse_file_ref(value)


def test_a_reference_is_found_anywhere_in_a_flow_definition():
    definition = {
        "steps": [{"config": {"file": {"repository": REPO, "path": "a/b.bin"}}}],
        "form": {"nodes": [{"data": {"default_value": [{"repository": REPO, "path": "c.bin"}]}}]},
    }

    assert definition_references_file_ref(definition, {REPO}, "a/b.bin")
    assert definition_references_file_ref(definition, {REPO}, "c.bin")
    assert not definition_references_file_ref(definition, {REPO}, "b.bin")
    assert not definition_references_file_ref(definition, {"Other"}, "a/b.bin")


# ── Lookup ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_reference_finds_the_file_in_its_folder(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "cat9k.bin")
    wanted = await _file(db_session, repo, "cat9k.bin", folder="iosxe/17.9")

    stored, repository = await resolve_file_ref(
        db_session, default_org.id, FileRef(REPO, "iosxe/17.9/cat9k.bin")
    )

    assert stored.id == wanted.id
    assert repository.id == repo.id


@pytest.mark.asyncio
async def test_the_organizations_own_repository_wins_over_the_shared_one(db_session, default_org):
    shared = await _org(db_session, "shared", is_shared=True)
    shared_repo = await _repo(db_session, shared.id)
    shared_file = await _file(db_session, shared_repo, "only-shared.bin")
    own_repo = await _repo(db_session, default_org.id)
    own_file = await _file(db_session, own_repo, "both.bin")
    await _file(db_session, shared_repo, "both.bin")

    own, _ = await resolve_file_ref(db_session, default_org.id, FileRef(REPO, "both.bin"))

    assert own.id == own_file.id
    # A name the own repository lacks is not looked for in the shared one:
    # the reference names the own repository.
    with pytest.raises(FileRefError, match="No file"):
        await resolve_file_ref(db_session, default_org.id, FileRef(REPO, "only-shared.bin"))
    other = await _org(db_session, "other")
    found, _ = await resolve_file_ref(db_session, other.id, FileRef(REPO, "only-shared.bin"))
    assert found.id == shared_file.id


@pytest.mark.asyncio
async def test_another_organizations_repository_is_not_found(db_session, default_org):
    other = await _org(db_session, "other")
    repo = await _repo(db_session, other.id)
    await _file(db_session, repo, "a.bin")

    with pytest.raises(FileRefError, match="No file repository named"):
        await resolve_file_ref(db_session, default_org.id, FileRef(REPO, "a.bin"))


@pytest.mark.asyncio
async def test_two_files_under_one_path_are_refused_not_guessed(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "a.bin", folder="x")
    await _file(db_session, repo, "a.bin", folder="x")

    with pytest.raises(FileRefError, match="More than one file"):
        await resolve_file_ref(db_session, default_org.id, FileRef(REPO, "x/a.bin"))


# ── Internal file-link API ────────────────────────────────────────────────────


async def _step(db: AsyncSession, org_id: UUID) -> tuple[Run, StepRun]:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="upgrade",
        flow_version=1,
        flow_name="upgrade/stage-image",
        workflow_id=f"run-{run_id}",
        status=RunStatus.RUNNING,
    )
    step_run = StepRun(
        id=uuid4(),
        run_id=run_id,
        step_id="stage",
        name="Stage image",
        handler="shell.file_download",
        sequence=1,
        status=StepStatus.RUNNING,
    )
    db.add_all([run, step_run])
    await db.commit()
    return run, step_run


@pytest.mark.asyncio
async def test_a_step_gets_a_link_by_repository_and_path_with_the_files_metadata(
    api_client, db_session, default_org
):
    repo = await _repo(db_session, default_org.id)
    stored = await _file(
        db_session, repo, "cat9k.bin", folder="iosxe", metadata={"version": "17.9.5"}
    )
    run, step_run = await _step(db_session, default_org.id)

    response = await api_client.post(
        f"/internal/runs/{run.id}/file-links",
        json={"step_run_id": str(step_run.id), "repository": REPO, "path": "iosxe/cat9k.bin"},
        headers=HEADERS,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["file_id"] == str(stored.id)
    assert body["filename"] == "cat9k.bin"
    assert body["repository"] == REPO
    assert body["repository_id"] == str(repo.id)
    assert body["file_path"] == "iosxe/cat9k.bin"
    assert body["folder"] == "iosxe"
    assert body["content_type"] == "application/octet-stream"
    assert body["sha512"] == "ef" * 64
    # The file's attributes, under their new name and their older one.
    assert body["attributes"] == {"version": "17.9.5"}
    assert body["metadata"] == {"version": "17.9.5"}
    assert body["tags"] == {}


@pytest.mark.asyncio
async def test_a_link_by_id_carries_the_files_place_too(api_client, db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    stored = await _file(db_session, repo, "boot.cfg")
    run, step_run = await _step(db_session, default_org.id)

    response = await api_client.post(
        f"/internal/runs/{run.id}/file-links",
        json={"step_run_id": str(step_run.id), "file_id": str(stored.id)},
        headers=HEADERS,
    )

    assert response.status_code == 200, response.text
    assert response.json()["repository"] == REPO
    assert response.json()["file_path"] == "boot.cfg"
    assert response.json()["folder"] == ""


@pytest.mark.asyncio
async def test_a_reference_to_no_file_is_not_found(api_client, db_session, default_org):
    await _repo(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)

    response = await api_client.post(
        f"/internal/runs/{run.id}/file-links",
        json={"step_run_id": str(step_run.id), "repository": REPO, "path": "nope.bin"},
        headers=HEADERS,
    )

    assert response.status_code == 404
    assert "file" in response.json()["detail"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "naming",
    [
        {},
        {"repository": REPO},
        {"path": "a.bin"},
        {"file_id": str(uuid4()), "repository": REPO, "path": "a.bin"},
    ],
)
async def test_the_file_is_named_one_way_or_the_other(api_client, db_session, default_org, naming):
    run, step_run = await _step(db_session, default_org.id)

    response = await api_client.post(
        f"/internal/runs/{run.id}/file-links",
        json={"step_run_id": str(step_run.id), **naming},
        headers=HEADERS,
    )

    assert response.status_code == 422


# ── The form field ────────────────────────────────────────────────────────────


def _ctx(db: AsyncSession, org_id: UUID | None) -> RequestContext:
    return RequestContext(user_subject="tester", db=db, org_id=org_id)


def test_the_field_type_is_registered():
    field_type = get_registry().get_field_type("files.repository_file")

    assert field_type is not None
    manifest = field_type.manifest()

    assert manifest.label == "Repository file"
    assert manifest.capabilities.supports_multiple


@pytest.mark.asyncio
async def test_the_field_gives_steps_the_reference_with_the_file_details(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    stored = await _file(
        db_session, repo, "cat9k.bin", folder="iosxe", metadata={"version": "17.9"}
    )

    value = await RepositoryFileField().resolve_value(
        {"repository": REPO, "path": "/iosxe/cat9k.bin"}, {}, _ctx(db_session, default_org.id)
    )

    assert value == {
        "repository": REPO,
        "path": "iosxe/cat9k.bin",
        "folder": "iosxe",
        "filename": "cat9k.bin",
        "file_id": str(stored.id),
        "repository_id": str(repo.id),
        "size_bytes": 1234,
        "sha256": "ab" * 32,
        "md5": "cd" * 16,
        "sha512": "ef" * 64,
        "content_type": "application/octet-stream",
        # The folder is part of the path, not the file's own attributes.
        "metadata": {"version": "17.9"},
        "tags": {},
        "attributes": {"version": "17.9"},
    }
    # Every key the variable picker offers is in the value, and nothing else.
    assert set(value) == {name for name, _, _ in FILE_VALUE_FIELDS}
    # The value is still a reference another download step can take.
    assert parse_file_ref(value) == FileRef(repository=REPO, path="iosxe/cat9k.bin")


@pytest.mark.asyncio
async def test_a_multiple_field_gives_a_list_without_repeats(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "a.bin")
    await _file(db_session, repo, "b.bin")
    a = {"repository": REPO, "path": "a.bin"}
    b = {"repository": REPO, "path": "b.bin"}

    value = await RepositoryFileField().resolve_value(
        [a, b, a], {"multiple": True}, _ctx(db_session, default_org.id)
    )
    single = await RepositoryFileField().resolve_value(
        a, {"multiple": True}, _ctx(db_session, default_org.id)
    )

    assert [item["path"] for item in value] == ["a.bin", "b.bin"]
    assert [item["path"] for item in single] == ["a.bin"]


@pytest.mark.asyncio
async def test_a_single_field_refuses_two_files(db_session, default_org):
    with pytest.raises(ValueError, match="Pick one file"):
        await RepositoryFileField().resolve_value(
            [{"repository": REPO, "path": "a"}, {"repository": REPO, "path": "b"}],
            {},
            _ctx(db_session, default_org.id),
        )


@pytest.mark.asyncio
async def test_the_field_refuses_a_missing_file(db_session, default_org):
    await _repo(db_session, default_org.id)

    with pytest.raises(ValueError, match="No file"):
        await RepositoryFileField().resolve_value(
            {"repository": REPO, "path": "gone.bin"}, {}, _ctx(db_session, default_org.id)
        )


@pytest.mark.asyncio
async def test_the_field_keeps_files_inside_its_repository_and_folder(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "a.bin", folder="iosxe/17.9")
    await _file(db_session, repo, "b.bin", folder="nxos")
    config = {"repository": REPO, "folder": "iosxe"}
    ctx = _ctx(db_session, default_org.id)

    inside = await RepositoryFileField().resolve_value(
        {"repository": REPO, "path": "iosxe/17.9/a.bin"}, config, ctx
    )

    assert inside["filename"] == "a.bin"
    with pytest.raises(ValueError, match="not in folder"):
        await RepositoryFileField().resolve_value(
            {"repository": REPO, "path": "nxos/b.bin"}, config, ctx
        )
    with pytest.raises(ValueError, match="not in file repository"):
        await RepositoryFileField().resolve_value(
            {"repository": "Other", "path": "iosxe/a.bin"}, config, ctx
        )


@pytest.mark.asyncio
async def test_a_templated_reference_is_left_to_the_worker(db_session, default_org):
    value = {"repository": "{{ vars.FW_REPO }}", "path": "a.bin"}

    assert (
        await RepositoryFileField().resolve_value(value, {}, _ctx(db_session, default_org.id))
        == value
    )


@pytest.mark.asyncio
async def test_a_templated_reference_keeps_only_the_reference(db_session, default_org):
    # A file id sent with it would make it look looked-up, and the worker
    # would keep its template unrendered.
    value = {
        "repository": "{{ vars.FW_REPO }}",
        "path": "a.bin",
        "file_id": str(uuid4()),
        "metadata": {"note": "x"},
    }

    assert await RepositoryFileField().resolve_value(
        value, {}, _ctx(db_session, default_org.id)
    ) == {"repository": "{{ vars.FW_REPO }}", "path": "a.bin"}


@pytest.mark.asyncio
async def test_a_list_with_a_templated_reference_gives_no_file_details(db_session, default_org):
    # The worker renders such a list, so it holds nothing an uploader wrote.
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "a.bin", metadata={"note": "{{ secret('vault://x/y') }}"})
    templated = {"repository": "{{ vars.FW_REPO }}", "path": "b.bin"}

    field = RepositoryFileField()
    value = field.finalize_value(
        await field.resolve_value(
            [{"repository": REPO, "path": "a.bin"}, templated],
            {"multiple": True},
            _ctx(db_session, default_org.id),
        )
    )

    assert value == [
        {"repository": REPO, "path": "a.bin", "folder": "", "filename": "a.bin"},
        templated,
    ]


@pytest.mark.asyncio
async def test_a_templated_list_refuses_a_file_named_like_a_template(db_session, default_org):
    # Escaped braces pass the template check as text, but the stored name
    # would reach the worker, which renders this list.
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "{{ file('vault_token') }}.bin")
    escaped = (
        '{"repository": "' + REPO + '", '
        '"path": "\\u007b\\u007b file(\'vault_token\') \\u007d\\u007d.bin"}'
    )

    with pytest.raises(ValueError, match="template braces"):
        await RepositoryFileField().resolve_value(
            [escaped, {"repository": "{{ vars.FW_REPO }}", "path": "b.bin"}],
            {"multiple": True},
            _ctx(db_session, default_org.id),
        )


@pytest.mark.asyncio
async def test_a_templated_list_refuses_a_repository_named_like_a_template(db_session, default_org):
    repo = await _repo(db_session, default_org.id, name="{{ env('HOME') }}")
    await _file(db_session, repo, "a.bin")
    escaped = '{"repository": "\\u007b\\u007b env(\'HOME\') \\u007d\\u007d", "path": "a.bin"}'

    with pytest.raises(ValueError, match="template braces"):
        await RepositoryFileField().resolve_value(
            [escaped, {"repository": "{{ vars.FW_REPO }}", "path": "b.bin"}],
            {"multiple": True},
            _ctx(db_session, default_org.id),
        )


@pytest.mark.parametrize(
    ("config", "problem"),
    [
        ({"multiple": "yes"}, "multiple"),
        ({"repository": 3}, "repository"),
        ({"folder": "a/../b"}, "folder"),
    ],
)
def test_a_bad_field_definition_is_reported(config, problem):
    errors = RepositoryFileField().validate_definition(config)

    assert errors and problem in errors[0]


# ── Delete guard ──────────────────────────────────────────────────────────────


async def _flow(db: AsyncSession, org_id: UUID, name: str, definition: dict) -> None:
    db.add(FlowDefinition(id=uuid4(), org_id=org_id, name=name, definition_json=definition))
    await db.commit()


def _step_definition(path: str, repository: str = REPO) -> dict:
    return {
        "steps": [
            {
                "id": "stage",
                "handler": "shell.file_download",
                "config": {"file": {"repository": repository, "path": path}},
            }
        ]
    }


@pytest.mark.asyncio
async def test_a_file_a_flow_names_by_reference_cannot_be_deleted(db_session):
    from apps.api.routers.repositories import delete_file

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        await _flow(db_session, DEFAULT_ORG_ID, "Stage Flow", _step_definition("iosxe/cat9k.bin"))

        with pytest.raises(HTTPException) as exc:
            await delete_file(file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 409
    assert "Stage Flow" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_a_reference_to_another_file_of_the_same_name_does_not_block(db_session, monkeypatch):
    from apps.api.routers.repositories import delete_file

    async def fake_resolve(db, repository):
        return None

    monkeypatch.setattr("apps.api.routers.repositories.resolve_repository_connection", fake_resolve)
    monkeypatch.setattr("apps.api.routers.repositories.delete_object", lambda **kwargs: True)

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        # Same file name, another folder; and another organization's own
        # repository of the same name.
        await _flow(db_session, DEFAULT_ORG_ID, "Other Folder", _step_definition("nxos/cat9k.bin"))
        other = await _org(db_session, "other")
        await _repo(db_session, other.id)
        await _flow(db_session, other.id, "Other Org", _step_definition("iosxe/cat9k.bin"))

        result = await delete_file(
            file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
        )

    assert result["status"] == "deleted"


def test_a_compiled_repository_file_field_is_one_file_unless_asked():
    from apps.api.schemas import (
        InterfaceGraph,
        InterfaceNode,
        InterfaceNodeData,
        InterfaceNodeKind,
    )
    from apps.api.services.flow_interface.compiler import compile_interface_graph

    def _graph(config: dict) -> InterfaceGraph:
        return InterfaceGraph(
            nodes=[
                InterfaceNode(
                    id="n1",
                    kind=InterfaceNodeKind.FIELD,
                    position_x=0,
                    position_y=0,
                    data=InterfaceNodeData(
                        field_id="firmware",
                        field_type="files.repository_file",
                        label="Firmware",
                        config=config,
                    ),
                )
            ],
            edges=[],
        )

    single, _ = compile_interface_graph(_graph({}), get_registry())
    many, _ = compile_interface_graph(_graph({"multiple": True}), get_registry())

    assert single.fields["firmware"].multiple is False
    assert many.fields["firmware"].multiple is True


@pytest.mark.asyncio
async def test_a_file_name_ending_in_a_space_keeps_it(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    spaced = await _file(db_session, repo, "image.bin ")
    await _file(db_session, repo, "image.bin")

    stored, _ = await resolve_file_ref(
        db_session, default_org.id, parse_file_ref({"repository": REPO, "path": "image.bin "})
    )

    assert stored.id == spaced.id


@pytest.mark.asyncio
async def test_a_literal_value_is_checked_in_full_even_with_braces(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "a.bin")
    config = {"repository": REPO}
    literal = RequestContext(
        user_subject="webhook", db=db_session, org_id=default_org.id, literal_value=True
    )
    rendered = _ctx(db_session, default_org.id)
    outside = {"repository": "Other", "path": "missing.bin", "filename": "{{ ignored }}"}

    # A template in a key nothing reads defers nothing, rendered or not.
    with pytest.raises(ValueError, match="not in file repository"):
        await RepositoryFileField().resolve_value(outside, config, rendered)
    # A literal value is never rendered, so braces in it are checked as text.
    with pytest.raises(ValueError, match="No file"):
        await RepositoryFileField().resolve_value(
            {"repository": REPO, "path": "{{ vars.X }}.bin"}, config, literal
        )


@pytest.mark.asyncio
async def test_a_reference_to_a_file_name_with_a_quote_still_blocks_its_delete(db_session):
    from apps.api.routers.repositories import delete_file

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, 'fw"image 1.bin')
        await _flow(db_session, DEFAULT_ORG_ID, "Quoted", _step_definition('fw"image 1.bin'))

        with pytest.raises(HTTPException) as exc:
            await delete_file(file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 409
    assert "Quoted" in str(exc.value.detail)


# ── Move guard ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_file_a_flow_names_by_path_cannot_be_moved(db_session):
    from apps.api.routers.repositories import move_file
    from apps.api.schemas import FileMoveRequest

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        await _flow(db_session, DEFAULT_ORG_ID, "Stage Flow", _step_definition("iosxe/cat9k.bin"))

        with pytest.raises(HTTPException) as exc:
            await move_file(
                file_id=stored.id,
                request=FileMoveRequest(destination_folder_path="archive"),
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )

    assert exc.value.status_code == 409
    assert "Stage Flow" in str(exc.value.detail)
    assert "by its path" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_a_file_a_flow_names_only_by_id_can_still_be_moved(db_session):
    from apps.api.routers.repositories import move_file
    from apps.api.schemas import FileMoveRequest

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        await _flow(
            db_session,
            DEFAULT_ORG_ID,
            "By Id",
            {"steps": [{"id": "s", "config": {"file_ids": [str(stored.id)]}}]},
        )

        moved = await move_file(
            file_id=stored.id,
            request=FileMoveRequest(destination_folder_path="archive"),
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert moved.folder_path == "archive"


@pytest.mark.asyncio
async def test_a_file_a_flow_names_by_path_cannot_be_renamed(db_session):
    from apps.api.routers.repositories import update_file
    from apps.api.schemas import StoredFileUpdate

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        await _flow(db_session, DEFAULT_ORG_ID, "Stage Flow", _step_definition("iosxe/cat9k.bin"))

        with pytest.raises(HTTPException) as exc:
            await update_file(
                file_id=stored.id,
                request=StoredFileUpdate(filename="cat9k-old.bin"),
                principal=None,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )

    assert exc.value.status_code == 409
    assert "Stage Flow" in str(exc.value.detail)
    assert "renaming it would break them" in str(exc.value.detail)
    await db_session.refresh(stored)
    assert stored.filename == "cat9k.bin"


@pytest.mark.asyncio
async def test_a_folder_holding_a_file_a_flow_names_by_path_cannot_be_renamed(
    db_session,
):
    from apps.api.models import FileRepositoryFolder
    from apps.api.routers.repositories import rename_file_repository_folder
    from apps.api.schemas import FileRepositoryFolderRenameRequest

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        db_session.add(
            FileRepositoryFolder(
                id=uuid4(), org_id=DEFAULT_ORG_ID, file_repository_id=repo.id, path="iosxe"
            )
        )
        await _file(db_session, repo, "cat9k.bin", folder="iosxe/17.9")
        await _flow(
            db_session, DEFAULT_ORG_ID, "Stage Flow", _step_definition("iosxe/17.9/cat9k.bin")
        )

        with pytest.raises(HTTPException) as exc:
            await rename_file_repository_folder(
                file_repository_id=repo.id,
                request=FileRepositoryFolderRenameRequest(from_path="iosxe", to_path="ios-xe"),
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )

    assert exc.value.status_code == 409
    assert "Stage Flow" in str(exc.value.detail)


# ── Repository rename guard ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_repository_a_flow_names_cannot_be_renamed(db_session):
    from apps.api.routers.repositories import update_file_repository
    from apps.api.schemas import FileRepositoryUpdate

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        await _flow(db_session, DEFAULT_ORG_ID, "Stage Flow", _step_definition("iosxe/cat9k.bin"))

        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=repo.id,
                request=FileRepositoryUpdate(name="Firmware images"),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )

    assert exc.value.status_code == 409
    assert "Stage Flow" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_a_repository_named_only_by_other_organizations_own_can_be_renamed(db_session):
    from apps.api.routers.repositories import update_file_repository
    from apps.api.schemas import FileRepositoryUpdate

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        # Another organization names its own repository of the same name.
        other = await _org(db_session, "other")
        await _repo(db_session, other.id)
        await _flow(db_session, other.id, "Their Flow", _step_definition("iosxe/cat9k.bin"))
        # A flow of this organization that names files only by id.
        await _flow(db_session, DEFAULT_ORG_ID, "By Id", {"steps": [{"config": {"file_ids": []}}]})

        updated = await update_file_repository(
            file_repository_id=repo.id,
            request=FileRepositoryUpdate(name="Firmware images"),
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )

    assert updated.name == "Firmware images"


# ── Review follow-ups ─────────────────────────────────────────────────────────


def test_a_reference_stored_as_json_text_or_inside_an_invalid_one_is_found():
    from apps.api.services.file_refs import iter_file_refs

    definition = {
        "form": {"default_value": '{"repository": "Firmware", "path": "x/a.bin"}'},
        "list": '[{"repository": "Firmware", "path": "y.bin"}]',
        # An invalid outer reference still holds a valid one inside.
        "outer": {"repository": " ", "path": "z", "inner": {"repository": REPO, "path": "w"}},
        "template": "{{ inputs.firmware }}",
    }

    assert sorted((ref.repository, ref.path) for ref in iter_file_refs(definition)) == [
        ("Firmware", "w"),
        ("Firmware", "x/a.bin"),
        ("Firmware", "y.bin"),
    ]


@pytest.mark.asyncio
async def test_a_file_a_flow_names_as_json_text_cannot_be_deleted(db_session):
    from apps.api.routers.repositories import delete_file

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        await _flow(
            db_session,
            DEFAULT_ORG_ID,
            "Text Default",
            {"form": {"default_value": '{"repository": "Firmware", "path": "iosxe/cat9k.bin"}'}},
        )

        with pytest.raises(HTTPException) as exc:
            await delete_file(file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 409
    assert "Text Default" in str(exc.value.detail)


def test_a_reference_in_json_text_with_escaped_keys_or_names_is_found():
    from apps.api.services.file_refs import iter_file_refs

    definition = {
        "key": '{"\\u0072epository": "Firmware", "path": "x/a.bin"}',
        "name": '{"repository": "\\u0046irmware", "path": "x\\/b.bin"}',
    }

    assert sorted((ref.repository, ref.path) for ref in iter_file_refs(definition)) == [
        ("Firmware", "x/a.bin"),
        ("Firmware", "x/b.bin"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        '{"repository": "\\u0046irmware", "path": "iosxe/cat9k.bin"}',
        '{"\\u0072epository": "Firmware", "path": "iosxe\\/cat9k.bin"}',
    ],
)
async def test_a_file_a_flow_names_in_escaped_json_text_cannot_be_deleted(db_session, text):
    from apps.api.routers.repositories import delete_file

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        await _flow(
            db_session, DEFAULT_ORG_ID, "Escaped Default", {"form": {"default_value": text}}
        )

        with pytest.raises(HTTPException) as exc:
            await delete_file(file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 409
    assert "Escaped Default" in str(exc.value.detail)


def test_a_reference_in_python_literal_text_is_found():
    """The step SDK reads a file setting as a Python literal when it is not JSON."""
    from apps.api.services.file_refs import iter_file_refs

    definition = {
        "plain": "{'repository': 'Firmware', 'path': 'x/a.bin'}",
        "escaped": "[{'repository': '\\x46irmware', 'path': 'x/b.bin'}]",
        "not_a_literal": "{ steps.stage.output.file }",
    }

    assert sorted((ref.repository, ref.path) for ref in iter_file_refs(definition)) == [
        ("Firmware", "x/a.bin"),
        ("Firmware", "x/b.bin"),
    ]


@pytest.mark.asyncio
async def test_a_file_named_in_escaped_python_literal_text_cannot_be_deleted(db_session):
    from apps.api.routers.repositories import delete_file

    setting = "{'repository': '\\x46irmware', 'path': 'iosxe/cat9k.bin'}"
    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        await _flow(
            db_session,
            DEFAULT_ORG_ID,
            "Literal Setting",
            {"steps": [{"config": {"file": setting}}]},
        )

        with pytest.raises(HTTPException) as exc:
            await delete_file(file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 409
    assert "Literal Setting" in str(exc.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ['Firm"ware', "Firm\\ware", 'F"i\\rm"'])
async def test_a_file_named_in_json_text_inside_json_text_cannot_be_deleted(db_session, name):
    """A quote or backslash in the name is escaped once per level of JSON text."""
    import json

    from apps.api.routers.repositories import delete_file

    reference = json.dumps({"repository": name, "path": "iosxe/cat9k.bin"})
    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID, name=name)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        await _flow(
            db_session,
            DEFAULT_ORG_ID,
            "Nested Default",
            {"form": {"default_value": json.dumps([reference])}},
        )

        with pytest.raises(HTTPException) as exc:
            await delete_file(file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 409
    assert "Nested Default" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_a_folder_that_only_decodes_alike_is_not_another_copy(db_session):
    """``rel%20stable`` and ``rel stable`` are two folders to a reference's path."""
    from apps.api.routers.repositories import delete_file

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        encoded = await _file(db_session, repo, "a.bin", folder="rel%20stable")
        await _file(db_session, repo, "a.bin", folder="rel stable")
        await _flow(
            db_session, DEFAULT_ORG_ID, "Encoded Flow", _step_definition("rel%20stable/a.bin")
        )

        with pytest.raises(HTTPException) as exc:
            await delete_file(
                file_id=encoded.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
            )

    assert exc.value.status_code == 409
    assert "Encoded Flow" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_an_extra_copy_can_be_removed_while_another_keeps_the_path(db_session, monkeypatch):
    from apps.api.routers.repositories import delete_file

    async def fake_resolve(db, repository):
        return None

    monkeypatch.setattr("apps.api.routers.repositories.resolve_repository_connection", fake_resolve)
    monkeypatch.setattr("apps.api.routers.repositories.delete_object", lambda **kwargs: True)

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        first = await _file(db_session, repo, "a.bin", folder="x")
        second = await _file(db_session, repo, "a.bin", folder="x")
        await _flow(db_session, DEFAULT_ORG_ID, "Stage Flow", _step_definition("x/a.bin"))

        result = await delete_file(
            file_id=first.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
        )
        # The last copy is what the flow finds now.
        with pytest.raises(HTTPException) as exc:
            await delete_file(file_id=second.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert result["status"] == "deleted"
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_a_shared_flow_run_by_an_organization_blocks_moving_its_file(
    db_session,
):
    from apps.api.routers.repositories import move_file
    from apps.api.schemas import FileMoveRequest

    with org_context_vars(DEFAULT_ORG_ID):
        shared = await _org(db_session, "shared", is_shared=True)
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        stored = await _file(db_session, repo, "cat9k.bin", folder="iosxe")
        # The shared organization's flow runs in this organization too, where
        # "Firmware" is this organization's own repository.
        await _flow(db_session, shared.id, "Shared Flow", _step_definition("iosxe/cat9k.bin"))

        with pytest.raises(HTTPException) as exc:
            await move_file(
                file_id=stored.id,
                request=FileMoveRequest(destination_folder_path="archive"),
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )

    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_a_repository_may_not_take_the_name_of_a_shared_one_its_flows_use(db_session):
    from apps.api.routers.repositories import update_file_repository
    from apps.api.schemas import FileRepositoryUpdate

    with org_context_vars(DEFAULT_ORG_ID):
        shared = await _org(db_session, "shared", is_shared=True)
        await _repo(db_session, shared.id, "Images")
        staging = await _repo(db_session, DEFAULT_ORG_ID, "Staging")
        unused = await _repo(db_session, DEFAULT_ORG_ID, "Unused")
        await _flow(db_session, DEFAULT_ORG_ID, "Uses Shared", _step_definition("a.bin", "Images"))

        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=staging.id,
                request=FileRepositoryUpdate(name="Images"),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        # A shared name nobody here uses is free to take.
        renamed = await update_file_repository(
            file_repository_id=unused.id,
            request=FileRepositoryUpdate(name="Other shared"),
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )

    assert exc.value.status_code == 409
    assert "Uses Shared" in str(exc.value.detail)
    assert renamed.name == "Other shared"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        # As the interface builder stores it, and as it is compiled.
        {"field_type": "files.repository_file", "config": {"repository": "Firmware"}},
        {"type": "files.repository_file", "config": {"repository": "Firmware"}},
    ],
)
async def test_a_repository_a_file_field_is_limited_to_cannot_be_renamed(db_session, field):
    """Its picker and run creation would find no repository by that name."""
    from apps.api.routers.repositories import update_file_repository
    from apps.api.schemas import FileRepositoryUpdate

    with org_context_vars(DEFAULT_ORG_ID):
        repo = await _repo(db_session, DEFAULT_ORG_ID)
        await _flow(db_session, DEFAULT_ORG_ID, "Limited Field", {"interface": {"fields": [field]}})

        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=repo.id,
                request=FileRepositoryUpdate(name="Images"),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )

    assert exc.value.status_code == 409
    assert "Limited Field" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_an_import_may_not_create_a_repository_named_like_a_shared_one_in_use(db_session):
    """Configuration Exchange follows the API's rule for a shared repository's name."""
    from apps.api.services.sync.platform.errors import PlatformSyncError
    from apps.api.services.sync.serialization.adapters.file_repository import (
        FileRepositoryAdapter,
    )

    payload = {"endpoint_url": "http://objectstore:9000", "bucket": "hegemony"}
    with org_context_vars(DEFAULT_ORG_ID):
        shared = await _org(db_session, "shared", is_shared=True)
        await _repo(db_session, shared.id, "Images")
        await _repo(db_session, shared.id, "Other shared")
        await _flow(db_session, DEFAULT_ORG_ID, "Uses Shared", _step_definition("a.bin", "Images"))
        adapter = FileRepositoryAdapter()

        with pytest.raises(PlatformSyncError) as exc:
            await adapter.apply_upsert(db_session, "Images", {"name": "Images", **payload})
        # A shared name nobody here uses is free to take.
        await adapter.apply_upsert(db_session, "Other shared", {"name": "Other shared", **payload})

    assert exc.value.code == "OPERATOR_ACTION_REQUIRED"
    assert "Uses Shared" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_a_required_file_field_refuses_an_empty_selection(db_session, default_org):
    from apps.api.schemas import (
        CompiledField,
        CompiledInterfaceContract,
        CompiledRow,
        CompiledSection,
    )
    from apps.api.services.flow_interface.resolver import resolve_contract_inputs

    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["fw"])])],
        fields={
            "fw": CompiledField(
                type="files.repository_file",
                label="Firmware",
                required=True,
                config={"multiple": True},
            )
        },
    )

    for empty in ([], "", "  ", "[]", " [ ] "):
        _, errors, _ = await resolve_contract_inputs(
            contract, {"fw": empty}, _ctx(db_session, default_org.id), get_registry()
        )
        assert errors == ["Required field 'fw' was not provided"], empty


@pytest.mark.asyncio
async def test_an_optional_file_field_accepts_an_empty_selection(db_session, default_org):
    from apps.api.schemas import (
        CompiledField,
        CompiledInterfaceContract,
        CompiledRow,
        CompiledSection,
    )
    from apps.api.services.flow_interface.resolver import resolve_contract_inputs

    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["fw"])])],
        fields={
            "fw": CompiledField(
                type="files.repository_file",
                label="Firmware",
                required=False,
                config={"multiple": True},
            )
        },
    )

    for empty in ([], "", "[]"):
        resolved, errors, _ = await resolve_contract_inputs(
            contract, {"fw": empty}, _ctx(db_session, default_org.id), get_registry()
        )
        assert errors == [], empty
        assert resolved.get("fw") is None, empty


@pytest.mark.asyncio
async def test_a_templated_selector_missing_a_key_is_a_field_error(db_session, default_org):
    with pytest.raises(ValueError, match="A file reference is"):
        await RepositoryFileField().resolve_value(
            [{"path": "{{ vars.FW_PATH }}"}], {"multiple": True}, _ctx(db_session, default_org.id)
        )


def test_a_link_request_trims_before_it_applies_the_length_limits():
    from apps.api.routers.file_links import FileLinkRequest
    from apps.api.services.file_refs import MAX_PATH_LENGTH

    longest = "/".join(["d" * 99] * 7) + "/" + "f" * (MAX_PATH_LENGTH - 7 * 100)
    assert len(longest) == MAX_PATH_LENGTH

    request = FileLinkRequest(step_run_id=uuid4(), repository=f" {REPO} ", path=f"/{longest}")

    assert request.file_ref() == FileRef(repository=REPO, path=longest)
