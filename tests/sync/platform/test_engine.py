# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import select

from apps.api.models import (
    GitRepository,
    PlatformSyncProfile,
    PlatformSyncRun,
    Variable,
)
from apps.api.services.sync.platform.engine.export import _stale_bundle_files, export_profile
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.platform.manifest import (
    ResourceFile,
    manifest_for_resources,
    write_bundle_files,
)
from packages.core.enums import (
    PlatformSyncResourceFamily,
    PlatformSyncTriggerSource,
)


@dataclass
class _FakeCacheEntry:
    path: Path
    head_sha: str


class _FakeCache:
    """Hands out one workdir; ``heads`` are the branch heads successive fetches see."""

    def __init__(self, path: Path, head_sha: str = "head-sha", heads: list[str] | None = None):
        self.path = path
        self.heads = list(heads) if heads else [head_sha]
        self.refresh_calls: list[bool] = []

    async def get_or_create_workdir(
        self,
        repo_id: str,
        url: str,
        branch: str,
        *,
        auth_env=None,
        allow_insecure=False,
        refresh=False,
    ):
        index = min(len(self.refresh_calls), len(self.heads) - 1)
        self.refresh_calls.append(refresh)
        return _FakeCacheEntry(path=self.path, head_sha=self.heads[index])


def _patch_git_runtime(
    monkeypatch,
    workdir: Path,
    *,
    head_sha: str = "head-sha",
    remote_head_sha: str | None = None,
    heads: list[str] | None = None,
):
    from apps.api.services.sync.platform.engine import export as export_engine

    fake_cache = _FakeCache(workdir, head_sha=head_sha, heads=heads)
    monkeypatch.setattr(export_engine, "get_cache", lambda: fake_cache)

    async def _fake_resolve_auth_env(repo_model, db=None):
        return {}, lambda: None

    monkeypatch.setattr(export_engine, "resolve_auth_env", _fake_resolve_auth_env)

    # Stub check_before_push so tests do not perform real ls-remote against fake URLs.
    # By default, return the same head_sha to indicate the remote has not advanced.
    effective_remote = remote_head_sha if remote_head_sha is not None else head_sha

    async def _fake_check_before_push(
        *,
        repo_url,
        branch,
        base_sha,
        owner_kind,
        owner_id,
        force=False,
        auth_env=None,
        allow_insecure=False,
    ):
        from apps.api.services.sync._shared.errors import StaleRemoteError

        if (
            base_sha is not None
            and effective_remote is not None
            and effective_remote != base_sha
            and not force
        ):
            raise StaleRemoteError(base_sha=base_sha, remote_head=effective_remote, branch=branch)
        return effective_remote

    monkeypatch.setattr(export_engine, "check_before_push", _fake_check_before_push)
    return fake_cache


def _patch_push_writing_to_workdir(monkeypatch, result_sha: str) -> list[str]:
    """Make the push write and delete in the workdir; return the deleted paths it saw."""
    from apps.api.services.sync.platform.engine import export as export_engine

    captured_deletes: list[str] = []

    async def _fake_write_files_and_push(
        workdir, files, message, branch, *, auth_env=None, delete_paths=None
    ):
        captured_deletes.extend(delete_paths or [])
        for rel in delete_paths or []:
            path = workdir / rel
            if path.exists() or path.is_symlink():
                path.unlink()
        for rel, content in files.items():
            path = workdir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return result_sha

    monkeypatch.setattr(export_engine, "write_files_and_push", _fake_write_files_and_push)
    return captured_deletes


@pytest.mark.asyncio
async def test_advisory_lock_maps_shared_lock_failure_to_operation_in_progress(
    db_session, monkeypatch
):
    from apps.api.services.sync.platform.engine import lease as engine_lease

    @asynccontextmanager
    async def _fake_operation_lock(db, key):
        yield False

    monkeypatch.setattr(engine_lease, "operation_lock", _fake_operation_lock)

    with pytest.raises(PlatformSyncError) as exc:
        async with engine_lease._advisory_lock(db_session, key="cx:profile:test"):
            pass

    assert exc.value.code == "OPERATION_IN_PROGRESS"


@pytest.mark.asyncio
async def test_advisory_lock_passes_through_shared_lock_key(db_session, monkeypatch):
    from apps.api.services.sync.platform.engine import lease as engine_lease

    seen: list[str] = []

    @asynccontextmanager
    async def _fake_operation_lock(db, key):
        seen.append(key)
        yield True

    monkeypatch.setattr(engine_lease, "operation_lock", _fake_operation_lock)

    expected_key = "cx:repo:test-repo:main"
    async with engine_lease._advisory_lock(db_session, key=expected_key):
        pass

    assert seen == [expected_key]


async def _create_repo_and_profile(
    db_session,
    *,
    included_families: list[str] | None = None,
    enabled: bool = True,
):
    repo = GitRepository(
        id=uuid4(),
        name="platform-sync-repo",
        url="git@github.com:org/platform-sync.git",
        branch="main",
    )
    db_session.add(repo)
    await db_session.flush()

    profile = PlatformSyncProfile(
        id=uuid4(),
        name="platform-sync-profile",
        git_repo_id=repo.id,
        branch="main",
        base_path="platform/sync",
        enabled=enabled,
        schedule_enabled=False,
        included_families=included_families if included_families is not None else ["variable"],
        excluded_families=[],
    )
    db_session.add(profile)
    await db_session.commit()
    await db_session.refresh(profile)
    await db_session.refresh(repo)
    return repo, profile


@pytest.mark.asyncio
async def test_export_creates_run_and_updates_profile(db_session, monkeypatch, tmp_path: Path):
    repo, profile = await _create_repo_and_profile(db_session)
    db_session.add(Variable(id=uuid4(), name="MY_VAR", value={"a": 1}, description="desc"))
    await db_session.commit()

    workdir = tmp_path / "repo"
    workdir.mkdir(parents=True)

    fake_cache = _patch_git_runtime(monkeypatch, workdir, head_sha="before-sha")
    _patch_push_writing_to_workdir(monkeypatch, "after-sha")

    result = await export_profile(
        db_session,
        profile_id=profile.id,
        trigger_source=PlatformSyncTriggerSource.MANUAL,
        actor_user_id=None,
        requested_by="admin-user-1",
    )

    assert result.status.value == "success"

    refreshed_profile = await db_session.get(PlatformSyncProfile, profile.id)
    assert refreshed_profile is not None
    assert refreshed_profile.last_run_id == result.run_id
    assert refreshed_profile.last_export_sha == "after-sha"
    manifest_path = workdir / "platform" / "sync" / "manifest.yaml"
    assert manifest_path.exists()
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert refreshed_profile.last_bundle_hash == manifest["bundle_hash"]
    assert [entry["natural_key"] for entry in manifest["files"]] == ["MY_VAR"]

    run = await db_session.get(PlatformSyncRun, result.run_id)
    assert run is not None
    assert run.operation.value == "export"
    assert run.source_sha == "before-sha"
    assert run.result_sha == "after-sha"
    # The cached tree is always refetched: a tree up to the cache TTL old would
    # otherwise miss commits pushed since, the platform's own included.
    assert fake_cache.refresh_calls == [True]


@pytest.mark.asyncio
async def test_export_aborts_when_remote_advanced_before_push(
    db_session, monkeypatch, tmp_path: Path
):
    """Slice C closure regression (CX techspec §7, §19).

    `export_profile` MUST call `check_before_push` so that a concurrent push between
    cache fetch and our push surfaces a stale-remote failure rather than silently
    overwriting the remote head. A branch that is still ahead after every refetch
    ends the run as a conflict.
    """
    repo, profile = await _create_repo_and_profile(db_session)
    db_session.add(Variable(id=uuid4(), name="STALE_VAR", value={"a": 1}, description=None))
    await db_session.commit()

    workdir = tmp_path / "repo"
    workdir.mkdir(parents=True)

    # Every fetch sees "before-sha"; the remote has always moved on to "remote-sha".
    fake_cache = _patch_git_runtime(
        monkeypatch, workdir, head_sha="before-sha", remote_head_sha="remote-sha"
    )

    push_called = False

    async def _fake_write_files_and_push(
        workdir, files, message, branch, *, auth_env=None, delete_paths=None
    ):
        nonlocal push_called
        push_called = True
        return "should-not-happen"

    from apps.api.services.sync.platform.engine import export as export_engine

    monkeypatch.setattr(export_engine, "write_files_and_push", _fake_write_files_and_push)

    with pytest.raises(PlatformSyncError) as exc:
        await export_profile(
            db_session,
            profile_id=profile.id,
            trigger_source=PlatformSyncTriggerSource.MANUAL,
            actor_user_id=None,
            requested_by="admin-user-1",
        )

    assert exc.value.code == "STALE_REMOTE"
    assert push_called is False
    assert fake_cache.refresh_calls == [True] * export_engine.EXPORT_PUSH_ATTEMPTS

    # Run row should be persisted as CONFLICT with STALE_REMOTE summary.
    runs = (
        (
            await db_session.execute(
                select(PlatformSyncRun).where(PlatformSyncRun.profile_id == profile.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(runs) == 1
    assert runs[0].status.value == "conflict"
    assert (runs[0].summary_json or {}).get("code") == "STALE_REMOTE"


@pytest.mark.asyncio
async def test_export_refuses_a_disabled_profile_without_opening_a_run(
    db_session, monkeypatch, tmp_path: Path
):
    _repo, profile = await _create_repo_and_profile(db_session, enabled=False)
    _patch_git_runtime(monkeypatch, tmp_path)

    with pytest.raises(PlatformSyncError) as exc:
        await export_profile(
            db_session,
            profile_id=profile.id,
            trigger_source=PlatformSyncTriggerSource.MANUAL,
            actor_user_id=None,
            requested_by="admin-user-1",
        )

    assert exc.value.code == "PROFILE_DISABLED"
    runs = (
        (
            await db_session.execute(
                select(PlatformSyncRun).where(PlatformSyncRun.profile_id == profile.id)
            )
        )
        .scalars()
        .all()
    )
    assert runs == []


@pytest.mark.asyncio
async def test_export_with_all_included_families_is_supported(
    db_session, monkeypatch, tmp_path: Path
):
    """Naming every family explicitly is the same as naming none: all of them export."""
    _repo, profile = await _create_repo_and_profile(
        db_session,
        included_families=[family.value for family in PlatformSyncResourceFamily],
    )

    workdir = tmp_path / "repo"
    workdir.mkdir(parents=True)
    _patch_git_runtime(monkeypatch, workdir, head_sha="all-families-sha")
    _patch_push_writing_to_workdir(monkeypatch, "all-families-after-sha")

    result = await export_profile(
        db_session,
        profile_id=profile.id,
        trigger_source=PlatformSyncTriggerSource.MANUAL,
        actor_user_id=None,
        requested_by="admin-user-1",
    )

    assert result.status.value == "success"
    run = await db_session.get(PlatformSyncRun, result.run_id)
    assert run is not None
    # The profile exports itself, so the bundle is never empty.
    changed_files = run.summary_json["changed_files"]
    assert "platform/sync/platform_sync_profiles/platform-sync-profile.yaml" in changed_files


@pytest.mark.asyncio
async def test_export_removes_stale_manifest_owned_files(db_session, monkeypatch, tmp_path: Path):
    _repo, profile = await _create_repo_and_profile(db_session)
    db_session.add(Variable(id=uuid4(), name="CURRENT_VAR", value={"v": 2}, description=None))
    await db_session.commit()

    workdir = tmp_path / "repo"
    base = workdir / "platform" / "sync"
    base.mkdir(parents=True)
    stale_resource = ResourceFile(
        family="variable",
        natural_key="OLD_VAR",
        relative_path="variables/old-var.yaml",
        payload={"name": "OLD_VAR", "value": {"v": 1}, "description": None},
    )
    (base / "manifest.yaml").write_text(
        yaml.safe_dump(manifest_for_resources([stale_resource]), sort_keys=True),
        encoding="utf-8",
    )
    stale_path = base / stale_resource.relative_path
    stale_path.parent.mkdir(parents=True)
    stale_path.write_text(
        yaml.safe_dump(stale_resource.payload, sort_keys=True),
        encoding="utf-8",
    )

    _patch_git_runtime(monkeypatch, workdir, head_sha="before-delete-sha")
    captured_deletes = _patch_push_writing_to_workdir(monkeypatch, "after-delete-sha")

    result = await export_profile(
        db_session,
        profile_id=profile.id,
        trigger_source=PlatformSyncTriggerSource.MANUAL,
        actor_user_id=None,
        requested_by="admin-user-1",
    )

    assert result.status.value == "success"
    assert captured_deletes == ["platform/sync/variables/old-var.yaml"]
    assert not stale_path.exists()

    run = await db_session.get(PlatformSyncRun, result.run_id)
    assert run is not None
    assert run.counts["delete"] == 1
    assert run.summary_json["deleted_files"] == ["platform/sync/variables/old-var.yaml"]
    manifest = yaml.safe_load((base / "manifest.yaml").read_text(encoding="utf-8"))
    assert [entry["natural_key"] for entry in manifest["files"]] == ["CURRENT_VAR"]


def test_stale_bundle_files_lists_paths_the_previous_manifest_owned(tmp_path: Path) -> None:
    kept = ResourceFile(
        family="variable",
        natural_key="KEPT",
        relative_path="variables/kept.yaml",
        payload={"name": "KEPT"},
    )
    gone = ResourceFile(
        family="variable",
        natural_key="GONE",
        relative_path="variables/gone.yaml",
        payload={"name": "GONE"},
    )
    base = tmp_path / "platform" / "sync"
    base.mkdir(parents=True)
    (base / "manifest.yaml").write_text(
        yaml.safe_dump(manifest_for_resources([kept, gone]), sort_keys=True),
        encoding="utf-8",
    )

    stale = _stale_bundle_files(
        workdir=tmp_path,
        base_path="platform/sync",
        current_paths={"platform/sync/variables/kept.yaml", "platform/sync/manifest.yaml"},
    )

    assert stale == ["platform/sync/variables/gone.yaml"]
    # A branch with no manifest yet has nothing stale.
    assert _stale_bundle_files(workdir=tmp_path, base_path="other", current_paths=set()) == []


def test_stale_bundle_files_refuses_a_manifest_path_that_escapes_the_bundle(
    tmp_path: Path,
) -> None:
    """The manifest is read from a branch others can push to; it must not name files outside."""
    base = tmp_path / "platform" / "sync"
    base.mkdir(parents=True)
    (base / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "files": [{"path": "../../../etc/passwd", "family": "variable"}],
                "bundle_hash": "irrelevant",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(PlatformSyncError) as excinfo:
        _stale_bundle_files(workdir=tmp_path, base_path="platform/sync", current_paths=set())
    assert excinfo.value.code == "PATH_UNSAFE"


@pytest.mark.asyncio
async def test_export_noop_skips_the_push_and_records_the_noop(
    db_session, monkeypatch, tmp_path: Path
):
    _repo, profile = await _create_repo_and_profile(db_session)
    payload = {"name": "NOOP_VAR", "value": {"v": 1}, "description": None}
    db_session.add(Variable(id=uuid4(), name="NOOP_VAR", value={"v": 1}, description=None))
    await db_session.commit()

    workdir = tmp_path / "repo"
    resources = [
        ResourceFile(
            family="variable",
            natural_key="NOOP_VAR",
            relative_path="variables/noop_var.yaml",
            payload=payload,
        )
    ]
    file_map = write_bundle_files(profile.base_path, resources)
    for rel_path, content in file_map.items():
        path = workdir / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    _patch_git_runtime(monkeypatch, workdir, head_sha="noop-sha")

    from apps.api.services.sync.platform.engine import export as export_engine

    async def _unexpected_write_files_and_push(*args, **kwargs):
        raise AssertionError("noop export should not push")

    monkeypatch.setattr(export_engine, "write_files_and_push", _unexpected_write_files_and_push)

    result = await export_profile(
        db_session,
        profile_id=profile.id,
        trigger_source=PlatformSyncTriggerSource.MANUAL,
        actor_user_id=None,
        requested_by="admin-user-1",
    )

    assert result.status.value == "noop"
    refreshed_profile = await db_session.get(PlatformSyncProfile, profile.id)
    assert refreshed_profile is not None
    assert refreshed_profile.last_export_sha == "noop-sha"
    assert refreshed_profile.last_bundle_hash == manifest_for_resources(resources)["bundle_hash"]
    run = await db_session.get(PlatformSyncRun, result.run_id)
    assert run is not None
    assert run.counts == {"noop": 1}

    # The entry records run.status, and it is emitted around finalization: an
    # entry saying "running" would describe a run that had already finished.
    from apps.api.models import AuditLog

    entries = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(AuditLog.resource_type == "platform_sync_profile")
                .order_by(AuditLog.ts, AuditLog.id)
            )
        )
        .scalars()
        .all()
    )
    # The "requested" entry is an attempt and is rightly "running"; the entry
    # that closes the run must carry the status the run ended on.
    assert [entry.outcome for entry in entries] == ["attempt", "success"]
    assert entries[0].details_json["status"] == "running"
    assert entries[1].details_json["status"] == "noop", (
        "the completion entry described a finished run as still running"
    )


def test_effective_families_rejects_unknown_profile_family() -> None:
    from apps.api.services.sync.platform.engine.lease import _effective_families

    profile = PlatformSyncProfile(
        id=uuid4(),
        name="bad-family-profile",
        git_repo_id=uuid4(),
        branch="main",
        base_path="platform/sync",
        included_families=["variable", "unknown-family"],
        excluded_families=[],
    )

    with pytest.raises(PlatformSyncError) as excinfo:
        _effective_families(profile)

    assert excinfo.value.code == "BUNDLE_INVALID"


def test_git_network_error_maps_to_failed_not_blocked() -> None:
    from apps.api.services.sync.platform.engine.lease import _run_status_for_code
    from packages.core.enums import PlatformSyncRunStatus

    assert _run_status_for_code("GIT_NETWORK_ERROR") == PlatformSyncRunStatus.FAILED


@pytest.mark.asyncio
async def test_export_refetches_and_retries_when_remote_advanced_after_fetch(
    db_session, monkeypatch, tmp_path: Path
):
    """A branch that moved after the fetch is fetched again and the export redone on it."""
    _repo, profile = await _create_repo_and_profile(db_session)
    db_session.add(Variable(id=uuid4(), name="RETRY_VAR", value={"a": 1}, description=None))
    await db_session.commit()

    workdir = tmp_path / "repo"
    workdir.mkdir(parents=True)
    # The first fetch sees "old-sha" but the remote is already at "new-sha";
    # the second fetch catches up.
    fake_cache = _patch_git_runtime(
        monkeypatch, workdir, heads=["old-sha", "new-sha"], remote_head_sha="new-sha"
    )
    _patch_push_writing_to_workdir(monkeypatch, "pushed-sha")

    result = await export_profile(
        db_session,
        profile_id=profile.id,
        trigger_source=PlatformSyncTriggerSource.SCHEDULE,
        actor_user_id=None,
        requested_by=None,
    )

    assert result.status.value == "success"
    assert fake_cache.refresh_calls == [True, True]
    run = await db_session.get(PlatformSyncRun, result.run_id)
    assert run is not None
    assert run.source_sha == "new-sha"
    assert run.result_sha == "pushed-sha"


@pytest.mark.asyncio
async def test_export_refetches_and_retries_a_rejected_push(
    db_session, monkeypatch, tmp_path: Path
):
    """A push the remote rejects as non-fast-forward is redone on a fresh fetch."""
    from apps.api.services.sync._shared.errors import GitPushConflictError
    from apps.api.services.sync.platform.engine import export as export_engine

    _repo, profile = await _create_repo_and_profile(db_session)
    db_session.add(Variable(id=uuid4(), name="RACE_VAR", value={"a": 1}, description=None))
    await db_session.commit()

    workdir = tmp_path / "repo"
    workdir.mkdir(parents=True)
    fake_cache = _patch_git_runtime(monkeypatch, workdir, head_sha="head-sha")
    pushes: list[dict[str, bytes]] = []

    async def _push_rejected_once(
        workdir, files, message, branch, *, auth_env=None, delete_paths=None
    ):
        pushes.append(dict(files))
        if len(pushes) == 1:
            raise GitPushConflictError("! [rejected] main -> main (fetch first)")
        return "pushed-sha"

    monkeypatch.setattr(export_engine, "write_files_and_push", _push_rejected_once)

    result = await export_profile(
        db_session,
        profile_id=profile.id,
        trigger_source=PlatformSyncTriggerSource.MANUAL,
        actor_user_id=None,
        requested_by="admin-user-1",
    )

    assert result.status.value == "success"
    assert fake_cache.refresh_calls == [True, True]
    assert len(pushes) == 2
    assert pushes[0] == pushes[1]
    refreshed_profile = await db_session.get(PlatformSyncProfile, profile.id)
    assert refreshed_profile is not None
    assert refreshed_profile.last_export_sha == "pushed-sha"


def _local_remote(tmp_path: Path, monkeypatch):
    """A bare git remote reachable through a ``file://`` URL, and a helper to run git.

    The platform refuses local file transport and non-https URLs; these tests lift
    both for their own remote only.
    """
    import subprocess

    from apps.api.services import git_ops

    original_args = git_ops._base_git_args
    monkeypatch.setattr(
        git_ops, "_base_git_args", lambda: original_args() + ["-c", "protocol.file.allow=always"]
    )
    original_validate = git_ops.validate_git_url

    async def _validate(url: str, *, allow_insecure: bool = False) -> None:
        if not url.startswith("file://"):
            await original_validate(url, allow_insecure=allow_insecure)

    monkeypatch.setattr(git_ops, "validate_git_url", _validate)
    for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(name, "Test")
    for name in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(name, "test@example.invalid")
    env = git_ops._base_env()

    def git(cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "protocol.file.allow=always", *args],
            cwd=cwd,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("seed\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "seed")
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(remote))
    return remote, git


@pytest.mark.asyncio
async def test_export_to_a_real_remote_survives_upstream_and_own_pushes(
    db_session, monkeypatch, tmp_path: Path
):
    """Regression: exports within the cache TTL ended as conflicts.

    The cached tree was reused for up to the cache TTL, so an export made shortly
    after a push -- someone else's, or this platform's own previous export --
    built on an old head and failed the freshness check as STALE_REMOTE.
    """
    from types import SimpleNamespace

    from apps.api.services.sync.platform.engine import export as export_engine
    from apps.api.services.sync.transport import git as git_transport

    remote, git = _local_remote(tmp_path, monkeypatch)
    monkeypatch.setattr(
        git_transport,
        "get_settings",
        lambda: SimpleNamespace(git_cache_dir=str(tmp_path / "cache"), git_cache_max_size_mb=50),
    )
    cache = git_transport.GitCache()
    monkeypatch.setattr(export_engine, "get_cache", lambda: cache)

    async def _fake_resolve_auth_env(repo_model, db=None):
        return {}, lambda: None

    monkeypatch.setattr(export_engine, "resolve_auth_env", _fake_resolve_auth_env)

    repo, profile = await _create_repo_and_profile(db_session)
    repo.url = f"file://{remote}"
    await db_session.commit()

    async def _export() -> str:
        result = await export_profile(
            db_session,
            profile_id=profile.id,
            trigger_source=PlatformSyncTriggerSource.SCHEDULE,
            actor_user_id=None,
            requested_by=None,
        )
        return result.status.value

    def _remote_head() -> str:
        return git(remote, "rev-parse", "main").strip()

    db_session.add(Variable(id=uuid4(), name="FIRST", value={"v": 1}, description=None))
    await db_session.commit()
    assert await _export() == "success"

    # The platform's own push moved the branch; the next export comes well
    # within the cache TTL.
    db_session.add(Variable(id=uuid4(), name="SECOND", value={"v": 2}, description=None))
    await db_session.commit()
    assert await _export() == "success"

    # Someone else pushes to the branch, then the platform exports again.
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    (other / "NOTES.md").write_text("upstream change\n")
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", "upstream change")
    git(other, "push", "-q", "origin", "main")
    upstream_head = _remote_head()

    db_session.add(Variable(id=uuid4(), name="THIRD", value={"v": 3}, description=None))
    await db_session.commit()
    assert await _export() == "success"

    head = _remote_head()
    assert head != upstream_head
    # The export landed on top of the upstream commit instead of replacing it.
    assert git(remote, "merge-base", "--is-ancestor", upstream_head, head) == ""
    tree = git(remote, "ls-tree", "-r", "--name-only", "main").split()
    assert "NOTES.md" in tree
    assert len([path for path in tree if path.startswith("platform/sync/variables/")]) == 3

    refreshed_profile = await db_session.get(PlatformSyncProfile, profile.id)
    assert refreshed_profile is not None
    assert refreshed_profile.last_export_sha == head
