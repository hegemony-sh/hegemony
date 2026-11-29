# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The heartbeat records which build a worker runs and which handlers it carries."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import WorkerHeartbeat
from apps.api.routers.internal import WorkerHeartbeatPayload, worker_heartbeat_internal
from apps.api.services import worker_build
from apps.api.services.worker_build import api_handler_ids
from packages.core.version import BuildInfo, get_build_info


def _payload(**overrides: object) -> WorkerHeartbeatPayload:
    build = get_build_info()
    fields: dict[str, object] = {
        "worker_id": "w-1",
        "host_task_queue": "hegemony-host-w-1",
        "capabilities": ["containers"],
        "version": build.version,
        "build_commit": build.commit,
        "handlers": sorted(api_handler_ids()),
    }
    fields.update(overrides)
    return WorkerHeartbeatPayload.model_validate(fields)


@pytest.fixture(autouse=True)
def _nothing_remembered() -> Iterator[None]:
    """Each test starts as a freshly started API does."""
    worker_build.forget_worker_builds()
    yield
    worker_build.forget_worker_builds()


def _out_of_step_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == "worker_out_of_step"]


@pytest.mark.asyncio
async def test_first_heartbeat_stores_the_build_and_the_handlers(db_session: AsyncSession) -> None:
    await worker_heartbeat_internal(
        _payload(version="1.4.0", build_commit="aaaa111", handlers=["b.two", "a.one", "b.two"]),
        db=db_session,
    )

    row = await db_session.get(WorkerHeartbeat, "w-1")
    assert row is not None
    assert row.version == "1.4.0"
    assert row.build_commit == "aaaa111"
    # Stored sorted and without repeats, so two reports of one set compare equal.
    assert row.handlers_json == ["a.one", "b.two"]


@pytest.mark.asyncio
async def test_a_later_heartbeat_replaces_what_was_stored(db_session: AsyncSession) -> None:
    await worker_heartbeat_internal(_payload(version="1.3.9"), db=db_session)
    await worker_heartbeat_internal(_payload(version="1.4.0", handlers=["a.one"]), db=db_session)

    row = await db_session.get(WorkerHeartbeat, "w-1")
    assert row is not None
    assert row.version == "1.4.0"
    assert row.handlers_json == ["a.one"]


@pytest.mark.asyncio
async def test_a_worker_from_before_these_fields_still_heartbeats(
    db_session: AsyncSession,
) -> None:
    """A rolling upgrade: the API is new, the worker is not yet."""
    old_worker = WorkerHeartbeatPayload(
        worker_id="w-1", host_task_queue="hegemony-host-w-1", capabilities=["containers"]
    )

    await worker_heartbeat_internal(old_worker, db=db_session)

    row = await db_session.get(WorkerHeartbeat, "w-1")
    assert row is not None
    assert row.capabilities_json == ["containers"]
    assert row.version is None
    assert row.build_commit is None
    assert row.handlers_json is None


@pytest.mark.asyncio
async def test_a_worker_in_step_is_not_logged(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="apps.api.services.worker_build"):
        await worker_heartbeat_internal(_payload(), db=db_session)

    assert _out_of_step_warnings(caplog) == []


@pytest.mark.asyncio
async def test_a_worker_out_of_step_is_logged_once_per_change(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Every 15 seconds for as long as nobody upgrades it would bury the log."""
    with caplog.at_level(logging.WARNING, logger="apps.api.services.worker_build"):
        await worker_heartbeat_internal(_payload(version="0.0.0-older"), db=db_session)
        await worker_heartbeat_internal(_payload(version="0.0.0-older"), db=db_session)
        await worker_heartbeat_internal(_payload(version="0.0.0-older"), db=db_session)
        assert len(_out_of_step_warnings(caplog)) == 1

        # It changes, and is still out of step: say so again.
        await worker_heartbeat_internal(_payload(version="0.0.0-other"), db=db_session)
        assert len(_out_of_step_warnings(caplog)) == 2

        # Upgraded: nothing more to say.
        await worker_heartbeat_internal(_payload(), db=db_session)
        assert len(_out_of_step_warnings(caplog)) == 2

    warning = _out_of_step_warnings(caplog)[0]
    assert warning.worker_id == "w-1"  # type: ignore[attr-defined]
    assert warning.worker_version == "0.0.0-older"  # type: ignore[attr-defined]
    assert warning.build_matches is False  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_an_upgraded_api_logs_a_worker_that_reports_what_it_did_before(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API is upgraded first; the worker keeps running and says nothing new.

    Its report equals the stored row, and it was in step a minute ago. It is
    out of step now, and that is the case the log line exists for.
    """
    old_api = BuildInfo(version="1.3.9", commit="aaaa111", build_date="2026-11-01")
    new_api = BuildInfo(version="1.4.0", commit="bbbb222", build_date="2026-11-21")
    worker = _payload(version="1.3.9", build_commit="aaaa111")

    with caplog.at_level(logging.WARNING, logger="apps.api.services.worker_build"):
        monkeypatch.setattr(worker_build, "get_build_info", lambda: old_api)
        await worker_heartbeat_internal(worker, db=db_session)
        assert _out_of_step_warnings(caplog) == []

        # The upgraded API is a new process: it remembers nothing.
        worker_build.forget_worker_builds()
        monkeypatch.setattr(worker_build, "get_build_info", lambda: new_api)
        await worker_heartbeat_internal(worker, db=db_session)
        await worker_heartbeat_internal(worker, db=db_session)

    warnings = _out_of_step_warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].worker_version == "1.3.9"  # type: ignore[attr-defined]
    assert warnings[0].api_version == "1.4.0"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_changed_api_build_is_noticed_without_a_restart(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison is remembered with the API's side of it, not only the worker's."""
    worker = _payload(version="1.3.9", build_commit="aaaa111")
    monkeypatch.setattr(
        worker_build, "get_build_info", lambda: BuildInfo("1.3.9", "aaaa111", "2026-11-01")
    )

    with caplog.at_level(logging.WARNING, logger="apps.api.services.worker_build"):
        await worker_heartbeat_internal(worker, db=db_session)
        monkeypatch.setattr(
            worker_build, "get_build_info", lambda: BuildInfo("1.4.0", "bbbb222", "2026-11-21")
        )
        await worker_heartbeat_internal(worker, db=db_session)

    assert len(_out_of_step_warnings(caplog)) == 1


def test_what_is_remembered_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker id is whatever the caller sends; the memory must not grow with it."""
    monkeypatch.setattr(worker_build, "_MAX_REMEMBERED_WORKERS", 3)
    build = get_build_info()
    handlers = sorted(api_handler_ids())

    for number in range(10):
        worker_build.note_worker_build(f"w-{number}", build.version, build.commit, handlers)

    assert len(worker_build._LAST_COMPARED) <= 3


def test_an_oversized_report_is_trimmed_not_refused() -> None:
    """The heartbeat is the worker's liveness.

    A plugin may register a handler id of any length. Refusing the body for it
    would be retried with the same body forever: the row would go stale and a
    running worker would drop out of assignment.
    """
    handlers = ["ok.one", "h" * 256, "", "ok.two", *[f"h.{n}" for n in range(2100)]]

    payload = _payload(version="v" * 200, build_commit="c" * 200, handlers=handlers)

    assert payload.version == "v" * 64
    assert payload.build_commit == "c" * 64
    assert payload.handlers is not None
    assert payload.handlers[:2] == ["ok.one", "ok.two"]
    assert len(payload.handlers) == 2000
    assert all(0 < len(handler) <= 255 for handler in payload.handlers)


@pytest.mark.asyncio
async def test_a_handler_id_too_long_to_store_reads_as_missing(db_session: AsyncSession) -> None:
    """It is dropped from the report, so the worker is not known to carry it."""
    await worker_heartbeat_internal(_payload(handlers=["ok.one", "h" * 256]), db=db_session)

    row = await db_session.get(WorkerHeartbeat, "w-1")
    assert row is not None
    assert row.handlers_json == ["ok.one"]
