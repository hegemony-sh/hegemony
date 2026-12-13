# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run sources: a run pins the Git sources its steps name, and the worker reads them.

Git is real (a local repository); the object store is a dict.
"""

from __future__ import annotations

import asyncio
import io
import subprocess
import tarfile
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi import HTTPException
from sqlalchemy import func, select

from apps.api.models import (
    FlowDefinition,
    FlowDefinitionVersion,
    GitRepository,
    Organization,
    Run,
    RunSource,
)
from apps.api.routers.internal import download_run_source_internal, list_run_sources_internal
from apps.api.routers.runs import list_run_sources
from apps.api.schemas import RunCreate
from apps.api.services import git_ops, run_sources, s3_client
from apps.api.services.runs import create_run_from_request
from packages.core.settings import get_settings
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


async def _flow(db, org_id, *node_sources: list[dict]) -> FlowDefinition:
    nodes = [{"id": "start", "type": "start"}]
    for i, sources in enumerate(node_sources):
        nodes.append(
            {"id": f"s{i}", "type": "step", "handler": "x.y", "config": {"sources": sources}}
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
