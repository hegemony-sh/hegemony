# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import pytest

from apps.api.services import git_ops
from apps.api.services.sync._shared.errors import StaleRemoteError
from apps.api.services.sync._shared.freshness import check_before_push, check_branch_diverged


@pytest.mark.asyncio
async def test_check_before_push_allows_when_base_sha_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_ls_remote_head(*_args, **_kwargs):
        return "abc"

    monkeypatch.setattr(git_ops, "ls_remote_head", _fake_ls_remote_head)
    result = await check_before_push(
        repo_url="https://example/repo.git",
        branch="main",
        base_sha=None,
        owner_kind="flow",
        owner_id="flow-1",
    )
    assert result == "abc"


@pytest.mark.asyncio
async def test_check_before_push_allows_when_remote_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_ls_remote_head(*_args, **_kwargs):
        return None

    monkeypatch.setattr(git_ops, "ls_remote_head", _fake_ls_remote_head)
    result = await check_before_push(
        repo_url="https://example/repo.git",
        branch="main",
        base_sha="base123",
        owner_kind="flow",
        owner_id="flow-1",
    )
    assert result is None


@pytest.mark.asyncio
async def test_check_before_push_raises_stale_without_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_ls_remote_head(*_args, **_kwargs):
        return "remote456"

    monkeypatch.setattr(git_ops, "ls_remote_head", _fake_ls_remote_head)

    with pytest.raises(StaleRemoteError):
        await check_before_push(
            repo_url="https://example/repo.git",
            branch="main",
            base_sha="base123",
            owner_kind="flow",
            owner_id="flow-1",
            force=False,
        )


@pytest.mark.asyncio
async def test_check_before_push_allows_stale_with_force(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_ls_remote_head(*_args, **_kwargs):
        return "remote456"

    monkeypatch.setattr(git_ops, "ls_remote_head", _fake_ls_remote_head)
    result = await check_before_push(
        repo_url="https://example/repo.git",
        branch="main",
        base_sha="base123",
        owner_kind="flow",
        owner_id="flow-1",
        force=True,
    )
    assert result == "remote456"


@pytest.mark.asyncio
async def test_check_before_push_logs_owner_context(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _fake_ls_remote_head(*_args, **_kwargs):
        return "abc"

    monkeypatch.setattr(git_ops, "ls_remote_head", _fake_ls_remote_head)

    with caplog.at_level("INFO"):
        await check_before_push(
            repo_url="https://example/repo.git",
            branch="main",
            base_sha="abc",
            owner_kind="flow",
            owner_id="flow-42",
        )

    record = next(r for r in caplog.records if r.msg == "config_exchange_freshness_checked")
    assert record.owner_kind == "flow"
    assert record.owner_id == "flow-42"
    assert record.branch == "main"
    assert record.base_sha == "abc"
    assert record.remote_head == "abc"
    assert record.force is False
    assert record.stale is False


def test_check_branch_diverged_no_raise_when_no_intersections() -> None:
    divergence = check_branch_diverged(
        source_head="aaa",
        current_head="bbb",
        branch="main",
        intersecting_paths=[],
    )
    assert divergence.intersecting_paths == ()


def test_check_branch_diverged_no_raise_when_heads_match_with_intersections() -> None:
    divergence = check_branch_diverged(
        source_head="aaa",
        current_head="aaa",
        branch="main",
        intersecting_paths=["flows/x.yaml"],
    )
    assert divergence.intersecting_paths == ("flows/x.yaml",)


def test_check_branch_diverged_raises_only_when_intersections_present() -> None:
    with pytest.raises(StaleRemoteError):
        check_branch_diverged(
            source_head="aaa",
            current_head="bbb",
            branch="main",
            intersecting_paths=["flows/x.yaml"],
        )
