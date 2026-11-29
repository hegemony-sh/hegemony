# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Imported permission overrides take effect at once and are audited per entity.

A configuration-exchange import that touches either override family swaps in a
fresh enforcement snapshot instead of waiting for the periodic refresh, and the
per-entity audit map knows both sections.
"""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from apps.api.auth import permissions as permissions_module
from apps.api.routers import config_exchange as cx


def _summary(created: int = 0, updated: int = 0, diffs: list[Any] | None = None) -> Any:
    return SimpleNamespace(created=created, updated=updated, diffs=diffs or [])


def _result(**sections: Any) -> Any:
    base: dict[str, Any] = {
        "permission_overrides": _summary(),
        "permission_action_overrides": _summary(),
        "organizations": None,
    }
    base.update(sections)
    return SimpleNamespace(**base)


class _CacheSpy:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, module: Any, *, outcome: Any) -> None:
        self.refreshes: list[Any] = []

        async def fake_refresh(factory: Any) -> bool:
            self.refreshes.append(factory)
            if isinstance(outcome, BaseException):
                raise outcome
            return bool(outcome)

        monkeypatch.setattr(module, "refresh_permission_overrides_cache", fake_refresh)


class TestImportRefreshesPermissionCache:
    @pytest.mark.asyncio
    async def test_untouched_sections_do_not_refresh(self, monkeypatch):
        spy = _CacheSpy(monkeypatch, cx, outcome=True)
        await cx._refresh_permission_cache_if_changed(_result())
        assert spy.refreshes == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("section", ["permission_overrides", "permission_action_overrides"])
    @pytest.mark.parametrize(
        "summary",
        [_summary(created=1), _summary(updated=1), _summary(diffs=[{"action": "delete"}])],
        ids=["created", "updated", "diff-only"],
    )
    async def test_touched_section_refreshes(self, monkeypatch, section, summary):
        spy = _CacheSpy(monkeypatch, cx, outcome=True)
        await cx._refresh_permission_cache_if_changed(_result(**{section: summary}))
        assert spy.refreshes == [cx.async_session_factory]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", [False, RuntimeError("db down")], ids=["false", "raises"])
    async def test_failed_refresh_keeps_the_previous_snapshot(self, monkeypatch, outcome):
        """Fail closed: a committed restriction is never dropped for the defaults."""
        sentinel = object()
        monkeypatch.setattr(permissions_module, "_overrides_snapshot", sentinel)
        spy = _CacheSpy(monkeypatch, cx, outcome=outcome)
        await cx._refresh_permission_cache_if_changed(
            _result(permission_action_overrides=_summary(updated=1))
        )
        assert len(spy.refreshes) == 1
        assert permissions_module._overrides_snapshot is sentinel

    @pytest.mark.asyncio
    async def test_cancellation_propagates_and_keeps_the_previous_snapshot(self, monkeypatch):
        """CancelledError is not an Exception: it surfaces, and the snapshot in
        force stays in force until the periodic refresh catches up."""
        sentinel = object()
        monkeypatch.setattr(permissions_module, "_overrides_snapshot", sentinel)
        _CacheSpy(monkeypatch, cx, outcome=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await cx._refresh_permission_cache_if_changed(
                _result(permission_overrides=_summary(created=1))
            )
        assert permissions_module._overrides_snapshot is sentinel


def test_override_sections_count_towards_the_import_summary():
    """An import that only changes overrides is a change, not a no-op, and its
    per-entity diffs reach the audit log."""
    diff = {"action": "update", "name": "flow:view", "field_changes": []}
    result = _result(
        permission_overrides=_summary(created=1),
        permission_action_overrides=_summary(updated=1, diffs=[diff]),
    )
    counts, summary, diffs = cx._summarize_import_result(result)
    assert (counts.created, counts.updated) == (1, 1)
    assert summary["permission_overrides"]["created"] == 1
    assert summary["permission_action_overrides"]["updated"] == 1
    assert diffs["permission_action_overrides"] == [diff]


def test_override_sections_are_audited_per_entity():
    """The import audit maps both override sections to the router's resource types."""
    assert cx._AUDIT_RESOURCE_TYPES_BY_SUMMARY["permission_overrides"] == "permission_override"
    assert (
        cx._AUDIT_RESOURCE_TYPES_BY_SUMMARY["permission_action_overrides"]
        == "permission_action_override"
    )
