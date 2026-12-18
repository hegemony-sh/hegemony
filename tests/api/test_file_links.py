# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Download links a running step issues for a file-repository file.

The routes run in the real app: the internal one with the internal token, the
public ``/dl/<token>/<filename>`` one with no credential but the link. Object
storage is a fake that serves fixed bytes; what matters here is who gets a
link, what a link opens, and when it stops working.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    AuditLog,
    FileRepository,
    Organization,
    Run,
    RunAccessToken,
    StepRun,
    StoredFile,
)
from apps.api.routers import repositories as repositories_router
from apps.api.services import file_links as service
from apps.api.services.api_tokens import hash_token
from apps.api.services.run_tokens import mint_run_token
from packages.core import get_settings
from packages.core.enums import RunStatus, StepStatus
from tests.service_tokens import use_service_tokens

INTERNAL_TOKEN = "internal-test-token"
HEADERS = {"Authorization": f"Bearer {INTERNAL_TOKEN}"}
EXTERNAL = "https://hegemony.example.com/api"
CONTENT = b"image-bytes-" * 100
FILENAME = "cat9k_iosxe.17.09.05.SPA.bin"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    settings = get_settings()
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)
    monkeypatch.setattr(settings, "api_external_url", EXTERNAL + "/")


@pytest.fixture(autouse=True)
def _object_store(monkeypatch):
    """Serve ``CONTENT`` for every object, without an object store."""

    async def _connection(db, repo):
        return object()

    def _info(*, bucket: str, key: str, conn: Any) -> dict[str, Any]:
        return {"content_length": len(CONTENT)}

    def _stream(*, bucket: str, key: str, conn: Any):
        yield CONTENT[:500]
        yield CONTENT[500:]

    monkeypatch.setattr(repositories_router, "_resolve_connection_or_503", _connection)
    monkeypatch.setattr(repositories_router, "get_object_info", _info)
    monkeypatch.setattr(repositories_router, "stream_object", _stream)


async def _file(
    db: AsyncSession,
    org_id: UUID,
    *,
    filename: str = FILENAME,
    repository: str | None = None,
    config: dict[str, Any] | None = None,
) -> StoredFile:
    repo = FileRepository(
        id=uuid4(),
        org_id=org_id,
        name=repository or f"repo-{uuid4().hex[:8]}",
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix="files",
        config=config or {},
        is_default=False,
    )
    stored = StoredFile(
        id=uuid4(),
        org_id=org_id,
        file_repository_id=repo.id,
        type="file",
        filename=filename,
        content_type="application/octet-stream",
        size_bytes=len(CONTENT),
        sha256="ab" * 32,
        md5="cd" * 16,
        object_key=f"files/{uuid4().hex}/{filename}",
        source="upload",
    )
    db.add_all([repo, stored])
    await db.commit()
    return stored


async def _step(
    db: AsyncSession,
    org_id: UUID,
    *,
    run_status: RunStatus = RunStatus.RUNNING,
    step_status: StepStatus = StepStatus.RUNNING,
) -> tuple[Run, StepRun]:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="upgrade",
        flow_version=1,
        flow_name="upgrade/stage-image",
        workflow_id=f"run-{run_id}",
        status=run_status,
    )
    step_run = StepRun(
        id=uuid4(),
        run_id=run_id,
        step_id="stage",
        name="Stage image",
        handler="netcli.file_download",
        sequence=1,
        status=step_status,
    )
    db.add_all([run, step_run])
    await db.commit()
    return run, step_run


async def _org(db: AsyncSession, slug: str, *, is_shared: bool = False) -> Organization:
    org = Organization(id=uuid4(), slug=slug, name=slug, is_active=True, is_shared=is_shared)
    db.add(org)
    await db.commit()
    return org


async def _open(client, run: Run, step_run: StepRun, stored_id: UUID, **body: Any):
    return await client.post(
        f"/internal/runs/{run.id}/file-links",
        json={"step_run_id": str(step_run.id), "file_id": str(stored_id), **body},
        headers=HEADERS,
    )


def _path(url: str) -> str:
    assert url.startswith(EXTERNAL + "/dl/")
    return url[len(EXTERNAL) :]


@pytest.mark.asyncio
async def test_a_running_step_gets_a_link_a_target_downloads_with_no_other_credential(
    api_client, db_session, default_org
):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)

    response = await _open(api_client, run, step_run, stored.id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filename"] == FILENAME
    assert body["size_bytes"] == len(CONTENT)
    assert body["sha256"] == "ab" * 32
    assert body["md5"] == "cd" * 16
    # No query string, the file name last: what a device's HTTP client can take.
    assert body["url"] == EXTERNAL + body["path"]
    assert body["path"].startswith("/dl/hgm_run_")
    assert body["path"].endswith("/" + FILENAME)
    assert "?" not in body["url"]

    download = await api_client.get(body["path"])

    assert download.status_code == 200
    assert download.content == CONTENT
    assert download.headers["content-length"] == str(len(CONTENT))
    # The token decides each request, so no cache may answer in its place.
    assert download.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_issuing_a_link_is_audited_with_the_run_and_step_and_never_the_token(
    api_client, db_session, default_org
):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)

    body = (await _open(api_client, run, step_run, stored.id)).json()

    token = body["path"].split("/")[2]
    rows = await db_session.execute(select(AuditLog).where(AuditLog.resource_type == "stored_file"))
    [audit] = list(rows.scalars())
    assert audit.action == "access"
    assert audit.actor_sub == f"run:{run.id}"
    assert audit.actor_username == f"run:{run.id}/stage"
    assert audit.resource_id == str(stored.id)
    assert audit.org_id == default_org.id
    assert token not in str(audit.details_json)
    assert body["token_id"] in str(audit.details_json)
    [row] = list((await db_session.execute(select(RunAccessToken))).scalars())
    # The scope names the file and the content the link was issued for.
    assert row.scope == f"file:{stored.id}@{stored.sha256}"
    # Only the digest is stored, and a prefix too short to be the token.
    assert row.token_hash == hash_token(token)
    assert row.display_prefix == token[:12]


@pytest.mark.asyncio
async def test_the_link_lasts_as_long_as_asked_within_the_limits(
    api_client, db_session, default_org
):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)

    body = (await _open(api_client, run, step_run, stored.id, ttl_seconds=120)).json()
    too_long = await _open(
        api_client, run, step_run, stored.id, ttl_seconds=service.MAX_TTL_SECONDS + 1
    )

    expires = datetime.fromisoformat(body["expires_at"])
    assert timedelta(seconds=100) < expires - datetime.now(UTC) <= timedelta(seconds=120)
    assert too_long.status_code == 422


@pytest.mark.asyncio
async def test_without_an_external_address_the_link_has_a_path_and_no_url(
    api_client, db_session, default_org, monkeypatch
):
    monkeypatch.setattr(get_settings(), "api_external_url", "")
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)

    body = (await _open(api_client, run, step_run, stored.id)).json()

    assert body["url"] is None
    assert (await api_client.get(body["path"])).status_code == 200


DIRECT = "http://dl.branch-lab.example:8080/hegemony"


@pytest.mark.asyncio
async def test_a_repository_with_a_direct_download_url_hands_targets_that_address(
    api_client, db_session, default_org
):
    stored = await _file(db_session, default_org.id, config={"direct_download_url": DIRECT})
    run, step_run = await _step(db_session, default_org.id)

    body = (await _open(api_client, run, step_run, stored.id)).json()

    # The file's object key on the direct address: no API, no token, no query.
    assert body["direct"] is True
    assert body["url"] == f"{DIRECT}/{stored.object_key}"
    assert body["url"].endswith("/" + FILENAME)
    assert "hgm_run_" not in body["url"]
    assert "?" not in body["url"]
    # The API's link is still issued and still works, for steps that use it.
    assert body["path"].startswith("/dl/hgm_run_")
    assert (await api_client.get(body["path"])).status_code == 200
    [audit] = list(
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.resource_type == "stored_file")
            )
        ).scalars()
    )
    assert audit.details_json["direct_download"] is True


@pytest.mark.asyncio
async def test_a_direct_download_url_works_without_an_external_api_address(
    api_client, db_session, default_org, monkeypatch
):
    monkeypatch.setattr(get_settings(), "api_external_url", "")
    stored = await _file(
        db_session,
        default_org.id,
        filename="golden config #2.txt",
        config={"direct_download_url": DIRECT + "/"},
    )
    run, step_run = await _step(db_session, default_org.id)

    body = (await _open(api_client, run, step_run, stored.id)).json()

    assert body["direct"] is True
    assert body["url"].startswith(DIRECT + "/files/")
    assert body["url"].endswith("/golden%20config%20%232.txt")


@pytest.mark.asyncio
async def test_without_a_direct_download_url_the_link_is_the_apis(
    api_client, db_session, default_org
):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)

    body = (await _open(api_client, run, step_run, stored.id)).json()

    assert body["direct"] is False
    assert body["url"] == EXTERNAL + body["path"]
    [audit] = list(
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.resource_type == "stored_file")
            )
        ).scalars()
    )
    assert audit.details_json["direct_download"] is False


@pytest.mark.asyncio
async def test_a_file_name_that_needs_escaping_is_escaped_in_the_link(
    api_client, db_session, default_org
):
    stored = await _file(db_session, default_org.id, filename="golden config #2.txt")
    run, step_run = await _step(db_session, default_org.id)

    body = (await _open(api_client, run, step_run, stored.id)).json()

    assert body["path"].endswith("/golden%20config%20%232.txt")
    assert (await api_client.get(body["path"])).status_code == 200


@pytest.mark.asyncio
async def test_another_organizations_file_is_not_found(api_client, db_session, default_org):
    other = await _org(db_session, "other")
    stored = await _file(db_session, other.id)
    run, step_run = await _step(db_session, default_org.id)

    unknown_id = uuid4()
    response = await _open(api_client, run, step_run, stored.id)
    unknown = await _open(api_client, run, step_run, unknown_id)

    assert response.status_code == 404
    assert unknown.status_code == 404
    # The same answer for a file elsewhere and a file nowhere.
    assert response.json()["detail"].replace(str(stored.id), "") == unknown.json()[
        "detail"
    ].replace(str(unknown_id), "")
    assert list((await db_session.execute(select(RunAccessToken))).scalars()) == []


@pytest.mark.asyncio
async def test_a_file_the_shared_organization_publishes_can_be_linked(
    api_client, db_session, default_org
):
    shared = await _org(db_session, "shared", is_shared=True)
    stored = await _file(db_session, shared.id)
    run, step_run = await _step(db_session, default_org.id)

    response = await _open(api_client, run, step_run, stored.id)

    assert response.status_code == 200, response.text
    assert (await api_client.get(response.json()["path"])).content == CONTENT


@pytest.mark.asyncio
async def test_a_file_the_shared_organization_publishes_can_be_linked_by_path(
    api_client, db_session, default_org
):
    """Run creation accepts a shared repository's file by path; so must the step."""
    shared = await _org(db_session, "shared", is_shared=True)
    stored = await _file(db_session, shared.id)
    repository = await db_session.get(FileRepository, stored.file_repository_id)
    run, step_run = await _step(db_session, default_org.id)

    response = await api_client.post(
        f"/internal/runs/{run.id}/file-links",
        json={
            "step_run_id": str(step_run.id),
            "repository": repository.name,
            "path": stored.filename,
        },
        headers=HEADERS,
    )

    assert response.status_code == 200, response.text
    assert response.json()["file_id"] == str(stored.id)
    assert (await api_client.get(response.json()["path"])).content == CONTENT


@pytest.mark.asyncio
async def test_a_path_that_leads_to_another_file_is_not_given_as_a_reference(
    api_client, db_session, default_org
):
    """The shared file by id; its repository name and path find the run's own file."""
    shared = await _org(db_session, "shared", is_shared=True)
    shared_file = await _file(db_session, shared.id, repository="Firmware")
    own_file = await _file(db_session, default_org.id, repository="Firmware")
    run, step_run = await _step(db_session, default_org.id)

    shadowed = await _open(api_client, run, step_run, shared_file.id)
    own = await _open(api_client, run, step_run, own_file.id)

    assert shadowed.status_code == 200, shadowed.text
    body = shadowed.json()
    assert (body["file_id"], body["repository"], body["file_path"]) == (
        str(shared_file.id),
        "Firmware",
        "",
    )
    assert own.status_code == 200, own.text
    assert own.json()["file_path"] == FILENAME


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_status", "step_status"),
    [
        (RunStatus.SUCCESS, StepStatus.SUCCESS),
        (RunStatus.RUNNING, StepStatus.SUCCESS),
        (RunStatus.RUNNING, StepStatus.PENDING),
    ],
)
async def test_only_a_running_step_of_a_live_run_gets_a_link(
    api_client, db_session, default_org, run_status, step_status
):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(
        db_session, default_org.id, run_status=run_status, step_status=step_status
    )

    response = await _open(api_client, run, step_run, stored.id)

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_a_step_run_of_another_run_gets_no_link(api_client, db_session, default_org):
    stored = await _file(db_session, default_org.id)
    run, _ = await _step(db_session, default_org.id)
    _, other_step_run = await _step(db_session, default_org.id)

    response = await _open(api_client, run, other_step_run, stored.id)

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_revoked_link_stops_working_and_revoking_is_idempotent(
    api_client, db_session, default_org
):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)
    body = (await _open(api_client, run, step_run, stored.id)).json()
    revoke = f"/internal/runs/{run.id}/file-links/{body['token_id']}"

    first = await api_client.delete(revoke, headers=HEADERS)
    second = await api_client.delete(revoke, headers=HEADERS)
    unknown = await api_client.delete(
        f"/internal/runs/{run.id}/file-links/{uuid4()}", headers=HEADERS
    )

    assert (first.status_code, second.status_code, unknown.status_code) == (204, 204, 204)
    assert (await api_client.get(body["path"])).status_code == 404


@pytest.mark.asyncio
async def test_revoking_a_link_leaves_a_token_of_another_scope_alone(
    api_client, db_session, default_org
):
    run, _ = await _step(db_session, default_org.id)
    _, row = await mint_run_token(
        db_session, run, step_id="plan", scope="tf_state:network", ttl_seconds=600
    )
    await db_session.commit()

    response = await api_client.delete(
        f"/internal/runs/{run.id}/file-links/{row.id}", headers=HEADERS
    )

    assert response.status_code == 204
    await db_session.refresh(row)
    assert row.revoked_at is None


@pytest.mark.asyncio
async def test_an_expired_link_stops_working(api_client, db_session, default_org):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)
    body = (await _open(api_client, run, step_run, stored.id)).json()
    [row] = list((await db_session.execute(select(RunAccessToken))).scalars())
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()

    assert (await api_client.get(body["path"])).status_code == 404


@pytest.mark.asyncio
async def test_a_link_opens_its_one_file_under_its_own_name_only(
    api_client, db_session, default_org
):
    stored = await _file(db_session, default_org.id)
    await _file(db_session, default_org.id, filename="other.bin")
    run, step_run = await _step(db_session, default_org.id)
    body = (await _open(api_client, run, step_run, stored.id)).json()
    token = body["path"].split("/")[2]

    other_name = await api_client.get(f"/dl/{token}/other.bin")
    unknown_token = await api_client.get(f"/dl/hgm_run_{'x' * 43}/{FILENAME}")

    assert other_name.status_code == 404
    assert unknown_token.status_code == 404
    assert other_name.json() == unknown_token.json() == {"detail": "Not found"}


@pytest.mark.asyncio
async def test_a_run_token_of_another_scope_opens_no_file(api_client, db_session, default_org):
    await _file(db_session, default_org.id)
    run, _ = await _step(db_session, default_org.id)
    token, _ = await mint_run_token(
        db_session, run, step_id="plan", scope="tf_state:network", ttl_seconds=600
    )
    await db_session.commit()

    assert (await api_client.get(f"/dl/{token}/{FILENAME}")).status_code == 404


@pytest.mark.asyncio
async def test_a_link_to_a_file_deleted_since_stops_working(api_client, db_session, default_org):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)
    body = (await _open(api_client, run, step_run, stored.id)).json()
    stored.deleted_at = datetime.now(UTC)
    await db_session.commit()

    assert (await api_client.get(body["path"])).status_code == 404


@pytest.mark.asyncio
async def test_a_link_to_a_file_replaced_in_place_since_stops_working(
    api_client, db_session, default_org
):
    # A Git sync replaces a file's content under the same id; the link was
    # issued for the old content and must not serve the new.
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)
    body = (await _open(api_client, run, step_run, stored.id)).json()
    assert (await api_client.get(body["path"])).status_code == 200
    stored.sha256 = "f" * 64
    await db_session.commit()

    assert (await api_client.get(body["path"])).status_code == 404


@pytest.mark.asyncio
async def test_a_link_issued_without_a_checksum_still_opens_its_file(
    api_client, db_session, default_org
):
    # Links issued before links named their content carry only the file id.
    stored = await _file(db_session, default_org.id)
    run, _ = await _step(db_session, default_org.id)
    token, _ = await mint_run_token(
        db_session, run, step_id="plan", scope=service.file_scope(stored.id), ttl_seconds=600
    )
    await db_session.commit()

    assert (await api_client.get(f"/dl/{token}/{FILENAME}")).status_code == 200


@pytest.mark.asyncio
async def test_a_file_whose_object_is_missing_answers_the_same_not_found(
    api_client, db_session, default_org, monkeypatch
):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)
    body = (await _open(api_client, run, step_run, stored.id)).json()

    def _missing(*, bucket: str, key: str, conn: Any) -> dict[str, Any]:
        raise ValueError(f"Object not found: {bucket}/{key}")

    monkeypatch.setattr(repositories_router, "get_object_info", _missing)

    response = await api_client.get(body["path"])

    assert response.status_code == 404
    assert response.json() == {"detail": "Not found"}


@pytest.mark.asyncio
async def test_a_repository_that_cannot_be_reached_answers_the_same_not_found(
    api_client, db_session, default_org, monkeypatch
):
    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)
    body = (await _open(api_client, run, step_run, stored.id)).json()

    async def _unavailable(db, repo):
        raise HTTPException(
            status_code=503, detail=f"File repository '{repo.name}' credentials: SecretError"
        )

    monkeypatch.setattr(repositories_router, "_resolve_connection_or_503", _unavailable)

    response = await api_client.get(body["path"])

    assert response.status_code == 404
    # Nothing about the repository reaches an anonymous caller.
    assert response.json() == {"detail": "Not found"}


def test_the_download_route_gives_its_database_session_back_before_streaming():
    """A download can take an hour; the stream reads the object store only."""
    from fastapi.routing import APIRoute

    from apps.api.main import app

    [route] = [
        r for r in app.routes if isinstance(r, APIRoute) and r.path == "/dl/{token}/{filename}"
    ]
    scopes = {getattr(dep.call, "__name__", ""): dep.scope for dep in route.dependant.dependencies}
    assert scopes == {"get_db": "function"}


@pytest.mark.asyncio
async def test_a_file_name_outside_latin_1_downloads_with_an_encoded_header(
    api_client, db_session, default_org
):
    """A response header cannot carry such a name as it is."""
    stored = await _file(db_session, default_org.id, filename="obraz-Ž-日本.bin")
    run, step_run = await _step(db_session, default_org.id)
    body = (await _open(api_client, run, step_run, stored.id)).json()

    response = await api_client.get(body["path"])

    assert response.status_code == 200
    assert response.content == CONTENT
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment; filename=")
    assert "filename*=UTF-8''" in disposition
    disposition.encode("latin-1")


@pytest.mark.asyncio
async def test_a_file_a_running_step_downloads_cannot_be_renamed_until_its_link_ends(
    api_client, db_session, default_org
):
    """The link carries the file's name: a rename would break the download."""
    from apps.api.routers.repositories import update_file
    from apps.api.schemas import StoredFileUpdate
    from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars

    stored = await _file(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)
    body = (await _open(api_client, run, step_run, stored.id)).json()

    async def _rename() -> None:
        with org_context_vars(default_org.id):
            await update_file(
                file_id=stored.id,
                request=StoredFileUpdate(filename="renamed.bin"),
                principal=None,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )

    with pytest.raises(HTTPException) as exc:
        await _rename()
    assert exc.value.status_code == 409
    assert str(run.id) in str(exc.value.detail)
    assert (await api_client.get(body["path"])).status_code == 200

    # Once the step closes its link, the file can be renamed.
    revoked = await api_client.delete(
        f"/internal/runs/{run.id}/file-links/{body['token_id']}", headers=HEADERS
    )
    assert revoked.status_code in (200, 204)
    await _rename()
    await db_session.refresh(stored)
    assert stored.filename == "renamed.bin"
