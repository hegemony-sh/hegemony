# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run sources: a run pins the Git and file-repository sources its steps name.

Git is real (a local repository); the object store, which also holds the file
repositories' files, is a dict.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import subprocess
import tarfile
import threading
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi import HTTPException
from sqlalchemy import event, func, select

from apps.api.models import (
    FileRepository,
    FileRepositoryFolder,
    FlowDefinition,
    FlowDefinitionVersion,
    GitRepository,
    Organization,
    Run,
    RunSource,
    StoredFile,
)
from apps.api.routers.internal import download_run_source_internal, list_run_sources_internal
from apps.api.routers.runs import list_run_sources
from apps.api.schemas import RunCreate
from apps.api.services import git_ops, run_sources, s3_client
from apps.api.services.runs import create_run_from_request
from packages.core.settings import get_settings
from packages.core.step_handlers import registry
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_ctx


def _git(cwd, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """A local repository on branch main: ansible/site.yml, ansible/link (a symlink), README."""
    original_args = git_ops._base_git_args
    monkeypatch.setattr(
        git_ops, "_base_git_args", lambda: original_args() + ["-c", "protocol.file.allow=always"]
    )

    async def _accept_url(url, *, allow_insecure=False):
        return None

    # The URL checks (https only, no private addresses) are tested in test_git_ops.
    monkeypatch.setattr(git_ops, "validate_git_url", _accept_url)
    repo = tmp_path / "remote"
    (repo / "ansible").mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "ansible" / "site.yml").write_text("v1\n")
    (repo / "ansible" / "link").symlink_to("/etc/passwd")
    (repo / "README").write_text("readme\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "v1")
    return repo


@pytest.fixture
def store(monkeypatch):
    """The object store: a dict of key -> bytes, with the platform S3 settings set."""
    settings = get_settings()
    monkeypatch.setattr(settings, "s3_access_key_id", "test-key", raising=False)
    monkeypatch.setattr(settings, "s3_secret_access_key", "test-secret", raising=False)
    monkeypatch.setattr(settings, "s3_bucket", "test-bucket", raising=False)
    monkeypatch.setattr(settings, "s3_prefix", "hegemony", raising=False)
    objects: dict[str, bytes] = {}

    def _put(bucket, key, body, content_type=None, *, conn=None):
        objects[key] = body.read()

    def _delete(bucket, key, *, conn=None):
        return objects.pop(key, None) is not None

    def _info(bucket, key, *, conn=None):
        if key not in objects:
            raise ValueError("Object not found")
        return {"content_length": len(objects[key]), "content_type": "application/x-tar"}

    def _stream(bucket, key, chunk_size=1024 * 1024, *, conn=None):
        yield objects[key]

    monkeypatch.setattr(s3_client, "put_object_stream", _put)
    monkeypatch.setattr(s3_client, "delete_object", _delete)
    monkeypatch.setattr(s3_client, "get_object_info", _info)
    monkeypatch.setattr(s3_client, "stream_object", _stream)
    return objects


@pytest.fixture
def fake_temporal(monkeypatch):
    calls: list[dict] = []

    class _Client:
        async def start_workflow(self, name, payload, **kwargs):
            calls.append(payload)
            return SimpleNamespace(result_run_id="temporal-run-1")

    async def _client():
        return _Client()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _client)
    return calls


async def _repository(db, org_id, url) -> GitRepository:
    repo = GitRepository(id=uuid4(), name="netops", url=str(url), branch="main", org_id=org_id)
    db.add(repo)
    await db.commit()
    return repo


async def _flow(db, org_id, *node_sources: Any, handler: str = "x.y") -> FlowDefinition:
    nodes = [{"id": "start", "type": "start"}]
    for i, sources in enumerate(node_sources):
        nodes.append(
            {"id": f"s{i}", "type": "step", "handler": handler, "config": {"sources": sources}}
        )
    nodes.append({"id": "end", "type": "terminal", "status": "SUCCESS"})
    definition = {"graph": {"nodes": nodes, "edges": []}}
    flow = FlowDefinition(
        id=uuid4(),
        name=f"flow-{uuid4().hex[:6]}",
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
    db.add_all([flow, version])
    await db.commit()
    return flow


async def _start(db, org_id, flow):
    return await create_run_from_request(
        db,
        RunCreate(flow_id=flow.id, name=None, related_targets={}, params={}),
        created_by="tester",
        run_org_id=org_id,
    )


async def _sources(db, run_id) -> list[RunSource]:
    rows = await db.execute(
        select(RunSource).where(RunSource.run_id == run_id).order_by(RunSource.path)
    )
    return list(rows.scalars())


def _files(archive: bytes) -> dict[str, str]:
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return {
            m.name: tar.extractfile(m).read().decode()  # type: ignore[union-attr]
            for m in tar.getmembers()
            if m.isfile()
        }


@pytest.mark.asyncio
async def test_run_pins_one_commit_per_ref_and_stores_each_folder(
    db_session, default_org, remote, store, fake_temporal
):
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(
        db_session,
        default_org.id,
        [{"kind": "git", "repository": "netops", "path": "ansible"}],
        [{"kind": "git", "repository": "netops", "ref": ""}, {"kind": "other"}],
    )

    created = await _start(db_session, default_org.id, flow)

    root, folder = await _sources(db_session, created.run_id)
    head = _git(remote, "rev-parse", "HEAD")
    assert root.commit_sha == folder.commit_sha == head
    assert (root.path, folder.path, folder.resolved_ref) == ("", "ansible", "main")
    # The folder's files, relative to the folder; the symlink left out.
    assert _files(store[folder.object_key]) == {"site.yml": "v1\n"}
    assert folder.file_count == 1
    assert set(_files(store[root.object_key])) == {"README", "ansible/site.yml"}
    assert len(fake_temporal) == 1


@pytest.mark.asyncio
async def test_each_run_keeps_its_commit_after_the_branch_moves(
    db_session, default_org, remote, store, fake_temporal
):
    await _repository(db_session, default_org.id, remote)
    first_sha = _git(remote, "rev-parse", "HEAD")
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])
    first = await _start(db_session, default_org.id, flow)

    (remote / "ansible" / "site.yml").write_text("v2\n")
    _git(remote, "commit", "-q", "-am", "v2")
    second = await _start(db_session, default_org.id, flow)

    (old,) = await _sources(db_session, first.run_id)
    (new,) = await _sources(db_session, second.run_id)
    assert old.commit_sha == first_sha != new.commit_sha
    assert _files(store[old.object_key])["ansible/site.yml"] == "v1\n"
    assert _files(store[new.object_key])["ansible/site.yml"] == "v2\n"

    # A step may also name the old commit itself, after the branch has moved on.
    pinned = await _flow(
        db_session, default_org.id, [{"kind": "git", "repository": "netops", "ref": first_sha}]
    )
    third = await _start(db_session, default_org.id, pinned)
    (by_sha,) = await _sources(db_session, third.run_id)
    assert by_sha.commit_sha == first_sha


@pytest.mark.parametrize(
    ("sources", "status"),
    [
        ([{"kind": "git", "repository": "missing"}], 400),
        ([{"kind": "git", "repository": "netops", "ref": "no-such-branch"}], 400),
        ([{"kind": "git", "repository": "netops", "path": "../etc"}], 400),
        ([{"kind": "git", "repository": "netops", "ref": "{{ inputs.branch }}"}], 400),
        ([{"kind": "git", "repository": "netops", "ref": "--upload-pack=x"}], 400),
    ],
)
@pytest.mark.asyncio
async def test_a_source_the_run_cannot_pin_refuses_the_run(
    db_session, default_org, remote, store, fake_temporal, sources, status
):
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, sources)

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == status
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 0
    assert fake_temporal == []


@pytest.mark.asyncio
async def test_a_failed_source_removes_the_archives_already_stored(
    db_session, default_org, remote, store, fake_temporal
):
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(
        db_session,
        default_org.id,
        [{"kind": "git", "repository": "netops"}],
        [{"kind": "git", "repository": "netops", "path": "no/such/folder"}],
    )

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 400
    assert store == {}


@pytest.mark.asyncio
async def test_a_source_over_the_size_limit_refuses_the_run(
    db_session, default_org, remote, store, fake_temporal, monkeypatch
):
    monkeypatch.setattr(get_settings(), "run_source_max_bytes", 4, raising=False)
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 413
    assert store == {}


@pytest.mark.asyncio
async def test_sources_without_an_object_store_refuse_the_run(
    db_session, default_org, remote, fake_temporal, monkeypatch
):
    monkeypatch.setattr(get_settings(), "s3_access_key_id", None, raising=False)
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_worker_lists_and_downloads_only_its_runs_sources(
    db_session, default_org, remote, store, fake_temporal
):
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])
    mine = await _start(db_session, default_org.id, flow)
    other = await _start(db_session, default_org.id, flow)

    (listed,) = await list_run_sources_internal(run_id=mine.run_id, db=db_session)
    response = await download_run_source_internal(
        run_id=mine.run_id, source_id=listed.id, db=db_session
    )
    body = b"".join([chunk async for chunk in response.body_iterator])
    assert response.headers["X-Hegemony-Sha256"] == listed.sha256
    assert "ansible/site.yml" in _files(body)

    with pytest.raises(HTTPException) as exc:
        await download_run_source_internal(run_id=other.run_id, source_id=listed.id, db=db_session)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_run_page_lists_the_pinned_sources_of_its_own_runs_only(
    db_session, default_org, remote, store, fake_temporal
):
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])
    run = await _start(db_session, default_org.id, flow)
    plain = await _start(db_session, default_org.id, await _flow(db_session, default_org.id))

    (listed,) = await list_run_sources(run_id=run.run_id, org=DEFAULT_ORG_CTX, db=db_session)
    (pinned,) = await _sources(db_session, run.run_id)
    assert (listed.repository, listed.commit_sha) == ("netops", pinned.commit_sha)
    assert await list_run_sources(run_id=plain.run_id, org=DEFAULT_ORG_CTX, db=db_session) == []

    other = Organization(id=uuid4(), slug="org-other", name="Other Org", is_active=True)
    db_session.add(other)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await list_run_sources(run_id=run.run_id, org=org_ctx(other), db=db_session)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_a_database_failure_after_pinning_removes_the_archives(
    db_session, default_org, remote, store, fake_temporal, monkeypatch
):
    """Not only a conflict: any failure before the run row commits cleans up."""
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])

    async def _fail(*args, **kwargs):
        raise RuntimeError("connection dropped")

    monkeypatch.setattr("apps.api.services.runs.append_run_started_event", _fail)

    with pytest.raises(RuntimeError, match="connection dropped"):
        await _start(db_session, default_org.id, flow)

    assert store == {}
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 0


class _HeadOnlyClient:
    """An S3 client whose head_object raises what a real store would."""

    class exceptions:  # noqa: N801 - mirrors boto3's client.exceptions
        class NoSuchKey(Exception):
            pass

    def __init__(self, error: Exception):
        self._error = error

    def head_object(self, **kwargs):
        raise self._error


def _wrapped_info_error(monkeypatch, error: Exception) -> ValueError:
    monkeypatch.setattr(s3_client, "get_s3_client", lambda conn=None: _HeadOnlyClient(error))
    with pytest.raises(ValueError) as exc:
        s3_client.get_object_info("bucket", "key")
    return exc.value


def test_only_a_missing_key_counts_as_a_missing_object(monkeypatch):
    missing = ClientError(
        {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject"
    )
    down = EndpointConnectionError(endpoint_url="https://s3.example.test")
    refused = ClientError(
        {"Error": {"Code": "403"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "HeadObject"
    )

    assert s3_client.object_missing(_wrapped_info_error(monkeypatch, missing))
    assert not s3_client.object_missing(_wrapped_info_error(monkeypatch, down))
    assert not s3_client.object_missing(_wrapped_info_error(monkeypatch, refused))


@pytest.mark.asyncio
async def test_an_unreachable_store_answers_503_so_the_worker_retries(
    db_session, default_org, remote, store, fake_temporal, monkeypatch
):
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])
    run = await _start(db_session, default_org.id, flow)
    (listed,) = await list_run_sources_internal(run_id=run.run_id, db=db_session)

    def _down(bucket, key, *, conn=None):
        cause = EndpointConnectionError(endpoint_url="https://s3.example.test")
        raise ValueError(f"Failed to get object info: {cause}") from cause

    monkeypatch.setattr(s3_client, "get_object_info", _down)
    with pytest.raises(HTTPException) as exc:
        await download_run_source_internal(run_id=run.run_id, source_id=listed.id, db=db_session)
    assert exc.value.status_code == 503

    store.clear()
    monkeypatch.setattr(
        s3_client,
        "get_object_info",
        lambda bucket, key, *, conn=None: (_ for _ in ()).throw(ValueError("Object not found")),
    )
    with pytest.raises(HTTPException) as exc:
        await download_run_source_internal(run_id=run.run_id, source_id=listed.id, db=db_session)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_an_oversized_folder_is_refused_before_anything_is_written(
    db_session, default_org, remote, store, fake_temporal, monkeypatch
):
    monkeypatch.setattr(get_settings(), "run_source_max_bytes", 4, raising=False)

    async def _no_archive(*args, **kwargs):
        raise AssertionError("archive_tree ran for a folder over the limit")

    monkeypatch.setattr(git_ops, "archive_tree", _no_archive)
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 413
    assert store == {}


@pytest.mark.asyncio
async def test_unresolvable_credentials_refuse_the_run_without_their_details(
    db_session, default_org, remote, store, fake_temporal, monkeypatch
):
    async def _auth(repo, db=None):
        raise git_ops.GitAuthError("Failed to resolve auth_secret_ref: vault path orgs/x/token")

    monkeypatch.setattr(git_ops, "resolve_auth_env", _auth)
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 502
    assert "credentials could not be resolved" in exc.value.detail
    assert "vault" not in exc.value.detail


@pytest.fixture
def own_step_type(monkeypatch) -> str:
    """A plugin's step type with a ``sources`` setting that is not about run sources."""
    registry.ensure_handlers_loaded()
    monkeypatch.setitem(
        registry._HANDLER_TYPES,
        "acme.collect",
        SimpleNamespace(
            config_schema={"properties": {"sources": {"type": "array", "title": "Sources"}}}
        ),
    )
    return "acme.collect"


@pytest.mark.parametrize(
    "sources",
    [
        ["10.0.0.1", "10.0.0.2"],
        "{{ vars.sources }}",
        {"primary": "10.0.0.1"},
        [{"kind": "git", "url": "https://git.example/netops.git"}],
        [{"kind": "file", "repository": "elsewhere", "path": "../x"}],
    ],
)
@pytest.mark.asyncio
async def test_a_plugins_own_sources_setting_is_left_to_its_step(
    db_session, default_org, fake_temporal, own_step_type, sources
):
    """1.0 ran such a flow, whatever the setting held; no object store is needed either."""
    flow = await _flow(db_session, default_org.id, sources, handler=own_step_type)

    await _start(db_session, default_org.id, flow)

    assert len(fake_temporal) == 1
    assert await db_session.scalar(select(func.count()).select_from(RunSource)) == 0


@pytest.mark.parametrize("sources", ["{{ vars.sources }}", ["netops"]])
def test_a_shipped_step_still_refuses_sources_it_cannot_read(sources):
    """The installed container plugin marks the setting, so a wrong value stops the run early."""
    definition = {
        "graph": {
            "nodes": [{"id": "s", "handler": "container.run", "params": {"sources": sources}}]
        }
    }
    with pytest.raises(run_sources.RunSourceError) as exc:
        run_sources.iter_git_source_specs(definition)
    assert exc.value.status_code == 400


def test_a_path_longer_than_its_column_is_refused():
    definition = {
        "graph": {
            "nodes": [
                {
                    "id": "s",
                    "config": {
                        "sources": [{"kind": "git", "repository": "netops", "path": "a" * 1025}]
                    },
                }
            ]
        }
    }
    with pytest.raises(run_sources.RunSourceError) as exc:
        run_sources.iter_git_source_specs(definition)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_sources_are_pinned_before_the_admission_lock(
    db_session, default_org, remote, store, fake_temporal, monkeypatch
):
    """The flow-row lock of the run limits must not be held across Git work."""
    order: list[str] = []
    real_resolve = run_sources.resolve_run_sources

    async def _resolve(*args, **kwargs):
        order.append("pin")
        return await real_resolve(*args, **kwargs)

    async def _limits(*args, **kwargs):
        order.append("limits")
        raise HTTPException(status_code=429, detail="Too many runs")

    monkeypatch.setattr("apps.api.services.runs.resolve_run_sources", _resolve)
    monkeypatch.setattr("apps.api.services.runs.enforce_run_limits", _limits)
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 429
    assert order == ["pin", "limits"]
    assert store == {}


@pytest.mark.asyncio
async def test_archives_stay_when_the_run_row_exists_after_a_failed_commit(
    db_session, default_org, remote, store, fake_temporal, monkeypatch
):
    """A commit that fails after the server wrote the row must not strand the run."""
    from apps.api.services import runs as runs_service

    pinned = runs_service._PinnedSources(run_id=uuid4())
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])
    created = await _start(db_session, default_org.id, flow)
    pinned.objects = run_sources.source_objects(await _sources(db_session, created.run_id))
    pinned.run_id = created.run_id
    kept = dict(store)

    await runs_service._discard_pinned_sources(db_session, pinned)
    assert store == kept

    pinned.run_id = uuid4()
    await runs_service._discard_pinned_sources(db_session, pinned)
    assert store == {}


@pytest.mark.asyncio
async def test_a_cancelled_upload_leaves_no_archive_behind(
    db_session, default_org, remote, store, monkeypatch
):
    """The upload thread outlives the cancel: cleanup must wait for it."""
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def _slow_put(bucket, key, body, content_type=None, *, conn=None):
        started.set()
        release.wait(5)
        store[key] = body.read()
        finished.set()

    monkeypatch.setattr(s3_client, "put_object_stream", _slow_put)
    await _repository(db_session, default_org.id, remote)
    flow = await _flow(db_session, default_org.id, [{"kind": "git", "repository": "netops"}])

    task = asyncio.create_task(
        run_sources.resolve_run_sources(
            db_session, run_id=uuid4(), org_id=default_org.id, definition=flow.definition_json
        )
    )
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(finished.wait, 5)

    assert store == {}


def test_sources_are_read_from_config_and_params_once_each():
    definition = {
        "graph": {
            "nodes": [
                {"id": "a", "config": {"sources": [{"kind": "git", "repository": "r"}]}},
                {
                    "id": "b",
                    "params": {"sources": [{"kind": "git", "repository": "r", "path": "/"}]},
                },
                {
                    "id": "c",
                    "config": {"sources": [{"kind": "git", "repository": "r", "path": "x/"}]},
                },
            ]
        }
    }

    specs = run_sources.iter_git_source_specs(definition)

    assert specs == [
        run_sources.GitSourceSpec(repository="r", ref="", path=""),
        run_sources.GitSourceSpec(repository="r", ref="", path="x"),
    ]


# ── File-repository sources ───────────────────────────────────────────────────


@pytest.fixture
def file_store(store, monkeypatch):
    """The file repositories' store: the same dict, reached with a resolved connection."""
    from apps.api.services.storage import connections

    async def _connection(db, repo):
        return SimpleNamespace(repository=repo.name)

    monkeypatch.setattr(connections, "resolve_repository_connection", _connection)
    return store


async def _file_repository(db, org_id, name="images") -> FileRepository:
    repo = FileRepository(
        id=uuid4(),
        org_id=org_id,
        name=name,
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="files-bucket",
        prefix="files",
        is_default=False,
    )
    db.add(repo)
    await db.commit()
    return repo


async def _stored(db, store, repo, folder, filename, content: bytes) -> StoredFile:
    key = f"files/{uuid4().hex}/{filename}"
    store[key] = content
    stored = StoredFile(
        id=uuid4(),
        org_id=repo.org_id,
        file_repository_id=repo.id,
        type="file",
        filename=filename,
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        object_key=key,
        source="upload",
        folder_path=folder,
    )
    db.add(stored)
    await db.commit()
    return stored


async def _images(db, store, org_id) -> tuple[FileRepository, dict[str, StoredFile]]:
    """images: ios/a.bin, ios/17.9/b.bin, ios-old/c.bin (a folder with a longer name)."""
    repo = await _file_repository(db, org_id)
    files = {
        "a": await _stored(db, store, repo, "ios", "a.bin", b"aaa"),
        "b": await _stored(db, store, repo, "ios/17.9", "b.bin", b"bbbb"),
        "c": await _stored(db, store, repo, "ios-old", "c.bin", b"c"),
    }
    return repo, files


def _run_source_keys(store) -> set[str]:
    return {key for key in store if "/run-sources/" in key}


@pytest.mark.asyncio
async def test_a_copied_folder_is_pinned_file_by_file_and_archived(
    db_session, default_org, file_store, fake_temporal
):
    repo, files = await _images(db_session, file_store, default_org.id)
    flow = await _flow(
        db_session, default_org.id, [{"kind": "file", "repository": "images", "path": "/ios/"}]
    )

    created = await _start(db_session, default_org.id, flow)

    (source,) = await _sources(db_session, created.run_id)
    assert (source.kind, source.file_repository_id, source.path) == ("file", repo.id, "ios")
    assert (source.ref, source.resolved_ref, source.commit_sha) == ("", "", "")
    # Subfolders come along; a folder whose name only starts the same does not.
    assert [(f["path"], f["id"], f["sha256"]) for f in source.files] == [
        ("a.bin", str(files["a"].id), files["a"].sha256),
        ("17.9/b.bin", str(files["b"].id), files["b"].sha256),
    ]
    assert source.file_count == 2
    archive = file_store[source.object_key]
    assert _files(archive) == {"a.bin": "aaa", "17.9/b.bin": "bbbb"}
    assert source.sha256 == hashlib.sha256(archive).hexdigest()
    assert source.size_bytes == len(archive)


@pytest.mark.asyncio
async def test_a_linked_file_is_pinned_without_an_archive_or_an_object_store(
    db_session, default_org, file_store, fake_temporal, monkeypatch
):
    _, files = await _images(db_session, file_store, default_org.id)
    # Links are served from the file repository itself: no platform store needed.
    monkeypatch.setattr(get_settings(), "s3_access_key_id", None, raising=False)
    flow = await _flow(
        db_session,
        default_org.id,
        [{"kind": "file", "repository": "images", "path": "ios/17.9/b.bin", "delivery": "link"}],
    )

    created = await _start(db_session, default_org.id, flow)

    (source,) = await _sources(db_session, created.run_id)
    assert (source.object_key, source.sha256, source.size_bytes) == ("", "", 4)
    assert source.files == [
        {"id": str(files["b"].id), "path": "b.bin", "size_bytes": 4, "sha256": files["b"].sha256}
    ]
    assert _run_source_keys(file_store) == set()

    (listed,) = await list_run_sources_internal(run_id=created.run_id, db=db_session)
    assert listed.archived is False
    assert [(f.id, f.path) for f in listed.files] == [(files["b"].id, "b.bin")]
    with pytest.raises(HTTPException) as exc:
        await download_run_source_internal(
            run_id=created.run_id, source_id=listed.id, db=db_session
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_steps_that_copy_and_link_one_source_share_it(
    db_session, default_org, file_store, fake_temporal
):
    await _images(db_session, file_store, default_org.id)
    flow = await _flow(
        db_session,
        default_org.id,
        [{"kind": "file", "repository": "images", "path": "ios", "delivery": "link"}],
        [{"kind": "file", "repository": "images", "path": "ios"}],
    )

    created = await _start(db_session, default_org.id, flow)

    (source,) = await _sources(db_session, created.run_id)
    assert source.object_key in file_store
    assert source.file_count == 2


@pytest.mark.asyncio
async def test_a_git_and_a_file_repository_of_one_name_are_two_sources(
    db_session, default_org, remote, file_store, fake_temporal
):
    await _repository(db_session, default_org.id, remote)
    await _file_repository(db_session, default_org.id, name="netops")
    flow = await _flow(
        db_session,
        default_org.id,
        [{"kind": "git", "repository": "netops"}, {"kind": "file", "repository": "netops"}],
    )

    created = await _start(db_session, default_org.id, flow)

    assert sorted(s.kind for s in await _sources(db_session, created.run_id)) == ["file", "git"]


@pytest.mark.asyncio
async def test_an_empty_folder_the_repository_has_is_a_source_without_files(
    db_session, default_org, file_store, fake_temporal
):
    repo = await _file_repository(db_session, default_org.id)
    db_session.add(
        FileRepositoryFolder(
            id=uuid4(), org_id=repo.org_id, file_repository_id=repo.id, path="empty"
        )
    )
    await db_session.commit()
    flow = await _flow(
        db_session, default_org.id, [{"kind": "file", "repository": "images", "path": "empty"}]
    )

    created = await _start(db_session, default_org.id, flow)

    (source,) = await _sources(db_session, created.run_id)
    assert (source.file_count, source.files) == (0, [])
    assert _files(file_store[source.object_key]) == {}


@pytest.mark.asyncio
async def test_a_shared_organizations_repository_is_a_source_for_others(
    db_session, default_org, file_store, fake_temporal
):
    shared = Organization(id=uuid4(), slug="shared", name="Shared", is_active=True, is_shared=True)
    db_session.add(shared)
    await db_session.commit()
    _, files = await _images(db_session, file_store, shared.id)
    flow = await _flow(
        db_session, default_org.id, [{"kind": "file", "repository": "images", "path": "ios-old"}]
    )

    created = await _start(db_session, default_org.id, flow)

    (source,) = await _sources(db_session, created.run_id)
    assert [f["id"] for f in source.files] == [str(files["c"].id)]


@pytest.mark.parametrize(
    "source",
    [
        {"kind": "file", "repository": "nope"},
        {"kind": "file", "repository": "images", "path": "no/such/thing"},
        {"kind": "file", "repository": "images", "path": "../ios"},
        {"kind": "file", "repository": "images", "delivery": "push"},
        {"kind": "file", "repository": "images", "path": "{{ inputs.folder }}"},
        {"kind": "file"},
    ],
)
@pytest.mark.asyncio
async def test_a_file_source_the_run_cannot_pin_refuses_the_run(
    db_session, default_org, file_store, fake_temporal, source
):
    await _images(db_session, file_store, default_org.id)
    flow = await _flow(db_session, default_org.id, [source])

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 400
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 0
    assert _run_source_keys(file_store) == set()


@pytest.mark.parametrize(
    ("setting", "limit", "delivery"),
    [
        # Two files and seven bytes under ios.
        ("run_source_max_files", 1, "copy"),
        ("run_source_max_links", 1, "link"),
        ("run_source_max_bytes", 6, "copy"),
    ],
)
@pytest.mark.asyncio
async def test_a_file_source_over_a_limit_refuses_the_run(
    db_session, default_org, file_store, fake_temporal, monkeypatch, setting, limit, delivery
):
    monkeypatch.setattr(get_settings(), setting, limit, raising=False)
    await _images(db_session, file_store, default_org.id)
    flow = await _flow(
        db_session,
        default_org.id,
        [{"kind": "file", "repository": "images", "path": "ios", "delivery": delivery}],
    )

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 413
    assert setting.upper() in exc.value.detail


@pytest.mark.asyncio
async def test_a_folder_over_the_file_limit_is_not_loaded_whole(
    db_session, default_org, file_store, fake_temporal, monkeypatch
):
    monkeypatch.setattr(get_settings(), "run_source_max_files", 1, raising=False)
    repo, _ = await _images(db_session, file_store, default_org.id)
    for n in range(3):
        await _stored(db_session, file_store, repo, "ios", f"extra-{n}.bin", b"x")
    await db_session.flush()
    flow = await _flow(
        db_session, default_org.id, [{"kind": "file", "repository": "images", "path": "ios"}]
    )
    loaded: list[int] = []
    sync_session = db_session.sync_session

    def _count(state):
        if state.is_select and StoredFile in [
            d.get("entity") for d in state.statement.column_descriptions
        ]:
            loaded.append(state.statement._limit or 0)

    event.listen(sync_session, "do_orm_execute", _count)
    try:
        with pytest.raises(HTTPException) as exc:
            await _start(db_session, default_org.id, flow)
    finally:
        event.remove(sync_session, "do_orm_execute", _count)

    assert exc.value.status_code == 413
    assert "more than 1 files" in exc.value.detail
    # The folder query asks for one row past the limit, not all five.
    assert 2 in loaded


@pytest.mark.asyncio
async def test_the_size_limit_does_not_apply_to_files_taken_by_link(
    db_session, default_org, file_store, fake_temporal, monkeypatch
):
    monkeypatch.setattr(get_settings(), "run_source_max_bytes", 1, raising=False)
    await _images(db_session, file_store, default_org.id)
    flow = await _flow(
        db_session,
        default_org.id,
        [{"kind": "file", "repository": "images", "path": "ios", "delivery": "link"}],
    )

    created = await _start(db_session, default_org.id, flow)

    (source,) = await _sources(db_session, created.run_id)
    assert source.size_bytes == 7


@pytest.mark.asyncio
async def test_a_file_whose_bytes_do_not_match_its_record_refuses_the_run(
    db_session, default_org, remote, file_store, fake_temporal
):
    await _repository(db_session, default_org.id, remote)
    _, files = await _images(db_session, file_store, default_org.id)
    file_store[files["b"].object_key] = b"bbbX"  # the recorded size, other bytes
    flow = await _flow(
        db_session,
        default_org.id,
        # The Git archive is stored first; the failure must remove it too.
        [{"kind": "git", "repository": "netops"}],
        [{"kind": "file", "repository": "images", "path": "ios"}],
    )

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 502
    assert "SHA-256" in exc.value.detail
    assert _run_source_keys(file_store) == set()


@pytest.mark.asyncio
async def test_a_file_larger_than_its_record_is_not_read_past_its_size(
    db_session, default_org, file_store, fake_temporal, monkeypatch
):
    from apps.api.services import s3_client

    _, files = await _images(db_session, file_store, default_org.id)
    file_store[files["b"].object_key] = b"bbbb" + b"x" * 1000
    served: list[int] = []

    def _stream(bucket, key, conn=None):
        for i in range(0, len(file_store[key]), 2):
            served.append(2)
            yield file_store[key][i : i + 2]

    monkeypatch.setattr(s3_client, "stream_object", _stream)
    flow = await _flow(
        db_session, default_org.id, [{"kind": "file", "repository": "images", "path": "ios"}]
    )

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 502
    assert "larger than its recorded size" in exc.value.detail
    # a.bin (3 bytes) and b.bin up to one chunk past its 4 bytes, not the whole object.
    assert sum(served) <= 3 + 1 + 4 + 2
    assert _run_source_keys(file_store) == set()


@pytest.mark.asyncio
async def test_a_file_named_like_another_files_folder_refuses_the_run(
    db_session, default_org, file_store, fake_temporal
):
    repo, _ = await _images(db_session, file_store, default_org.id)
    # A file ios/17.9 beside the folder ios/17.9 that holds b.bin.
    await _stored(db_session, file_store, repo, "ios", "17.9", b"clash")
    flow = await _flow(
        db_session, default_org.id, [{"kind": "file", "repository": "images", "path": "ios"}]
    )

    with pytest.raises(HTTPException) as exc:
        await _start(db_session, default_org.id, flow)

    assert exc.value.status_code == 400
    assert "both a file and the folder" in exc.value.detail
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 0


@pytest.mark.asyncio
async def test_the_run_page_counts_a_file_sources_files_but_does_not_list_them(
    db_session, default_org, file_store, fake_temporal
):
    await _images(db_session, file_store, default_org.id)
    flow = await _flow(
        db_session, default_org.id, [{"kind": "file", "repository": "images", "path": "ios"}]
    )
    created = await _start(db_session, default_org.id, flow)

    (listed,) = await list_run_sources(run_id=created.run_id, org=DEFAULT_ORG_CTX, db=db_session)
    assert (listed.kind, listed.repository, listed.file_count, listed.files) == (
        "file",
        "images",
        2,
        [],
    )
    assert listed.archived is True


def test_file_sources_are_read_once_each_and_merge_their_deliveries():
    definition = {
        "graph": {
            "nodes": [
                {
                    "id": "a",
                    "config": {
                        "sources": [
                            {"kind": "file", "repository": "images", "path": "ios/"},
                            {"kind": "git", "repository": "images"},
                        ]
                    },
                },
                {
                    "id": "b",
                    "params": {
                        "sources": [
                            {
                                "kind": "file",
                                "repository": "images",
                                "path": "ios",
                                "delivery": "link",
                            }
                        ]
                    },
                },
            ]
        }
    }

    assert run_sources.iter_file_source_specs(definition) == [
        run_sources.FileSourceSpec(repository="images", path="ios", copy=True, link=True)
    ]
