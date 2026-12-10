# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the typed git transport classifier in `services.sync.transport.git`.

Pins the contract that:
- `is_push_conflict()` returns True for representative non-fast-forward / push-rejected
  stderr fragments and False for unrelated git errors.
- `_raise_typed_git_error()` re-raises matching errors as `GitPushConflictError`
  (a subclass of `GitTransportError` / `ConfigExchangeError`) and leaves
  non-matching errors untouched.
- `GitCache._entry_dir()` keeps a caller-supplied branch inside the cache root,
  so the `shutil.rmtree` in `get_or_create_workdir` cannot be aimed elsewhere.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from apps.api.services import git_ops
from apps.api.services.git_ops import GitOperationError
from apps.api.services.sync._shared.errors import (
    ConfigExchangeError,
    GitPushConflictError,
    GitTransportError,
)
from apps.api.services.sync.transport import git as git_transport
from apps.api.services.sync.transport.git import (
    CACHE_TTL,
    GitCache,
    _raise_typed_git_error,
    is_push_conflict,
)


@pytest.mark.parametrize(
    "message",
    [
        "rejected non-fast-forward; fetch first",
        "Updates were rejected because the tip of your current branch is behind",
        "non fast forward",
        "failed to push some refs to 'https://example.invalid/repo.git'",
        "hint: Updates were rejected because a pushed branch tip is behind its remote (fetch-first)",
    ],
)
def test_is_push_conflict_matches_known_patterns(message: str) -> None:
    assert is_push_conflict(GitOperationError(message)) is True


@pytest.mark.parametrize(
    "message",
    [
        "Authentication failed for 'https://example.invalid/repo.git'",
        "Could not resolve host: example.invalid",
        "fatal: repository not found",
        "permission denied (publickey)",
        "",
    ],
)
def test_is_push_conflict_ignores_unrelated_errors(message: str) -> None:
    assert is_push_conflict(GitOperationError(message)) is False


def test_raise_typed_git_error_maps_push_conflict() -> None:
    original = GitOperationError("rejected non-fast-forward; fetch first")
    with pytest.raises(GitPushConflictError) as excinfo:
        _raise_typed_git_error(original)
    assert excinfo.value.__cause__ is original
    # Inheritance chain: GitPushConflictError -> GitTransportError -> ConfigExchangeError.
    assert isinstance(excinfo.value, GitTransportError)
    assert isinstance(excinfo.value, ConfigExchangeError)


def test_raise_typed_git_error_passes_through_unrelated_error() -> None:
    original = GitOperationError("Could not resolve host: example.invalid")
    with pytest.raises(GitOperationError) as excinfo:
        _raise_typed_git_error(original)
    # Same instance, not wrapped.
    assert excinfo.value is original
    assert not isinstance(excinfo.value, GitPushConflictError)


def test_push_conflict_error_is_an_exception_with_message() -> None:
    err = GitPushConflictError("remote rejected: fetch first")
    assert str(err) == "remote rejected: fetch first"
    assert isinstance(err, Exception)


@pytest.mark.asyncio
async def test_write_files_and_push_rejects_write_delete_overlap(tmp_path) -> None:
    with pytest.raises(GitOperationError, match="same.txt"):
        await git_ops.write_files_and_push(
            tmp_path,
            {"same.txt": b"updated"},
            "message",
            "main",
            delete_paths=["same.txt"],
        )

    assert not (tmp_path / "same.txt").exists()


@pytest.mark.asyncio
async def test_write_files_and_push_uses_literal_pathspecs(monkeypatch, tmp_path) -> None:
    calls: list[list[str]] = []

    async def _fake_run_git(args, *, cwd, env=None, timeout=None):
        calls.append(args)
        if args[0] == "commit":
            raise GitOperationError("nothing to commit")
        if args[0] == "rev-parse":
            return "literal-sha\n"
        return ""

    monkeypatch.setattr(git_ops, "_run_git", _fake_run_git)

    result = await git_ops.write_files_and_push(
        tmp_path,
        {":(top,glob)*.yaml": b"content"},
        "message",
        "main",
    )

    assert result == "literal-sha"
    add_call = next(call for call in calls if call[0] == "add")
    assert add_call == ["add", "--", ":(literal):(top,glob)*.yaml"]


# ── Cache path containment ───────────────────────────────────────────────────
#
# `branch` arrives straight from `?branch=` on GET /git-repositories/{id}/tree
# (viewer-level), and the directory it names is both written to and, on a
# re-clone, `shutil.rmtree`'d. These pin that a branch can only ever name a
# directory inside the cache root.


@pytest.fixture
def cache(tmp_path):
    """A `GitCache` rooted at a scratch directory, built without touching disk state."""
    instance = GitCache.__new__(GitCache)
    instance.cache_dir = tmp_path / "cache"
    instance.cache_dir.mkdir(parents=True)
    return instance


REPO_ID = "aaaaaaaa-0000-0000-0000-000000000001"


@pytest.mark.parametrize(
    "branch",
    ["main", "feature/JIRA-123", "release/v1.2.3", "user.name/fix", "feature/\u00fcrlaub"],
)
def test_entry_dir_accepts_valid_branch_names(cache, branch):
    """A branch git itself accepts still resolves, including nested and non-ASCII names."""
    resolved = cache._entry_dir(REPO_ID, branch)

    assert resolved.parent.name == REPO_ID
    assert resolved.relative_to(cache.cache_dir.resolve()).parts[1] == cache._entry_name(branch)


@pytest.mark.parametrize(
    "branch",
    [
        "../../etc",
        "/etc/passwd",
        "a/../../../tmp/x",
        "..",
        "",
        "x\x00y",
        "-foo",
        "--upload-pack=x",
        "a*b",
        "a?b",
        "a~b",
        "a^b",
        "a:b",
        "a b",
        "a\tb",
        "a\nb",
        "a\x01b",
        "a\x7fb",
    ],
)
def test_entry_dir_rejects_traversal_and_argv_tricks(cache, branch):
    """Traversal, absolute paths and names git would refuse are all turned away."""
    with pytest.raises(GitOperationError):
        cache._entry_dir(REPO_ID, branch)


def test_entry_dir_rejects_symlink_into_another_cache_entry(cache):
    """A symlink planted by cloned content cannot redirect one repo onto another.

    Cloned trees can carry symlinks, and a purely lexical check would accept
    this path: it has no `..` and still resolves inside the cache root.
    """
    other = "bbbbbbbb-0000-0000-0000-000000000002"
    victim = cache.cache_dir / other / cache._entry_name("main")
    victim.mkdir(parents=True)
    (cache.cache_dir / REPO_ID).mkdir(parents=True)
    (cache.cache_dir / REPO_ID / cache._entry_name("main")).symlink_to(victim)

    with pytest.raises(GitOperationError):
        cache._entry_dir(REPO_ID, "main")


def test_entry_dir_is_stable_across_equivalent_spellings(cache):
    """Spellings of one branch share a directory, so they share one index key."""
    resolved = {cache._entry_dir(REPO_ID, v) for v in ("main", "main/", "main//")}

    assert len(resolved) == 1


def test_entry_dir_checks_containment_itself(cache, tmp_path, monkeypatch):
    """The entry path is checked against the root again after `safe_join`."""
    monkeypatch.setattr(git_transport, "safe_join", lambda root, rel: tmp_path / "elsewhere")

    with pytest.raises(GitOperationError):
        cache._entry_dir(REPO_ID, "main")


@pytest.mark.asyncio
async def test_traversing_branch_cannot_delete_outside_the_cache(cache, tmp_path):
    """The sink that matters: a traversing branch must not reach `shutil.rmtree`."""
    sentinel = tmp_path / "sentinel"
    sentinel.mkdir()
    (sentinel / "keep.txt").write_text("do not delete")

    with pytest.raises(GitOperationError):
        await cache.get_or_create_workdir(
            REPO_ID,
            "https://example.invalid/repo.git",
            f"../../{sentinel.name}",
        )

    assert (sentinel / "keep.txt").exists()


def test_entry_dir_rejects_a_symlinked_ancestor(cache):
    """A symlinked *parent* must be refused, not just a symlinked leaf.

    `a/link/main` resolves through the link to another entry and still lands
    inside the cache root, so the containment check alone would accept it.
    """
    other = "bbbbbbbb-0000-0000-0000-000000000002"
    (cache.cache_dir / other).mkdir(parents=True)
    cache.cache_dir.mkdir(parents=True, exist_ok=True)
    (cache.cache_dir / REPO_ID).symlink_to(cache.cache_dir / other)

    with pytest.raises(GitOperationError):
        cache._entry_dir(REPO_ID, "main")


@pytest.mark.parametrize(
    ("given", "expected"),
    [("main", "main"), ("main/", "main"), ("feature//x", "feature/x"), ("./main", "main")],
)
def test_canonical_branch_is_the_spelling_used_for_the_git_ref(given, expected):
    """One spelling for the directory, the index key and `--branch`.

    Without this, `main/` names the tree at `main` but is handed to
    `git clone --branch` verbatim, which git then refuses.
    """
    assert GitCache._canonical_branch(given) == expected


def test_a_nested_branch_cannot_land_inside_another_branches_worktree(cache):
    """`feature/x` must not resolve into the worktree cached for `feature`.

    Under a hierarchical layout it did, so refreshing `feature/x` found no
    `.git` there, `rmtree`'d the directory out of the `feature` checkout, and
    left `feature` serving a half-deleted tree for the rest of its TTL.
    """
    feature = cache._entry_dir(REPO_ID, "feature")
    feature.mkdir(parents=True)
    (feature / ".git").mkdir()
    (feature / "x").mkdir()
    (feature / "x" / "src.py").write_text("content")

    nested = cache._entry_dir(REPO_ID, "feature/x")

    assert nested != feature / "x"
    assert not nested.is_relative_to(feature)
    assert (feature / "x" / "src.py").exists()


@pytest.mark.parametrize(
    "branch", ["main", "feature/x", "feature%2Fx", "feature", "a/b/c", "rel-1.2", "x" * 300]
)
def test_entry_name_is_one_component_and_injective(cache, branch):
    """Distinct branches never share a directory, and none can nest."""
    name = cache._entry_name(cache._canonical_branch(branch))

    assert "/" not in name
    assert len(name.encode()) <= 255
    others = {
        cache._entry_name(cache._canonical_branch(b))
        for b in ["main", "feature/x", "feature%2Fx", "feature", "a/b/c", "rel-1.2", "x" * 300]
        if b != branch
    }
    assert name not in others


# ── Guard bypasses found by adversarial review ───────────────────────────────
#
# The first version of this guard validated the raw string and then normalized
# it. `normalize_relative_path` opens with `str.strip()`, which removes Unicode
# whitespace, so the value that came back was not the value that was checked.


@pytest.mark.parametrize(
    "branch",
    ["main\u00a0", "\u00a0main", "main\u2028", "main\u3000", "main\u205f", "main\u00a0/"],
)
def test_unicode_whitespace_cannot_alias_another_branch(cache, branch):
    """`main\xa0` is a distinct ref to git and must not share `main`'s directory.

    Stripping it instead of rejecting it collapsed two branches onto one cache
    entry and one index key, so refreshing either `rmtree`'d the other's
    worktree and served it the wrong tree for the rest of the TTL.
    """
    with pytest.raises(GitOperationError):
        cache._entry_dir(REPO_ID, branch)


@pytest.mark.parametrize(
    "branch",
    [
        # Hidden behind Unicode whitespace, which `str.strip()` removes.
        "\u00a0-x",
        "\u3000--upload-pack=/tmp/x",
        "\u00a0-foo",
        # Hidden behind a "./" or empty segment, which normalization drops.
        "./-x",
        "./--upload-pack=/tmp/x",
        ".//-foo",
        "./-x/y",
        "./a/../-x",
    ],
)
def test_leading_dash_cannot_be_smuggled_past_the_check(cache, branch):
    """A leading dash must not survive normalization, however it is hidden.

    Both mechanisms rewrite the string after a naive check would have cleared
    it: `str.strip()` removes Unicode whitespace, and `normalize_relative_path`
    drops `./` and empty segments. Either way `"-x"` reaches the positional
    argv of `git fetch`. The guard therefore validates the value it returns,
    not the value it was handed.
    """
    with pytest.raises(GitOperationError):
        cache._entry_dir(REPO_ID, branch)


@pytest.mark.parametrize("branch", ["a/-x", "feature/-topic"])
def test_a_dash_inside_a_path_component_is_still_allowed(cache, branch):
    """Only the whole ref may not lead with a dash -- `git check-ref-format
    --branch` accepts `a/-x`, so rejecting it would lose a usable branch."""
    assert cache._entry_dir(REPO_ID, branch)


@pytest.mark.parametrize("branch", ["release.lock", "a/b.lock", "x.lock"])
def test_lock_suffixed_branch_cannot_alias_another_branches_lock_file(cache, branch):
    """`CacheEntry.lock()` appends `.lock` to the entry directory name.

    So the entry directory for branch `x.lock` is byte for byte the lock file
    of branch `x`. git refuses a `.lock` ref component too, so nothing usable
    is lost by refusing it here.
    """
    with pytest.raises(GitOperationError):
        cache._entry_dir(REPO_ID, branch)


def test_a_lock_suffixed_branch_does_not_collide_with_a_real_entry(cache):
    """The collision this closes, stated as an identity rather than a rejection."""
    release = cache._entry_dir(REPO_ID, "release")
    lock_file = release.with_suffix(release.suffix + ".lock")

    with pytest.raises(GitOperationError):
        assert cache._entry_dir(REPO_ID, "release.lock") != lock_file


@pytest.mark.parametrize("branch", ["main", "feature/JIRA-123", "a.lockfile", "user.name/fix"])
def test_canonical_branch_is_a_fixpoint(branch):
    """Normalizing twice must equal normalizing once.

    Otherwise the directory gets one spelling and `git clone --branch` another.
    """
    once = GitCache._canonical_branch(branch)

    assert GitCache._canonical_branch(once) == once


# ── Cache freshness ──────────────────────────────────────────────────────────
#
# The browse endpoints read the tree from this cache, so a clone that is never
# refreshed hides every commit pushed to the remote since -- a flow's own
# `git push` included.


class _Clock(datetime):
    """A `datetime` whose `now()` is set by the test."""

    current = datetime(2026, 1, 1, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.current if tz is None else cls.current.astimezone(tz)


@pytest.fixture
def live_cache(tmp_path, monkeypatch):
    """A `GitCache` with a working index, fake git, and a controllable clock.

    Returns the cache and the list of git operations it ran, in order.
    """
    instance = GitCache.__new__(GitCache)
    instance.cache_dir = tmp_path / "cache"
    instance.cache_dir.mkdir(parents=True)
    instance.index_path = instance.cache_dir / "index.json"
    instance._index_lock = asyncio.Lock()
    instance._write_index({})

    calls: list[str] = []

    async def fake_clone(url, branch, dest, *, auth_env=None, allow_insecure=False):
        (dest / ".git").mkdir(parents=True)
        calls.append("clone")
        return f"sha-{len(calls)}"

    async def fake_fetch(workdir, branch, *, url, auth_env=None):
        calls.append("fetch")
        return f"sha-{len(calls)}"

    monkeypatch.setattr(git_transport, "shallow_clone", fake_clone)
    monkeypatch.setattr(git_transport, "fetch_and_reset", fake_fetch)
    monkeypatch.setattr(git_transport, "datetime", _Clock)
    _Clock.current = datetime(2026, 1, 1, tzinfo=UTC)
    return instance, calls


async def _read(cache: GitCache, **kwargs):
    return await cache.get_or_create_workdir(
        REPO_ID, "https://example.invalid/repo.git", "main", **kwargs
    )


@pytest.mark.asyncio
async def test_cached_clone_is_reused_within_the_ttl(live_cache):
    """A second read inside the TTL does not go back to the remote."""
    cache, calls = live_cache
    first = await _read(cache)
    _Clock.current += timedelta(minutes=1)

    second = await _read(cache)

    assert calls == ["clone"]
    assert second.head_sha == first.head_sha


@pytest.mark.asyncio
async def test_frequent_reads_do_not_keep_a_stale_clone_alive(live_cache):
    """Freshness counts from the last fetch, not the last read.

    Counting from the last read made the TTL slide: anyone browsing more often
    than every five minutes kept the first clone forever, and new commits on
    the remote never showed up.
    """
    cache, calls = live_cache
    entry = await _read(cache)
    for _ in range(3):
        _Clock.current += CACHE_TTL - timedelta(minutes=1)
        entry = await _read(cache)

    assert calls[0] == "clone"
    assert "fetch" in calls
    assert entry.head_sha == f"sha-{len(calls)}"


@pytest.mark.asyncio
async def test_refresh_fetches_even_within_the_ttl(live_cache):
    """`refresh=True` goes to the remote even when the clone is still fresh."""
    cache, calls = live_cache
    await _read(cache)

    entry = await _read(cache, refresh=True)

    assert calls == ["clone", "fetch"]
    assert entry.head_sha == "sha-2"


@pytest.mark.asyncio
async def test_an_entry_without_a_fetch_time_is_refreshed(live_cache):
    """An index entry written before fetch times were recorded counts as stale."""
    cache, calls = live_cache
    await _read(cache)
    index = cache._read_index()
    for info in index.values():
        info.pop("fetched_at", None)
    cache._write_index(index)

    await _read(cache)

    assert calls == ["clone", "fetch"]


# ── Binding to the repository URL ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_changed_url_is_cloned_afresh(live_cache):
    """A cached tree serves only the URL it was cloned from."""
    cache, calls = live_cache
    await _read(cache)

    entry = await cache.get_or_create_workdir(REPO_ID, "https://example.invalid/other.git", "main")

    assert calls == ["clone", "clone"]
    assert entry.head_sha == "sha-2"
    assert next(iter(cache._read_index().values()))["url"] == ("https://example.invalid/other.git")


@pytest.mark.asyncio
async def test_a_changed_url_is_cloned_afresh_on_refresh(live_cache):
    """`refresh=True` with a new URL re-clones instead of fetching the old origin."""
    cache, calls = live_cache
    await _read(cache)
    _Clock.current += CACHE_TTL + timedelta(minutes=1)

    await cache.get_or_create_workdir(
        REPO_ID, "https://example.invalid/other.git", "main", refresh=True
    )

    assert calls == ["clone", "clone"]


@pytest.mark.asyncio
async def test_the_same_url_is_fetched_once_stale(live_cache):
    """An unchanged URL keeps the clone and fetches into it."""
    cache, calls = live_cache
    await _read(cache)
    _Clock.current += CACHE_TTL + timedelta(minutes=1)

    await _read(cache)

    assert calls == ["clone", "fetch"]


@pytest.mark.asyncio
async def test_fetch_refuses_a_clone_of_another_url(monkeypatch, tmp_path):
    """`fetch_and_reset` sends nothing when origin is not the configured URL."""
    seen: list[list[str]] = []

    async def fake_run_git(args, cwd=None, env=None, timeout=10):
        seen.append(args)
        if args[:2] == ["config", "--get"]:
            return "https://example.invalid/old.git\n"
        return "sha\n"

    monkeypatch.setattr(git_ops, "_run_git", fake_run_git)

    with pytest.raises(GitOperationError, match="does not match"):
        await git_ops.fetch_and_reset(
            tmp_path,
            "main",
            url="https://example.invalid/new.git",
            auth_env={"GIT_CONFIG_COUNT": "1"},
        )
    assert not any(args[0] == "fetch" for args in seen)

    seen.clear()
    assert (
        await git_ops.fetch_and_reset(
            tmp_path, "main", url="https://example.invalid/old.git", auth_env={}
        )
        == "sha"
    )
    assert ["fetch", "--depth", "1", "origin", "main"] in seen


@pytest.mark.asyncio
async def test_replacing_a_clone_waits_for_the_entry_lock(live_cache):
    """A tree in use under `CacheEntry.lock()` is not replaced until it is released."""
    cache, calls = live_cache
    first = await _read(cache)

    async with first.lock():
        task = asyncio.create_task(
            cache.get_or_create_workdir(REPO_ID, "https://example.invalid/other.git", "main")
        )
        await asyncio.sleep(0.3)
        assert calls == ["clone"]
        assert not task.done()

    workdir = await asyncio.wait_for(task, timeout=10)
    assert workdir is not None
    assert calls == ["clone", "clone"]


@pytest.mark.asyncio
async def test_concurrent_requests_after_a_url_change_clone_once(live_cache, monkeypatch):
    """The second request sees the first one's clone, and fetches into it."""
    cache, calls = live_cache
    await _read(cache)
    lock_seen: list[bool] = []

    async def slow_clone(url, branch, dest, *, auth_env=None, allow_insecure=False):
        lock_seen.append(cache._fetch_lock_path(dest).exists())
        await asyncio.sleep(0.2)
        (dest / ".git").mkdir(parents=True)
        calls.append("clone")
        return f"sha-{len(calls)}"

    monkeypatch.setattr(git_transport, "shallow_clone", slow_clone)
    new_url = "https://example.invalid/other.git"

    await asyncio.gather(
        cache.get_or_create_workdir(REPO_ID, new_url, "main"),
        cache.get_or_create_workdir(REPO_ID, new_url, "main", refresh=True),
    )

    assert calls == ["clone", "clone", "fetch"]
    # The fetch lock is outside the tree being replaced, so it survives the rmtree.
    assert lock_seen == [True]


@pytest.mark.asyncio
async def test_refresh_waits_for_snapshot_reader(live_cache):
    cache, calls = live_cache
    first = await _read(cache)
    async with first.lock():
        task = asyncio.create_task(_read(cache, refresh=True))
        await asyncio.sleep(0.3)
        assert calls == ["clone"]
        assert not task.done()
    refreshed = await asyncio.wait_for(task, timeout=10)
    assert calls == ["clone", "fetch"]
    assert refreshed.head_sha == "sha-2"


@pytest.mark.asyncio
async def test_eviction_skips_snapshot_reader_then_removes_released_entry(live_cache, monkeypatch):
    from types import SimpleNamespace

    cache, _ = live_cache
    first = await _read(cache)
    index = cache._read_index()
    next(iter(index.values()))["size_bytes"] = 1
    monkeypatch.setattr(
        git_transport, "get_settings", lambda: SimpleNamespace(git_cache_max_size_mb=0)
    )
    async with first.lock():
        await asyncio.wait_for(cache._evict_if_needed(index), timeout=1)
        assert first.path.exists()
        assert len(index) == 1
    await cache._evict_if_needed(index)
    assert not first.path.exists()
    assert not index


def _bump_the_index_counter(cache_dir: str, times: int, start) -> None:
    """In a process of its own: add one to a counter in the index, ``times`` times."""
    from pathlib import Path as _Path

    from apps.api.services.sync.transport.git import (
        INDEX_FILENAME,
        INDEX_LOCK_FILENAME,
        GitCache,
        _IndexLock,
    )

    cache = GitCache.__new__(GitCache)
    cache.cache_dir = _Path(cache_dir)
    cache.index_path = cache.cache_dir / INDEX_FILENAME
    cache._index_lock = _IndexLock(cache.cache_dir / INDEX_LOCK_FILENAME)

    async def bump() -> None:
        for _ in range(times):
            async with cache._index_lock:
                index = cache._read_index()
                index["count"] = index.get("count", 0) + 1
                # Hold the change a moment, as a real request does while it
                # walks a worktree, so the processes overlap.
                await asyncio.sleep(0.001)
                cache._write_index(index)

    start.wait()
    asyncio.run(bump())


def test_api_processes_sharing_the_cache_lose_no_index_change(tmp_path) -> None:
    """Several API processes share one cache: none overwrites another's index change."""
    import multiprocessing

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "index.json").write_text("{}", encoding="utf-8")
    context = multiprocessing.get_context("spawn")
    start = context.Event()
    processes = [
        context.Process(target=_bump_the_index_counter, args=(str(cache_dir), 100, start))
        for _ in range(3)
    ]
    for process in processes:
        process.start()
    start.set()
    for process in processes:
        process.join(timeout=60)
    assert [process.exitcode for process in processes] == [0, 0, 0]
    index = git_transport.json.loads((cache_dir / "index.json").read_text(encoding="utf-8"))
    assert index == {"count": 300}
    assert not list(cache_dir.glob("*.tmp"))


def _cache_in(tmp_path, monkeypatch) -> GitCache:
    monkeypatch.setattr(
        git_transport,
        "get_settings",
        lambda: type("S", (), {"git_cache_dir": str(tmp_path / "cache")})(),
    )
    return GitCache()


def test_a_new_cache_creates_an_empty_index(tmp_path, monkeypatch) -> None:
    cache = _cache_in(tmp_path, monkeypatch)
    assert json.loads(cache.index_path.read_text(encoding="utf-8")) == {}


def test_a_starting_process_keeps_the_index_another_one_just_wrote(tmp_path, monkeypatch) -> None:
    # Two API processes start together. Both find no index; process A then
    # records a clone before process B gets to set up its own view. B must not
    # replace A's index with an empty one.
    index = tmp_path / "cache" / "index.json"
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"entry": {"size": 1}}), encoding="utf-8")
    real_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self: False if self == index else real_exists(self))

    _cache_in(tmp_path, monkeypatch)

    assert json.loads(index.read_text(encoding="utf-8")) == {"entry": {"size": 1}}
