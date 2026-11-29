# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory can initialize an internal Git repository without a prior UI browse."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import GitRepository
from apps.api.services import git_ops
from apps.api.services.inventory import platform_services
from apps.api.services.inventory.errors import InventoryProviderError
from apps.api.services.sync.transport import git as git_transport
from hegemony_inventory_sdk import ProviderErrorCode


@pytest.mark.parametrize("operation", ["test_connection", "query_devices"])
@pytest.mark.parametrize("branch", [None, "planned-sites"])
@pytest.mark.parametrize("allow_insecure", [True, False])
async def test_inventory_first_access_honors_repository_url_policy(
    monkeypatch, tmp_path, operation, branch, allow_insecure
):
    repo = GitRepository(
        id=uuid4(),
        name="lab-inventory",
        url="http://gitea:3000/netops/inventory.git",
        branch="main",
        allow_insecure_url=allow_insecure,
    )
    db = AsyncMock(spec=AsyncSession)
    db.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=repo))
    cleanup = Mock()
    auth_env = {"GIT_TERMINAL_PROMPT": "0"}
    monkeypatch.setattr(
        platform_services, "resolve_auth_env", AsyncMock(return_value=(auth_env, cleanup))
    )
    monkeypatch.setattr(
        git_transport,
        "get_settings",
        lambda: SimpleNamespace(git_cache_dir=str(tmp_path / "cache"), git_cache_max_size_mb=10),
    )
    cache = git_transport.GitCache()
    transport = git_transport.GitTransport(cache)
    monkeypatch.setattr(platform_services, "get_transport", lambda: transport)
    calls = []

    async def run_git(args, *, cwd, env=None, timeout=None):
        # Keep the real clone URL validation and cache lifecycle; replace only
        # subprocess execution so the regression needs no running Gitea server.
        calls.append(args)
        assert env == auth_env
        if args[0] == "clone":
            dest = Path(args[-1])
            (dest / ".git").mkdir()
            (dest / "inventory.yaml").write_text("devices: []\n")
            return ""
        assert args == ["rev-parse", "HEAD"]
        return "demo-head\n"

    monkeypatch.setattr(git_ops, "_run_git", run_git)
    fetcher = platform_services._GitFetcher(db=db, provider_id="planned-sites", provider_type="git")
    assert cache._read_index() == {}

    if not allow_insecure:
        with pytest.raises(InventoryProviderError) as raised:
            await fetcher.get_workdir(git_repo_id=str(repo.id), branch=branch, operation=operation)
        assert raised.value.envelope.code == ProviderErrorCode.UNAVAILABLE
        assert raised.value.envelope.operation == operation
        assert "URL must start with" in str(raised.value.__cause__)
        assert calls == []
        assert cache._read_index() == {}
        cleanup.assert_called_once_with()
        return

    workdir = await fetcher.get_workdir(
        git_repo_id=str(repo.id), branch=branch, operation=operation
    )
    assert workdir.head_sha == "demo-head"
    assert (Path(workdir.path) / "inventory.yaml").read_text() == "devices: []\n"
    assert calls[0][calls[0].index("--branch") + 1] == (branch or repo.branch)
    cleanup.assert_called_once_with()

    # Subsequent inventory access reuses the cache without a repository-page visit.
    cached = await fetcher.get_workdir(git_repo_id=str(repo.id), branch=branch, operation=operation)
    assert cached == workdir
    assert len(calls) == 2
    assert cleanup.call_count == 2


async def test_locked_inventory_checkout_reads_head_under_lock_and_releases_on_error(
    monkeypatch, tmp_path
):
    from contextlib import asynccontextmanager

    from hegemony_inventory_sdk import GitWorkdir

    state = {"locked": False}
    fetcher = platform_services._GitFetcher(
        db=AsyncMock(), provider_id="git:test", provider_type="git"
    )
    monkeypatch.setattr(
        fetcher,
        "get_workdir",
        AsyncMock(return_value=GitWorkdir(path=str(tmp_path), head_sha="old")),
    )

    @asynccontextmanager
    async def lock(entry):
        state["locked"] = True
        try:
            yield
        finally:
            state["locked"] = False

    async def head(path):
        assert state["locked"]
        return "new"

    monkeypatch.setattr(platform_services.CacheEntry, "lock", lock)
    monkeypatch.setattr(platform_services, "get_head_sha", head)
    with pytest.raises(ValueError, match="parse failed"):
        async with fetcher.locked_workdir(
            git_repo_id=str(uuid4()), branch="main", operation="discover"
        ) as workdir:
            assert state["locked"] and workdir.head_sha == "new"
            Mock(side_effect=ValueError("parse failed"))()
    assert not state["locked"]


async def test_locked_inventory_checkout_failure_is_retryable(monkeypatch, tmp_path):
    from hegemony_inventory_sdk import GitWorkdir

    fetcher = platform_services._GitFetcher(
        db=AsyncMock(), provider_id="git:test", provider_type="git"
    )
    monkeypatch.setattr(
        fetcher,
        "get_workdir",
        AsyncMock(return_value=GitWorkdir(path=str(tmp_path), head_sha="old")),
    )
    monkeypatch.setattr(
        platform_services,
        "get_head_sha",
        AsyncMock(side_effect=TimeoutError("private transport detail")),
    )
    with pytest.raises(InventoryProviderError) as raised:
        async with fetcher.locked_workdir(
            git_repo_id=str(uuid4()), branch="main", operation="discover"
        ):
            pytest.fail("failed checkout must not be handed to the loader")
    assert raised.value.envelope.retryable is True
    assert raised.value.envelope.code == ProviderErrorCode.UNAVAILABLE
    assert "private transport detail" not in str(raised.value.envelope.to_dict())
    assert not tmp_path.with_suffix(".lock").exists()


@pytest.mark.parametrize("error", [TimeoutError("private"), OSError("private")])
async def test_checkout_acquisition_failure_is_retryable(monkeypatch, error):
    fetcher = platform_services._GitFetcher(
        db=AsyncMock(), provider_id="git:test", provider_type="git"
    )
    monkeypatch.setattr(fetcher, "get_workdir", AsyncMock(side_effect=error))
    with pytest.raises(InventoryProviderError) as raised:
        async with fetcher.locked_workdir(
            git_repo_id=str(uuid4()), branch="main", operation="discover"
        ):
            pytest.fail("unavailable checkout was yielded")
    assert raised.value.envelope.retryable is True
    assert raised.value.envelope.code == ProviderErrorCode.UNAVAILABLE
    assert "private" not in str(raised.value.envelope.to_dict())
