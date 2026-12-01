# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from uuid import uuid4

import pytest
from fastapi import HTTPException

from apps.api.auth.principal import Principal
from apps.api.models import GitRepository
from apps.api.routers import git_repositories
from apps.api.routers.git_repositories import (
    create_git_repository,
    delete_git_repository,
    get_git_file,
    get_git_repository,
    get_git_tree,
    list_git_repositories,
    update_git_repository,
)
from apps.api.schemas import GitRepositoryCreate, GitRepositoryUpdate
from apps.api.services.sync.transport.git import CacheEntry


@pytest.fixture
def mock_principal() -> Principal:
    """Create a mock principal for router-level repository tests."""

    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["operator", "viewer"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest.mark.asyncio
async def test_crud_repo_happy_path(db_session, mock_principal):
    # create
    req = GitRepositoryCreate(name="abc", url="git@github.com:org/x.git", branch="main")
    created = await create_git_repository(req, principal=mock_principal, db=db_session)
    assert created.name == "abc"

    # list
    listed = await list_git_repositories(db=db_session)
    assert any(r.name == "abc" for r in listed)

    # get
    got = await get_git_repository(created.id, db=db_session)
    assert got.id == created.id

    # update
    up = await update_git_repository(
        created.id,
        request=GitRepositoryUpdate(name="xyz"),
        principal=mock_principal,
        db=db_session,
    )
    assert up.name == "xyz"

    # delete
    await delete_git_repository(created.id, principal=mock_principal, db=db_session)
    with pytest.raises(HTTPException) as excinfo:
        await get_git_repository(created.id, db=db_session)
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_read_round_trips_allow_insecure_url(db_session, mock_principal):
    """The read path must surface the stored opt-in (regression: _git_repo_to_read
    once omitted it, so every response defaulted to false and the edit form
    always showed 'Block')."""
    created = await create_git_repository(
        GitRepositoryCreate(
            name="insecure-read",
            url="http://host.docker.internal:3000/x.git",
            allow_insecure_url=True,
        ),
        principal=mock_principal,
        db=db_session,
    )
    assert created.allow_insecure_url is True
    got = await get_git_repository(created.id, db=db_session)
    assert got.allow_insecure_url is True
    listed = await list_git_repositories(db=db_session)
    assert next(r for r in listed if r.id == created.id).allow_insecure_url is True


@pytest.mark.asyncio
async def test_update_rejects_null_allow_insecure_url(db_session, mock_principal):
    """An explicit null for the NOT NULL flag is a 400, not a commit-time crash."""
    created = await create_git_repository(
        GitRepositoryCreate(name="nullflag", url="git@github.com:org/x.git"),
        principal=mock_principal,
        db=db_session,
    )
    with pytest.raises(HTTPException) as excinfo:
        await update_git_repository(
            created.id,
            request=GitRepositoryUpdate(allow_insecure_url=None, name="nullflag2"),
            principal=mock_principal,
            db=db_session,
        )
    # name is set but the null flag must be caught first
    assert excinfo.value.status_code == 400
    assert "allow_insecure_url" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_create_duplicate_name_raises(db_session, mock_principal):
    # create first
    repo = GitRepository(id=uuid4(), name="dup", url="git@github.com:org/x.git", branch="main")
    db_session.add(repo)
    await db_session.commit()

    # attempt to create duplicate
    req = GitRepositoryCreate(name="dup", url="git@github.com:org/x.git", branch="main")
    with pytest.raises(HTTPException) as excinfo:
        await create_git_repository(req, principal=mock_principal, db=db_session)
    assert excinfo.value.status_code == 409


@pytest.mark.asyncio
async def test_file_read_refuses_an_empty_path(db_session, mock_principal, monkeypatch):
    """``?path=`` is a client mistake: 400 before the clone, not a git failure as 502."""
    created = await create_git_repository(
        GitRepositoryCreate(name="empty-path", url="git@github.com:org/x.git"),
        principal=mock_principal,
        db=db_session,
    )

    def no_clone():
        raise AssertionError("an empty path must not reach the clone cache")

    monkeypatch.setattr(git_repositories, "get_cache", no_clone)

    with pytest.raises(HTTPException) as raised:
        await git_repositories.get_git_file(created.id, path="", branch=None, db=db_session)

    assert raised.value.status_code == 400
    assert raised.value.detail == "path is required"


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [False, True])
async def test_tree_passes_refresh_to_the_clone_cache(
    db_session, mock_principal, monkeypatch, tmp_path, refresh
):
    """Browse's Refresh reaches the cache, so the listing can be fetched fresh."""
    created = await create_git_repository(
        GitRepositoryCreate(name="browse", url="git@github.com:org/x.git"),
        principal=mock_principal,
        db=db_session,
    )
    seen: dict[str, object] = {}

    class _FakeCache:
        async def get_or_create_workdir(self, repo_id, url, branch, **kwargs):
            seen["refresh"] = kwargs.get("refresh", False)
            # The index can lag the worktree; the response must not report it.
            return CacheEntry(path=tmp_path, head_sha="stale-index-sha")

    async def fake_auth(repo, db):
        return {}, lambda: None

    async def fake_head_sha(workdir):
        return "abc123"

    async def fake_list_tree(workdir, path, *, rev):
        seen["rev"] = rev
        return [{"name": "backup.cfg", "path": "backup.cfg", "type": "file", "size_bytes": 3}]

    monkeypatch.setattr(git_repositories, "get_cache", lambda: _FakeCache())
    monkeypatch.setattr(git_repositories, "resolve_auth_env", fake_auth)
    monkeypatch.setattr(git_repositories, "get_head_sha", fake_head_sha)
    monkeypatch.setattr(git_repositories, "git_list_tree", fake_list_tree)

    tree = await get_git_tree(created.id, path="", branch=None, refresh=refresh, db=db_session)

    assert seen["refresh"] is refresh
    # Listed at the commit it reports, not at whatever HEAD is by then.
    assert seen["rev"] == "abc123"
    assert tree.head_sha == "abc123"
    assert [e.name for e in tree.entries] == ["backup.cfg"]


async def _browse_repo(db_session, mock_principal, monkeypatch, tmp_path) -> tuple[object, dict]:
    """A repository whose clone and reader are faked; ``seen`` records what reached them."""
    created = await create_git_repository(
        GitRepositoryCreate(name="paths", url="git@github.com:org/x.git"),
        principal=mock_principal,
        db=db_session,
    )
    seen: dict[str, object] = {}

    class _FakeCache:
        async def get_or_create_workdir(self, repo_id, url, branch, **kwargs):
            seen["cloned"] = True
            return CacheEntry(path=tmp_path, head_sha="abc123")

    async def fake_auth(repo, db):
        return {}, lambda: None

    async def fake_head_sha(workdir):
        return "abc123"

    async def fake_read(workdir, path, *, rev):
        seen["read"] = path
        return {"content": "x", "encoding": "utf-8", "size_bytes": 1, "is_binary": False}

    monkeypatch.setattr(git_repositories, "get_cache", lambda: _FakeCache())
    monkeypatch.setattr(git_repositories, "resolve_auth_env", fake_auth)
    monkeypatch.setattr(git_repositories, "get_head_sha", fake_head_sha)
    monkeypatch.setattr(git_repositories, "git_read_file_content", fake_read)
    return created.id, seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "reason"),
    [
        (None, "path is required"),
        ("flows/a\x00b.yaml", "null bytes"),
        ("flows\\a.yaml", "backslashes"),
        ("/etc/passwd", "leading slash"),
        ("../outside.yaml", "path traversal"),
        ("flows/../../outside.yaml", "path traversal"),
        ("a/" * 512 + "b", "too long"),
    ],
    ids=["missing", "null-byte", "backslash", "leading-slash", "dotdot", "nested-dotdot", "1025"],
)
async def test_file_read_refuses_unsafe_paths_before_touching_the_clone(
    db_session, mock_principal, monkeypatch, tmp_path, path, reason
):
    """A path that could escape the repository, or confuse git, never reaches it."""
    repo_id, seen = await _browse_repo(db_session, mock_principal, monkeypatch, tmp_path)

    with pytest.raises(HTTPException) as raised:
        await get_git_file(repo_id, path=path, branch=None, db=db_session)

    assert raised.value.status_code == 400
    assert reason in str(raised.value.detail)
    assert seen == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["flows/core/flow.yaml", "flows/..hidden/a..b.yaml", "a/" * 511 + "bc"],
    ids=["nested", "dots-in-names", "1024"],
)
async def test_file_read_passes_a_safe_path_through_unchanged(
    db_session, mock_principal, monkeypatch, tmp_path, path
):
    """Dots inside a name are not traversal, and 1024 characters is still allowed."""
    repo_id, seen = await _browse_repo(db_session, mock_principal, monkeypatch, tmp_path)

    result = await get_git_file(repo_id, path=path, branch=None, db=db_session)

    assert seen["read"] == path
    assert result.path == path
