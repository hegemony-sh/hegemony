# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Git transport: cloning, staging, committing, and pushing bundle files.

Repositories are cached on disk and reused across operations, with a per-entry lock
file so concurrent runs cannot share a working tree. Git's failures are translated
into platform-sync error codes, push conflicts included, so callers handle a
category rather than matching on Git's output.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import shutil
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from packages.core.settings import get_settings

from ...git_ops import (
    GitOperationError,
    _run_git,
    fetch_and_reset,
    restage_as_regular_files,
    shallow_clone,
    write_files_and_push as _write_files_and_push,
)
from .._shared.errors import GitPushConflictError, UnsafePathError
from .._shared.path_safety import normalize_relative_path, safe_join

logger = logging.getLogger(__name__)

_BRANCH_FORBIDDEN = ("*", "?", "[", "~", "^", ":", "\\")

# Cap the encoded directory name well under NAME_MAX (255 bytes); percent
# encoding can triple the length of a branch, and the schema allows 255 chars.
_MAX_ENTRY_NAME = 200

CACHE_TTL = timedelta(minutes=5)
INDEX_FILENAME = "index.json"
INDEX_LOCK_FILENAME = "index.json.lock"
LOCK_TIMEOUT_SECONDS = 30
LOCK_STALE_SECONDS = 60


_PUSH_CONFLICT_PATTERNS = (
    "non-fast-forward",
    "non fast forward",
    "rejected",
    "fetch first",
    "fetch-first",
    "failed to push some refs",
)


def is_push_conflict(exc: BaseException) -> bool:
    """True when a GitOperationError text matches non-fast-forward / push-rejected patterns."""
    text = str(exc).lower()
    return any(pattern in text for pattern in _PUSH_CONFLICT_PATTERNS)


def _parse_index_time(value: object) -> datetime | None:
    """Read a timestamp from the cache index, or None when missing or unreadable."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _raise_typed_git_error(exc: GitOperationError) -> None:
    """Re-raise a GitOperationError as `GitPushConflictError` when matched.

    Auth/network/branch-not-found errors are already typed by `git_ops` and
    propagate untouched.
    """
    if is_push_conflict(exc):
        raise GitPushConflictError(str(exc)) from exc
    raise exc


@dataclass
class CacheEntry:
    """One cached repository working tree, with the lock that serializes access to it."""

    path: Path
    head_sha: str

    def lock(self, *, wait: bool = True):
        """Return an async context manager that holds the per-entry lock file."""

        class _CM:
            def __init__(self, entry: CacheEntry):
                self.entry = entry

            async def __aenter__(self):
                # create .lock file atomically
                lock_path = self.entry.path.with_suffix(self.entry.path.suffix + ".lock")
                deadline = asyncio.get_running_loop().time() + LOCK_TIMEOUT_SECONDS
                while True:
                    try:
                        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                        os.close(fd)
                        break
                    except FileExistsError:
                        if not wait:
                            raise BlockingIOError("Git cache entry is in use") from None
                        # Check for stale lock
                        try:
                            age = datetime.now(UTC).timestamp() - os.stat(str(lock_path)).st_mtime
                            if age > LOCK_STALE_SECONDS:
                                logger.warning(
                                    "Removing stale lock file (age=%.0fs): %s", age, lock_path
                                )
                                os.remove(str(lock_path))
                                continue
                        except FileNotFoundError:
                            continue
                        if asyncio.get_running_loop().time() > deadline:
                            raise TimeoutError(f"Timed out waiting for lock: {lock_path}") from None
                        await asyncio.sleep(0.1)
                return self.entry

            async def __aexit__(self, exc_type, exc, tb):
                lock_path = self.entry.path.with_suffix(self.entry.path.suffix + ".lock")
                with suppress(Exception):
                    os.remove(str(lock_path))

        return _CM(self)


class _IndexLock:
    """Serialises the cache index's read, change and write, across processes too.

    Every API process shares the cache directory, so an ``asyncio.Lock`` alone
    lets two processes overwrite each other's changes to the index. This one
    also holds an exclusive ``flock`` on a file beside the index. It polls
    without blocking, like the other cache locks, so a cancelled request never
    leaves a thread holding the lock.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._local = asyncio.Lock()
        self._fd: int | None = None

    async def __aenter__(self) -> None:
        await self._local.acquire()
        try:
            fd = os.open(str(self._path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                deadline = asyncio.get_running_loop().time() + LOCK_TIMEOUT_SECONDS
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if asyncio.get_running_loop().time() > deadline:
                            raise TimeoutError(
                                f"Timed out waiting for lock: {self._path}"
                            ) from None
                        await asyncio.sleep(0.02)
            except BaseException:
                os.close(fd)
                raise
            self._fd = fd
        except BaseException:
            self._local.release()
            raise

    async def __aexit__(self, exc_type, exc, tb) -> None:
        fd, self._fd = self._fd, None
        try:
            if fd is not None:
                with suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
        finally:
            self._local.release()


class GitCache:
    """The on-disk cache of repository working trees.

    Keyed by repository and branch under the configured cache directory, with an
    index file recording what is present.
    """

    def __init__(self):
        settings = get_settings()
        base = settings.git_cache_dir or os.path.join(tempfile.gettempdir(), "hegemony-git-cache")
        self.cache_dir = Path(base)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.cache_dir / INDEX_FILENAME
        self._index_lock = _IndexLock(self.cache_dir / INDEX_LOCK_FILENAME)
        # Create the index only when there is none. Never overwrite: another
        # API process may already have written entries to it.
        with suppress(FileExistsError):
            fd = os.open(str(self.index_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("{}")

    def _read_index(self) -> dict:
        try:
            with open(self.index_path, encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read git cache index %s: %s", self.index_path, exc)
            return {}

    def _write_index(self, data: dict) -> None:
        # A temporary file of its own, so two processes writing at once (the
        # first write, before any lock) never rename each other's file away.
        fd, tmp = tempfile.mkstemp(dir=self.cache_dir, prefix=INDEX_FILENAME + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self.index_path)
        except BaseException:
            with suppress(OSError):
                os.remove(tmp)
            raise

    @staticmethod
    def _canonical_branch(branch: str) -> str:
        """Validate ``branch`` and return the single spelling used for it.

        ``branch`` reaches here straight from a query parameter, and the
        directory it names is both written to and, on a re-clone,
        ``shutil.rmtree``'d -- so a ``..`` segment would let a caller choose the
        directory that gets removed. Branch names legitimately contain ``/``
        (``feature/x``), which ``normalize_relative_path`` preserves while
        rejecting traversal.

        The character rules mirror ``git check-ref-format``, so no branch git
        would accept is lost. They keep a leading dash out of the positional
        argv of ``git fetch``, a glob out of ``git ls-remote``, and control
        characters out of both.
        """
        # Whitespace is rejected on the RAW string, never stripped, and before
        # anything else looks at it. `normalize_relative_path` opens with
        # `str.strip()`, which removes every Unicode space -- U+00A0, U+2028,
        # U+3000 and friends, none of them ASCII. Stripping rather than
        # rejecting would let `main\xa0` and `main`, two distinct refs to git,
        # share one cache directory and one index key.
        if any(c.isspace() for c in branch):
            raise GitOperationError(f"Invalid branch name: {branch!r}")
        try:
            canonical = normalize_relative_path(branch)
            # Normalization must be a fixpoint, so the value validated below is
            # the value every later step sees.
            if canonical != normalize_relative_path(canonical):
                raise GitOperationError(f"Invalid branch name: {branch!r}")
        except UnsafePathError as exc:
            raise GitOperationError(f"Unsafe git cache location: {exc}") from exc
        # Validate what is returned, not what was handed in. Normalization also
        # drops "./" and empty segments, so `"./-x"` arrives here as `"-x"` --
        # checking the raw string for a leading dash would pass it and then
        # hand `-x` to the positional argv of `git fetch`.
        if (
            canonical.startswith("-")
            or any(c in canonical for c in _BRANCH_FORBIDDEN)
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in canonical)
            # git refuses a ref with a `.lock` component, and so must we:
            # `CacheEntry.lock()` names its lock file by appending `.lock` to
            # the entry directory, so the entry for branch `x.lock` is byte for
            # byte the lock file of branch `x`.
            or any(part.endswith(".lock") for part in canonical.split("/"))
        ):
            raise GitOperationError(f"Invalid branch name: {branch!r}")
        return canonical

    @staticmethod
    def _entry_name(branch: str) -> str:
        """Encode a canonical branch as ONE directory name.

        A hierarchical layout lets branch ``feature/x`` land *inside* the
        worktree cached for branch ``feature``: refreshing the former finds no
        ``.git`` there, ``shutil.rmtree``s the directory out of the latter, and
        leaves ``feature`` serving a half-deleted checkout for the rest of its
        TTL. One flat component per branch removes the overlap entirely -- and,
        since the name can no longer contain a separator, makes traversal
        impossible by construction rather than only by validation.

        Percent-encoding is injective and keeps the name readable for anyone
        reading the cache directory. A branch too long to survive encoding
        falls back to a digest, under a distinct prefix so the two forms cannot
        collide with each other.
        """
        encoded = quote(branch, safe="")
        if len(encoded.encode()) <= _MAX_ENTRY_NAME:
            return f"b-{encoded}"
        return f"h-{hashlib.sha256(branch.encode()).hexdigest()}"

    @staticmethod
    def _fetch_lock_path(entry_dir: Path) -> Path:
        """The fetch lock of ``entry_dir``: a sibling no entry name can collide with.

        Entry names start with ``b-`` or ``h-`` (see :meth:`_entry_name`), and
        an entry lock is the entry name plus ``.lock``, so ``l-`` is free.
        """
        return entry_dir.parent / f"l-{entry_dir.name}.fetch"

    def _entry_dir(self, repo_id: str, branch: str) -> Path:
        """Resolve ``repo_id``/``branch`` to a directory inside the cache root."""
        try:
            name = self._entry_name(self._canonical_branch(branch))
            joined = safe_join(self.cache_dir, f"{normalize_relative_path(repo_id)}/{name}")
        except UnsafePathError as exc:
            raise GitOperationError(f"Unsafe git cache location: {exc}") from exc
        # `safe_join` has already kept the path inside the root. Repeating the
        # check in the plain normpath/startswith form keeps the guarantee next
        # to the directory that is created and `rmtree`'d, in a shape code
        # scanning also recognizes, since `branch` comes from a query parameter.
        root = os.path.realpath(self.cache_dir)
        entry = os.path.normpath(joined)
        if not entry.startswith(root + os.sep):
            raise GitOperationError("Unsafe git cache location: outside the cache root")
        return Path(entry)

    async def get_or_create_workdir(
        self,
        repo_id: str,
        url: str,
        branch: str,
        *,
        auth_env: dict[str, str] | None = None,
        allow_insecure: bool = False,
        refresh: bool = False,
    ) -> CacheEntry:
        """Return a working tree for ``repo_id``/``branch``, cloning or refreshing it.

        An indexed entry fetched within ``CACHE_TTL`` is reused as-is (only its
        access time is bumped, for eviction). Freshness counts from the last
        fetch, not the last access: counting from access let anyone reading
        more often than the TTL -- someone browsing the tree -- keep one clone
        forever and never see a commit pushed since. ``refresh`` skips the reuse.

        Otherwise the tree is shallow-cloned, or fetched and reset when a
        ``.git`` directory cloned from the same ``url`` already exists, under a
        per-entry fetch lock file beside the entry; mutating a tree also waits
        for the entry lock (:meth:`CacheEntry.lock`). The index is then updated
        and least-recently-used entries are evicted once the cache exceeds its
        configured size. Raises
        ``TimeoutError`` when the fetch lock cannot be acquired in time.
        """
        # Normalize once, then use that one spelling for the directory, the
        # index key and the git ref -- otherwise "main/" names the tree at
        # `main` but is handed to `git clone --branch` verbatim.
        branch = self._canonical_branch(branch)
        entry_dir = self._entry_dir(repo_id, branch)
        key = entry_dir.relative_to(self.cache_dir.resolve()).as_posix()
        async with self._index_lock:
            index = self._read_index()
            info = index.get(key)
            # An entry is bound to the URL it was cloned from: once the
            # repository points elsewhere, the old tree is neither served nor
            # fetched into, it is cloned afresh below.
            url_matches = bool(info) and info.get("url") == url
            if info and url_matches and not refresh:
                # A missing or unreadable fetch time (an entry written before it
                # was recorded, or a corrupt one) reads as stale: the fetch
                # below rewrites the entry.
                fetched = _parse_index_time(info.get("fetched_at"))
                now = datetime.now(UTC)
                if fetched is not None and now - fetched < CACHE_TTL and entry_dir.exists():
                    info["last_accessed_at"] = now.isoformat()
                    index[key] = info
                    self._write_index(index)
                    return CacheEntry(path=entry_dir, head_sha=info.get("head_sha", ""))

        # need to create or refresh
        entry_dir.parent.mkdir(parents=True, exist_ok=True)
        # The fetch lock lives beside the entry, not in it, so replacing the
        # tree cannot remove a lock that is held.
        lock_path = self._fetch_lock_path(entry_dir)
        # simple atomic lock with timeout and stale detection
        deadline = asyncio.get_running_loop().time() + LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                break
            except FileExistsError:
                try:
                    age = datetime.now(UTC).timestamp() - os.stat(str(lock_path)).st_mtime
                    if age > LOCK_STALE_SECONDS:
                        logger.warning("Removing stale fetch lock (age=%.0fs): %s", age, lock_path)
                        os.remove(str(lock_path))
                        continue
                except FileNotFoundError:
                    continue
                if asyncio.get_running_loop().time() > deadline:
                    raise TimeoutError(f"Timed out waiting for fetch lock: {lock_path}") from None
                await asyncio.sleep(0.1)

        try:
            # Read the index again under the fetch lock: a request that held it
            # may already have cloned this URL.
            async with self._index_lock:
                info = self._read_index().get(key)
            url_matches = bool(info) and info.get("url") == url
            has_git = url_matches and (entry_dir / ".git").exists()
            if not has_git:
                # Replacing the tree: wait for whoever holds the entry lock, and
                # drop the index entry so the old tree is not served meanwhile.
                async with CacheEntry(path=entry_dir, head_sha="").lock():
                    async with self._index_lock:
                        index = self._read_index()
                        if index.pop(key, None) is not None:
                            self._write_index(index)
                    await asyncio.to_thread(shutil.rmtree, entry_dir, ignore_errors=True)
                    head = await shallow_clone(
                        url, branch, entry_dir, auth_env=auth_env, allow_insecure=allow_insecure
                    )
            else:
                async with CacheEntry(path=entry_dir, head_sha="").lock():
                    head = await fetch_and_reset(entry_dir, branch, url=url, auth_env=auth_env)

            # update index
            async with self._index_lock:
                index = self._read_index()
                # Filesystem walk can be slow on large worktrees; offload to a
                # thread so the asyncio event loop is not blocked while the
                # index lock is held.
                stat = await asyncio.to_thread(
                    lambda: sum(f.stat().st_size for f in entry_dir.rglob("*") if f.is_file())
                )
                now = datetime.now(UTC).isoformat()
                index[key] = {
                    "path": str(entry_dir),
                    "url": url,
                    "last_accessed_at": now,
                    "fetched_at": now,
                    "size_bytes": stat,
                    "head_sha": head,
                }
                # eviction
                await self._evict_if_needed(index)
                self._write_index(index)

            return CacheEntry(path=entry_dir, head_sha=head)
        finally:
            with suppress(Exception):
                os.remove(str(lock_path))

    async def _evict_if_needed(self, index: dict) -> None:
        settings = get_settings()
        max_mb = settings.git_cache_max_size_mb
        total = sum(v.get("size_bytes", 0) for v in index.values())
        max_bytes = max_mb * 1024 * 1024
        if total <= max_bytes:
            return

        # evict LRU until under limit
        entries = sorted(index.items(), key=lambda kv: kv[1].get("last_accessed_at", ""))
        for key, info in entries:
            path_value = info.get("path")
            if not path_value or not isinstance(path_value, str):
                del index[key]
                continue
            path = Path(path_value)
            if self._fetch_lock_path(path).exists():
                continue
            try:
                # Never wait under the index lock: replacement takes entry then index.
                async with CacheEntry(path=path, head_sha="").lock(wait=False):
                    if self._fetch_lock_path(path).exists():
                        continue
                    # Only adjust accounting when removal actually succeeded so a
                    # failed rmtree does not undercount cache size.
                    if path.exists():
                        # Run synchronous shutil.rmtree off the event loop so we
                        # don't block other coroutines while holding the index lock.
                        await asyncio.to_thread(shutil.rmtree, path)
                    if path.exists():
                        # rmtree did not raise but path still present (e.g. mount point);
                        # leave the entry in place for the next eviction pass.
                        continue
                    total -= info.get("size_bytes", 0)
                    del index[key]
                    if total <= max_bytes:
                        break
            except Exception:
                continue


class GitTransport:
    """Git operations over cached working trees, with failures mapped to sync error
    codes.
    """

    def __init__(self, cache: GitCache | None = None):
        self.cache = cache or GitCache()

    async def get_or_create_workdir(
        self,
        repo_id: str,
        url: str,
        branch: str,
        *,
        auth_env: dict[str, str] | None = None,
        allow_insecure: bool = False,
    ) -> CacheEntry:
        """Delegate to :meth:`GitCache.get_or_create_workdir` on the bound cache."""
        return await self.cache.get_or_create_workdir(
            repo_id,
            url,
            branch,
            auth_env=auth_env,
            allow_insecure=allow_insecure,
        )


# single shared transport instance
_TRANSPORT: GitTransport | None = None


def get_transport() -> GitTransport:
    """Return the process-wide :class:`GitTransport`, creating it on first use."""
    global _TRANSPORT
    if _TRANSPORT is None:
        _TRANSPORT = GitTransport()
    return _TRANSPORT


def get_cache() -> GitCache:
    """Return the :class:`GitCache` behind the shared transport."""
    return get_transport().cache


async def clone_repo(
    url: str,
    branch: str,
    dest: Path,
    *,
    auth_env: dict[str, str] | None = None,
    allow_insecure: bool = False,
) -> str:
    """Shallow-clone ``branch`` of ``url`` into ``dest`` and return the HEAD sha."""
    return await shallow_clone(url, branch, dest, auth_env=auth_env, allow_insecure=allow_insecure)


async def stage_all(
    workdir: Path,
    *,
    written_paths: list[str] | None = None,
    auth_env: dict[str, str] | None = None,
) -> None:
    """Stage every change in ``workdir`` (``git add -A``).

    ``written_paths`` are the files the caller wrote; any of them whose index
    entry is a symlink is staged as a regular file instead (see
    :func:`git_ops.restage_as_regular_files`).
    """
    await _run_git(["add", "-A"], cwd=workdir, env=auth_env, timeout=5)
    await restage_as_regular_files(workdir, written_paths or [], auth_env=auth_env)


async def commit_staged(
    workdir: Path,
    message: str,
    *,
    auth_env: dict[str, str] | None = None,
) -> bool:
    """Commit staged changes.

    Returns True when a commit was created and False when there was nothing to
    commit. Real git errors are raised.
    """
    try:
        await _run_git(
            ["commit", "-m", message, "--author", "Hegemony <hegemony@noreply>"],
            cwd=workdir,
            env=auth_env,
            timeout=10,
        )
    except GitOperationError as exc:
        if "nothing to commit" not in str(exc).lower():
            raise
        return False
    return True


async def push_head(
    workdir: Path,
    branch: str,
    *,
    auth_env: dict[str, str] | None = None,
) -> None:
    """Push HEAD to ``origin/<branch>``, raising :class:`GitPushConflictError` on rejection."""
    try:
        await _run_git(["push", "origin", f"HEAD:{branch}"], cwd=workdir, env=auth_env, timeout=60)
    except GitOperationError as exc:
        _raise_typed_git_error(exc)


async def get_head_sha(workdir: Path, *, auth_env: dict[str, str] | None = None) -> str:
    """Return the commit sha ``workdir``'s HEAD points at."""
    out = await _run_git(["rev-parse", "HEAD"], cwd=workdir, env=auth_env, timeout=5)
    return out.strip()


async def stage_commit_and_push(
    workdir: Path,
    *,
    message: str,
    branch: str,
    auth_env: dict[str, str] | None = None,
) -> tuple[str, bool]:
    """Stage everything, commit, and push HEAD when a commit was created.

    Returns ``(head_sha, nothing_to_commit)`` — when the tree was already clean
    nothing is pushed and the existing HEAD sha is returned with the flag True.
    """
    await stage_all(workdir, auth_env=auth_env)
    committed = await commit_staged(workdir, message, auth_env=auth_env)
    if committed:
        await push_head(workdir, branch, auth_env=auth_env)
    pushed_sha = await get_head_sha(workdir, auth_env=auth_env)
    nothing_to_commit = not committed
    return pushed_sha, nothing_to_commit


async def write_files_and_push(
    workdir: Path,
    files: dict[str, bytes],
    message: str,
    branch: str,
    *,
    auth_env: dict[str, str] | None = None,
    delete_paths: list[str] | None = None,
) -> str:
    """Write ``files``, delete ``delete_paths``, commit, and push in one step.

    Delegates to :func:`git_ops.write_files_and_push` and returns the pushed
    commit sha, re-raising rejected pushes as :class:`GitPushConflictError`.
    """
    try:
        return await _write_files_and_push(
            workdir,
            files,
            message,
            branch,
            auth_env=auth_env,
            delete_paths=delete_paths,
        )
    except GitOperationError as exc:
        _raise_typed_git_error(exc)
        raise  # unreachable; _raise_typed_git_error always raises
