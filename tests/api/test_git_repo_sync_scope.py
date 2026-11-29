# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The repository sync endpoint must forward the request's flow scope.

Regression for the dropped-parameter bug the plugin documentation work
surfaced: ``flow.git_sync`` (and the API schema) declared ``flow_ids``, the
service fully supports it, but the router never passed it on - so a scoped
sync silently synced everything.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from apps.api.routers import git_repositories as router_module
from apps.api.schemas import GitRepositorySyncRequest


class _FakeResult:
    def __init__(self, repo: object) -> None:
        self._repo = repo

    def scalar_one_or_none(self) -> object:
        return self._repo


class _FakeDb:
    def __init__(self, repo: object) -> None:
        self._repo = repo
        # The handler records the sync in the audit log on this session.
        self.info: dict[str, Any] = {}
        self.added: list[Any] = []
        self.commits = 0

    async def execute(self, _query: object) -> _FakeResult:
        return _FakeResult(self._repo)

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_sync_forwards_flow_ids_to_the_service(monkeypatch) -> None:
    repo_id = uuid4()
    scoped = [uuid4(), uuid4()]
    captured: dict[str, Any] = {}

    async def fake_sync(_db: object, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "ok": True,
            "git_repo_id": repo_id,
            "results": [],
            "summary": {"total": 0},
        }

    monkeypatch.setattr(router_module, "sync_repo_from_git", fake_sync)

    db = _FakeDb(SimpleNamespace(id=repo_id, name="repo", deleted_at=None, org_id=None))
    response = await router_module.sync_git_repository(
        repo_id=repo_id,
        request=GitRepositorySyncRequest(flow_ids=scoped),
        principal=SimpleNamespace(sub="tester", username="tester", has_role=lambda _role: False),
        db=db,
    )

    assert response.ok is True
    assert captured["flow_ids"] == scoped
    # An operator's pull may not add container host-access options.
    assert captured["allow_host_access"] is False
    # The repository-wide sync leaves one summary entry on the repository.
    assert [entry.event_type for entry in db.added] == ["entity.git_pulled"]
    assert db.added[0].details_json["flow_ids"] == [str(flow_id) for flow_id in scoped]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_an_admin_sync_may_add_host_access_options(monkeypatch) -> None:
    repo_id = uuid4()
    captured: dict[str, Any] = {}

    async def fake_sync(_db: object, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "git_repo_id": repo_id, "results": [], "summary": {"total": 0}}

    monkeypatch.setattr(router_module, "sync_repo_from_git", fake_sync)

    db = _FakeDb(SimpleNamespace(id=repo_id, name="repo", deleted_at=None, org_id=None))
    await router_module.sync_git_repository(
        repo_id=repo_id,
        request=GitRepositorySyncRequest(),
        principal=SimpleNamespace(
            sub="admin", username="admin", has_role=lambda role: role == "admin"
        ),
        db=db,
    )

    assert captured["allow_host_access"] is True
