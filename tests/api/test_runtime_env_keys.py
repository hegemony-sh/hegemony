# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for /internal/runtime/env-keys POST and DELETE endpoints."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from apps.api.routers.runtime import (
    WorkerEnvKeysReport,
    forget_env_keys,
    report_env_keys,
)
from apps.api.services import env_registry


@pytest.fixture(autouse=True)
def _reset_registry() -> Iterator[None]:
    env_registry.reset_for_tests()
    yield
    env_registry.reset_for_tests()


@pytest.mark.asyncio
async def test_report_env_keys_records_worker() -> None:
    payload = WorkerEnvKeysReport(worker_id="worker-a", keys=["FOO", "BAR"])
    resp = await report_env_keys(payload)
    assert resp.status_code == 204
    reports = env_registry.get_worker_reports()
    assert reports == [("worker-a", ["BAR", "FOO"])]


@pytest.mark.asyncio
async def test_report_env_keys_replaces_previous_snapshot() -> None:
    await report_env_keys(WorkerEnvKeysReport(worker_id="w1", keys=["A", "B"]))
    await report_env_keys(WorkerEnvKeysReport(worker_id="w1", keys=["C"]))
    assert env_registry.get_worker_reports() == [("w1", ["C"])]


@pytest.mark.asyncio
async def test_forget_env_keys_removes_worker() -> None:
    await report_env_keys(WorkerEnvKeysReport(worker_id="w1", keys=["X"]))
    resp = await forget_env_keys("w1")
    assert resp.status_code == 204
    assert env_registry.get_worker_reports() == []


@pytest.mark.asyncio
async def test_forget_env_keys_unknown_worker_is_idempotent() -> None:
    resp = await forget_env_keys("never-registered")
    assert resp.status_code == 204


def test_worker_env_keys_report_rejects_empty_worker_id() -> None:
    with pytest.raises(ValueError):
        WorkerEnvKeysReport(worker_id="", keys=["X"])
