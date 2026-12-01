# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for Git pull sync service (Phase 2)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from apps.api.models import FlowDefinition, GitRepository
from packages.core.enums import SyncMode


@pytest.fixture
def git_repo(db_session):
    """Create a test git repository."""

    async def _make(**overrides):
        defaults = {
            "id": uuid4(),
            "name": "test-repo",
            "url": "git@github.com:org/repo.git",
            "branch": "main",
            "sync_stale_seconds": 300,
            "created_at": datetime.now(UTC),
        }
        defaults.update(overrides)
        repo = GitRepository(**defaults)
        db_session.add(repo)
        await db_session.flush()
        return repo

    return _make


@pytest.fixture
def linked_flow(db_session, git_repo):
    """Create a flow linked to a git repo."""

    async def _make(**overrides):
        repo = await git_repo()
        defaults = {
            "id": uuid4(),
            "name": "test-flow",
            "version": 1,
            "description": "A test flow",
            "definition_json": {"graph": {"nodes": [], "edges": []}},
            "committed_version": 1,
            "git_repo_id": repo.id,
            "git_path": "flows/test-flow",
            "git_branch": "main",
            "sync_mode": SyncMode.SYNCED,
            "auto_commit": True,
            "last_synced_sha": "abc123",
            "last_synced_at": datetime.now(UTC),
            "created_at": datetime.now(UTC),
        }
        defaults.update(overrides)
        flow = FlowDefinition(**defaults)
        db_session.add(flow)
        await db_session.flush()
        return flow, repo

    return _make


@pytest.mark.asyncio
async def test_sync_flow_up_to_date(db_session, linked_flow):
    """When remote SHA matches local, sync is skipped."""
    flow, repo = await linked_flow()

    mock_lock = AsyncMock()
    mock_entry = MagicMock()
    mock_entry.path = "/tmp/test"
    mock_entry.head_sha = flow.last_synced_sha  # Same SHA = up to date
    mock_entry.lock.return_value = mock_lock

    with (
        patch("apps.api.services.sync.flow_git.pull.get_cache") as mock_cache,
        patch(
            "apps.api.services.sync.flow_git.pull.resolve_auth_env", new_callable=AsyncMock
        ) as mock_auth,
        patch("apps.api.services.git_ops.fetch_and_reset", new_callable=AsyncMock) as mock_fetch,
        patch("apps.api.services.sync.flow_git.pull.read_flow_at_git_path") as mock_read,
    ):
        mock_auth.return_value = ({}, lambda: None)
        cache = AsyncMock()
        cache.get_or_create_workdir = AsyncMock(return_value=mock_entry)
        mock_cache.return_value = cache
        mock_fetch.return_value = flow.last_synced_sha  # Same SHA = up to date
        mock_read.return_value = (MagicMock(), [])

        from apps.api.services.sync.flow_git.pull import sync_flow_from_git

        result = await sync_flow_from_git(db_session, flow_id=flow.id)

    assert result["ok"] is True
    assert result["changed"] is False


@pytest.mark.asyncio
async def test_pull_keeps_local_tags_and_pin(db_session, linked_flow):
    """A pull brings the definition; the org's own grouping stays put.

    The repository has no say over how this organization arranges its own flow
    list, so a `flow.yaml` that omits `tags`/`pinned` must not clear them, and
    one that carries them must not overwrite them. `sync_flow_from_git` pins
    both to the live row before it validates, diffs and applies, and this is
    the test that keeps it that way.
    """
    flow, _repo = await linked_flow(tags={"team": "netops"}, pinned=True)

    mock_lock = AsyncMock()
    mock_entry = MagicMock()
    mock_entry.path = "/tmp/test"
    mock_entry.lock.return_value = mock_lock

    # A file whose definition differs (so the apply actually runs) and which
    # disagrees about both fields: one omitted, one set the other way.
    remote_bundle = MagicMock()
    remote_bundle.definition = {"graph": {"nodes": [{"id": "start"}], "edges": []}}
    remote_bundle.tags = None
    remote_bundle.pinned = False

    with (
        patch("apps.api.services.sync.flow_git.pull.get_cache") as mock_cache,
        patch(
            "apps.api.services.sync.flow_git.pull.resolve_auth_env", new_callable=AsyncMock
        ) as mock_auth,
        patch("apps.api.services.git_ops.fetch_and_reset", new_callable=AsyncMock) as mock_fetch,
        patch("apps.api.services.sync.flow_git.pull.read_flow_at_git_path") as mock_read,
    ):
        mock_auth.return_value = ({}, lambda: None)
        cache = AsyncMock()
        cache.get_or_create_workdir = AsyncMock(return_value=mock_entry)
        mock_cache.return_value = cache
        mock_fetch.return_value = "def456"
        mock_entry.head_sha = "def456"
        mock_read.return_value = (remote_bundle, [])

        from apps.api.services.sync.flow_git.pull import sync_flow_from_git

        result = await sync_flow_from_git(db_session, flow_id=flow.id)

    assert result["ok"] is True
    await db_session.refresh(flow)
    assert flow.pinned is True
    assert flow.tags == {"team": "netops"}


@pytest.mark.asyncio
async def test_sync_flow_not_linked_raises(db_session):
    """Syncing a flow without git linkage raises 400."""
    flow = FlowDefinition(
        id=uuid4(),
        name="unlinked-flow",
        version=1,
        definition_json={},
        created_at=datetime.now(UTC),
    )
    db_session.add(flow)
    await db_session.flush()

    from fastapi import HTTPException

    from apps.api.services.sync.flow_git.pull import sync_flow_from_git

    with pytest.raises(HTTPException) as exc:
        await sync_flow_from_git(db_session, flow_id=flow.id)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_ensure_flow_fresh_skips_unlinked():
    """ensure_flow_fresh_for_run is a no-op for unlinked flows."""
    flow = FlowDefinition(
        id=uuid4(),
        name="unlinked",
        version=1,
        definition_json={},
        created_at=datetime.now(UTC),
    )
    db = AsyncMock()

    from apps.api.services.sync.flow_git.pull import ensure_flow_fresh_for_run

    await ensure_flow_fresh_for_run(db, flow=flow, requested_by="user1")

    db.execute.assert_not_called()
    assert flow.git_repo_id is None
    assert flow.sync_mode is None


@pytest.mark.asyncio
async def test_sync_flow_records_an_audit_entry_even_when_skipped(db_session, linked_flow):
    """A pull that changed nothing is still recorded, with its outcome and SHAs."""
    flow, repo = await linked_flow()

    mock_lock = AsyncMock()
    mock_entry = MagicMock()
    mock_entry.path = "/tmp/test"
    mock_entry.head_sha = flow.last_synced_sha
    mock_entry.lock.return_value = mock_lock

    with (
        patch("apps.api.services.sync.flow_git.pull.get_cache") as mock_cache,
        patch(
            "apps.api.services.sync.flow_git.pull.resolve_auth_env", new_callable=AsyncMock
        ) as mock_auth,
        patch("apps.api.services.git_ops.fetch_and_reset", new_callable=AsyncMock) as mock_fetch,
        patch("apps.api.services.sync.flow_git.pull.read_flow_at_git_path") as mock_read,
    ):
        mock_auth.return_value = ({}, lambda: None)
        cache = AsyncMock()
        cache.get_or_create_workdir = AsyncMock(return_value=mock_entry)
        mock_cache.return_value = cache
        mock_fetch.return_value = flow.last_synced_sha
        mock_read.return_value = (MagicMock(), [])

        from apps.api.services.sync.flow_git.pull import sync_flow_from_git

        result = await sync_flow_from_git(db_session, flow_id=flow.id, requested_by="user1")

    assert result["changed"] is False

    from sqlalchemy import select

    from apps.api.models import AuditLog

    rows = (
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.event_type == "entity.git_pulled")
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.action == "sync"
    assert row.outcome == "success"
    assert row.resource_type == "flow"
    assert row.resource_id == str(flow.id)
    assert row.resource_name == flow.name
    assert row.org_id == flow.org_id
    assert row.actor_sub == "user1"
    details = row.details_json
    assert details["operation"] == "pull"
    assert details["status"] == "skipped"
    assert details["trigger_source"] == "manual"
    assert details["git_repo_id"] == str(repo.id)
    assert details["result_sha"] == flow.last_synced_sha
    assert details["history_id"] == str(result["history_id"])


def _graph(step: dict) -> dict:
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                step,
                {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "s", "type": "execution"},
                {"source": "s", "source_outcome": "success", "target": "end", "type": "execution"},
            ],
        }
    }


@pytest.mark.asyncio
async def test_pull_of_a_file_in_the_old_step_shape_is_not_a_change(db_session, linked_flow):
    """A `flow.yaml` still carrying `phase:`/`kind:` fields describes the live flow.

    The pull compares the file in the shape the platform exports — the
    importer's upgraded form — not as written. Otherwise every flow whose file
    predates step tags would report a definition change, and with auto-commit
    on, a new version, on every pull, although the hydrated file is identical
    to what is stored.
    """
    from apps.api.services.flow_serializer import deserialize_flow_definition

    step = {"id": "s", "type": "step", "name": "Check", "handler": "general.noop"}
    stored = deserialize_flow_definition(
        _graph({**step, "tags": {"phase": "PREPARE", "kind": "CHECK"}})
    )
    flow, _repo = await linked_flow(definition_json=stored, auto_commit=True, version=3)

    remote_bundle = MagicMock()
    remote_bundle.definition = _graph({**step, "phase": "PREPARE", "kind": "CHECK"})
    remote_bundle.tags = None
    remote_bundle.pinned = None

    mock_lock = AsyncMock()
    mock_entry = MagicMock()
    mock_entry.path = "/tmp/test"
    mock_entry.head_sha = "def456"
    mock_entry.lock.return_value = mock_lock

    with (
        patch("apps.api.services.sync.flow_git.pull.get_cache") as mock_cache,
        patch(
            "apps.api.services.sync.flow_git.pull.resolve_auth_env", new_callable=AsyncMock
        ) as mock_auth,
        patch("apps.api.services.git_ops.fetch_and_reset", new_callable=AsyncMock) as mock_fetch,
        patch("apps.api.services.sync.flow_git.pull.read_flow_at_git_path") as mock_read,
    ):
        mock_auth.return_value = ({}, lambda: None)
        cache = AsyncMock()
        cache.get_or_create_workdir = AsyncMock(return_value=mock_entry)
        mock_cache.return_value = cache
        mock_fetch.return_value = "def456"
        mock_read.return_value = (remote_bundle, [])

        from apps.api.services.sync.flow_git.pull import sync_flow_from_git

        result = await sync_flow_from_git(db_session, flow_id=flow.id)

    assert result["ok"] is True
    assert result["changed"] is False
    assert result["definition_changed"] is False
    assert result["auto_committed"] is False
    assert result["new_flow_version"] is None
    await db_session.refresh(flow)
    assert flow.version == 3
    assert flow.last_synced_sha == "def456"


def _container_step(**params: object) -> dict:
    return {
        "id": "s",
        "type": "step",
        "name": "Lab",
        "handler": "container.run",
        "params": {"image": "docker:cli", **params},
    }


async def _pull_definition(
    db_session, flow, remote_definition: dict, *, attachments: list | None = None, **kwargs
):
    """Run ``sync_flow_from_git`` with git replaced by ``remote_definition``."""
    remote_bundle = MagicMock()
    remote_bundle.definition = remote_definition
    remote_bundle.tags = None
    remote_bundle.pinned = None

    mock_entry = MagicMock()
    mock_entry.path = "/tmp/test"
    mock_entry.lock.return_value = AsyncMock()

    with (
        patch("apps.api.services.sync.flow_git.pull.get_cache") as mock_cache,
        patch(
            "apps.api.services.sync.flow_git.pull.resolve_auth_env", new_callable=AsyncMock
        ) as mock_auth,
        patch("apps.api.services.git_ops.fetch_and_reset", new_callable=AsyncMock) as mock_fetch,
        patch("apps.api.services.sync.flow_git.pull.read_flow_at_git_path") as mock_read,
        patch("apps.api.services.sync.flow_git.pull.record_git_sync_audit", new=AsyncMock()),
    ):
        mock_auth.return_value = ({}, lambda: None)
        cache = AsyncMock()
        cache.get_or_create_workdir = AsyncMock(return_value=mock_entry)
        mock_cache.return_value = cache
        mock_fetch.return_value = "def456"
        mock_read.return_value = (remote_bundle, attachments or [])

        from apps.api.services.sync.flow_git.pull import sync_flow_from_git

        return await sync_flow_from_git(db_session, flow_id=flow.id, **kwargs)


@pytest.mark.asyncio
async def test_pull_refuses_to_add_host_access_options(db_session, linked_flow):
    """An operator's pull cannot land what only an admin may save."""
    from fastapi import HTTPException
    from sqlalchemy import select

    from apps.api.models import GitSyncHistory
    from apps.api.services.flow_serializer import deserialize_flow_definition

    stored = deserialize_flow_definition(_graph(_container_step()))
    flow, _repo = await linked_flow(definition_json=stored)

    with pytest.raises(HTTPException) as raised:
        await _pull_definition(
            db_session, flow, _graph(_container_step(privileged=True, attach_docker_socket=True))
        )

    assert raised.value.status_code == 502
    assert "restricted to admins" in str(raised.value.detail)
    history = (
        await db_session.execute(select(GitSyncHistory).where(GitSyncHistory.flow_id == flow.id))
    ).scalar_one()
    assert history.status == "failed"
    assert "Lab: attach_docker_socket, privileged" in (history.error_message or "")
    await db_session.refresh(flow)
    assert flow.last_synced_sha == "abc123"
    params = flow.definition_json["graph"]["nodes"][1]["params"]
    assert "privileged" not in params


@pytest.mark.asyncio
async def test_pull_refuses_host_access_options_inherited_from_flow_defaults(
    db_session, linked_flow
):
    """``flow_defaults`` expands onto every node on import, so it is checked too."""
    from fastapi import HTTPException
    from sqlalchemy import select

    from apps.api.models import GitSyncHistory
    from apps.api.services.flow_serializer import deserialize_flow_definition

    stored = deserialize_flow_definition(_graph(_container_step()))
    flow, _repo = await linked_flow(definition_json=stored)
    # The step takes all of its params from the defaults.
    step = _container_step()
    del step["params"]
    remote = _graph(step)
    remote["flow_defaults"] = {"node": {"params": {"image": "docker:cli", "privileged": True}}}

    with pytest.raises(HTTPException) as raised:
        await _pull_definition(db_session, flow, remote)

    assert "restricted to admins" in str(raised.value.detail)
    history = (
        await db_session.execute(select(GitSyncHistory).where(GitSyncHistory.flow_id == flow.id))
    ).scalar_one()
    assert "Lab: privileged" in (history.error_message or "")
    await db_session.refresh(flow)
    assert "privileged" not in flow.definition_json["graph"]["nodes"][1]["params"]


@pytest.mark.asyncio
async def test_pull_keeps_host_access_options_the_flow_already_holds(db_session, linked_flow):
    from apps.api.services.flow_serializer import deserialize_flow_definition

    stored = deserialize_flow_definition(_graph(_container_step(attach_docker_socket=True)))
    flow, _repo = await linked_flow(definition_json=stored)

    result = await _pull_definition(
        db_session, flow, _graph(_container_step(attach_docker_socket=True))
    )

    assert result["ok"] is True
    await db_session.refresh(flow)
    assert flow.last_synced_sha == "def456"


@pytest.mark.asyncio
async def test_an_admin_pull_may_add_host_access_options(db_session, linked_flow):
    from apps.api.services.flow_serializer import deserialize_flow_definition

    stored = deserialize_flow_definition(_graph(_container_step()))
    flow, _repo = await linked_flow(definition_json=stored)

    result = await _pull_definition(
        db_session, flow, _graph(_container_step(privileged=True)), allow_host_access=True
    )

    assert result["ok"] is True
    assert result["definition_changed"] is True
    await db_session.refresh(flow)
    assert flow.definition_json["graph"]["nodes"][1]["params"]["privileged"] is True


def _node_name(flow, node_id: str) -> str:
    return next(n for n in flow.definition_json["graph"]["nodes"] if n["id"] == node_id)["name"]


@pytest.mark.asyncio
async def test_a_refused_attachment_leaves_the_definition_as_it_was(db_session, linked_flow):
    """The attachment check runs before the pull writes the definition."""
    from types import SimpleNamespace

    from fastapi import HTTPException
    from sqlalchemy import select

    from apps.api.models import FlowAttachment, GitSyncHistory
    from apps.api.services.flow_serializer import deserialize_flow_definition

    stored = deserialize_flow_definition(_graph(_container_step(privileged=True)))
    flow, _repo = await linked_flow(definition_json=stored)
    remote = _graph(_container_step(privileged=True))
    remote["graph"]["nodes"][2]["name"] = "Finish"
    added = [SimpleNamespace(filename="setup.sh", content="echo changed")]

    with pytest.raises(HTTPException) as raised:
        await _pull_definition(db_session, flow, remote, attachments=added)

    assert "setup.sh" in str(raised.value.detail)
    history = (
        await db_session.execute(select(GitSyncHistory).where(GitSyncHistory.flow_id == flow.id))
    ).scalar_one()
    assert history.status == "failed"
    await db_session.refresh(flow)
    assert _node_name(flow, "end") == "End"
    assert flow.last_synced_sha == "abc123"
    attachments = await db_session.execute(
        select(FlowAttachment).where(FlowAttachment.flow_id == flow.id)
    )
    assert attachments.first() is None

    result = await _pull_definition(
        db_session, flow, remote, attachments=added, allow_host_access=True
    )

    assert result["ok"] is True
    await db_session.refresh(flow)
    assert _node_name(flow, "end") == "Finish"


@pytest.mark.asyncio
async def test_pull_does_not_auto_commit_an_unpublished_mounted_attachment(db_session, linked_flow):
    """A draft attachment change made in Hegemony is left for an admin to commit."""
    import hashlib

    from sqlalchemy import select

    from apps.api.models import FlowAttachment, GitSyncHistory
    from apps.api.services.flow_serializer import deserialize_flow_definition

    stored = deserialize_flow_definition(_graph(_container_step(privileged=True)))
    flow, _repo = await linked_flow(definition_json=stored, auto_commit=True)
    db_session.add(
        FlowAttachment(
            id=uuid4(),
            flow_id=flow.id,
            filename="local.sh",
            content="echo draft",
            content_hash=hashlib.sha256(b"echo draft").hexdigest(),
            size_bytes=10,
        )
    )
    await db_session.flush()
    remote = _graph(_container_step(privileged=True))
    remote["graph"]["nodes"][2]["name"] = "Finish"

    result = await _pull_definition(db_session, flow, remote)

    assert result["ok"] is True
    assert result["definition_changed"] is True
    assert result["auto_committed"] is False
    history = (
        await db_session.execute(select(GitSyncHistory).where(GitSyncHistory.flow_id == flow.id))
    ).scalar_one()
    assert "local.sh" in " ".join(history.changes_json["auto_commit_needs_admin"])

    admin = await _pull_definition(db_session, flow, remote, allow_host_access=True)
    assert admin["ok"] is True


async def _dirty_flow(db_session, linked_flow):
    """A linked flow edited locally after its last sync, and a remote that differs."""
    from datetime import timedelta

    from apps.api.services.flow_serializer import deserialize_flow_definition

    synced_at = datetime.now(UTC) - timedelta(hours=1)
    stored = deserialize_flow_definition(_graph(_container_step()))
    flow, _repo = await linked_flow(
        definition_json=stored,
        last_synced_at=synced_at,
        draft_updated_at=synced_at + timedelta(minutes=5),
    )
    remote = _graph(_container_step())
    remote["graph"]["nodes"][2]["name"] = "Finish"
    return flow, remote


async def _pull_history(db_session, flow):
    from sqlalchemy import select

    from apps.api.models import GitSyncHistory

    return (
        await db_session.execute(select(GitSyncHistory).where(GitSyncHistory.flow_id == flow.id))
    ).scalar_one()


@pytest.mark.asyncio
async def test_pull_rejects_a_dirty_draft_and_keeps_it(db_session, linked_flow):
    """The default policy refuses to overwrite local edits made since the last sync."""
    from fastapi import HTTPException

    flow, remote = await _dirty_flow(db_session, linked_flow)

    with pytest.raises(HTTPException) as raised:
        await _pull_definition(db_session, flow, remote, conflict_policy="reject_dirty")

    assert raised.value.status_code == 409
    detail = raised.value.detail
    assert isinstance(detail, dict)
    assert detail["conflict_policy"] == "reject_dirty"
    assert detail["remote_head_sha"] == "def456"
    history = await _pull_history(db_session, flow)
    assert history.status == "conflict"
    assert "Dirty draft" in (history.error_message or "")
    await db_session.refresh(flow)
    assert _node_name(flow, "end") == "End"
    assert flow.last_synced_sha == "abc123"


@pytest.mark.asyncio
async def test_pull_skips_a_dirty_draft_and_keeps_it(db_session, linked_flow):
    """The skip policy leaves the flow alone and reports why, without failing."""
    flow, remote = await _dirty_flow(db_session, linked_flow)

    result = await _pull_definition(db_session, flow, remote, conflict_policy="skip")

    assert result["ok"] is True
    assert result["changed"] is False
    assert result["definition_changed"] is False
    history = await _pull_history(db_session, flow)
    assert history.status == "skipped"
    assert history.changes_json["skip_reason"] == "dirty_draft"
    await db_session.refresh(flow)
    assert _node_name(flow, "end") == "End"
    assert flow.last_synced_sha == "abc123"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dirty", "kwargs"),
    [
        (False, {"conflict_policy": "reject_dirty"}),
        (False, {"conflict_policy": "skip"}),
        (True, {"conflict_policy": "skip", "force": True}),
    ],
    ids=["clean-reject-dirty", "clean-skip", "dirty-force"],
)
async def test_pull_applies_when_the_draft_is_clean_or_forced(
    db_session, linked_flow, dirty, kwargs
):
    """The conflict guards only hold back a dirty draft, and force overrides them."""
    flow, remote = await _dirty_flow(db_session, linked_flow)
    if not dirty:
        flow.draft_updated_at = flow.last_synced_at
        await db_session.flush()

    result = await _pull_definition(db_session, flow, remote, **kwargs)

    assert result["ok"] is True
    assert result["definition_changed"] is True
    await db_session.refresh(flow)
    assert _node_name(flow, "end") == "Finish"
    assert flow.last_synced_sha == "def456"
