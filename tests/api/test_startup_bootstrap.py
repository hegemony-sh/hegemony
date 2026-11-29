# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.schemas_config_exchange import ImportResult, ImportSummary
from apps.api.services import startup_bootstrap
from apps.api.services.startup_bootstrap import BOOTSTRAP_ACTOR, run_startup_bootstrap
from apps.api.services.sync.serialization.layouts.single_yaml import parse
from packages.core.enums import PlatformSyncResourceFamily


@dataclass
class _BootstrapStore:
    records: list[dict[str, Any]] = field(default_factory=list)
    applied: bool = False
    imports: int = 0


class _FakeResult:
    """Minimal stand-in for a SQLAlchemy Result over scalar rows."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeDb:
    def __init__(self, *, dialect: str = "sqlite", provider_ids: list[Any] | None = None) -> None:
        self.executed: list[tuple[str, dict[str, Any] | None]] = []
        self.commits = 0
        self.rollbacks = 0
        # Rows returned for the bootstrap inventory-provider SELECT. Tests mutate
        # this from inside `fake_import_single_yaml` to model a provider that
        # only exists once its bundle has been imported.
        self.provider_ids: list[Any] = provider_ids if provider_ids is not None else []
        self._bind = SimpleNamespace(
            dialect=SimpleNamespace(name=dialect),
            url=f"{dialect}+fake://fake/db",
        )

    def get_bind(self):
        return self._bind

    async def execute(self, statement, params: dict[str, Any] | None = None):
        self.executed.append((str(statement), params))
        return _FakeResult(self.provider_ids)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _fake_db() -> AsyncSession:
    return cast(AsyncSession, _FakeDb())


def _site_bundle(name: str) -> str:
    return f"""
schema_version: 2
sites:
  - name: "{name}"
    description: Bootstrap imported site
"""


def _install_marker_fakes(
    monkeypatch: pytest.MonkeyPatch,
) -> _BootstrapStore:
    store = _BootstrapStore()

    async def fake_has_successful_marker(_db) -> bool:
        return store.applied

    async def fake_record_bootstrap_run(_db, **kwargs) -> str:
        store.records.append(kwargs)
        if kwargs["status"] in {"success", "noop"}:
            store.applied = True
        return f"fake-correlation-{len(store.records)}"

    monkeypatch.setattr(
        startup_bootstrap,
        "_has_successful_bootstrap_marker",
        fake_has_successful_marker,
    )
    monkeypatch.setattr(
        startup_bootstrap,
        "_record_bootstrap_run",
        fake_record_bootstrap_run,
    )
    return store


@pytest.mark.asyncio
async def test_startup_bootstrap_missing_or_empty_dir_is_noop(
    tmp_path,
) -> None:
    missing = tmp_path / "missing"
    result = await run_startup_bootstrap(None, bootstrap_dir=missing)

    assert result.status == "empty"

    empty = tmp_path / "empty"
    empty.mkdir()
    result = await run_startup_bootstrap(None, bootstrap_dir=empty)

    assert result.status == "empty"


@pytest.mark.asyncio
async def test_startup_bootstrap_imports_once_and_records_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "10-sites.yaml").write_text(_site_bundle("Bootstrap HQ"), encoding="utf-8")

    async def fake_import_single_yaml(
        request,
        _db,
        *,
        created_by,
        post_commit_actions,
        force_schedule_disabled,
        pending_default_targets,
        allow_host_access,
    ):
        store.imports += 1
        assert request.yaml_content == _site_bundle("Bootstrap HQ")
        assert created_by == BOOTSTRAP_ACTOR
        assert post_commit_actions == []
        assert allow_host_access is True
        assert force_schedule_disabled is True
        assert pending_default_targets == {}
        return ImportResult(success=True, sites=ImportSummary(created=1))

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)

    result = await run_startup_bootstrap(_fake_db(), bootstrap_dir=tmp_path)

    assert result.status == "applied"
    assert store.imports == 1
    assert len(store.records) == 1
    marker = store.records[0]
    assert marker["status"] == "success"
    assert marker["counts"].created == 1
    assert marker["files"] == [
        {"name": "10-sites.yaml", "bytes": len(_site_bundle("Bootstrap HQ").encode("utf-8"))}
    ]
    assert marker["content_sha256"] == result.content_sha256

    result = await run_startup_bootstrap(_fake_db(), bootstrap_dir=tmp_path)

    assert result.status == "skipped"
    assert store.imports == 1
    assert len(store.records) == 1


@pytest.mark.asyncio
async def test_startup_bootstrap_failed_import_retries_on_next_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _install_marker_fakes(monkeypatch)
    bundle_file = tmp_path / "10-sites.yaml"
    bundle_file.write_text(
        """
schema_version: 2
sites:
  - description: Missing required name
""",
        encoding="utf-8",
    )

    async def fake_import_single_yaml(
        request,
        _db,
        *,
        created_by,
        post_commit_actions,
        force_schedule_disabled,
        pending_default_targets,
        allow_host_access,
    ):
        store.imports += 1
        assert created_by == BOOTSTRAP_ACTOR
        assert post_commit_actions == []
        assert force_schedule_disabled is True
        if "Missing required name" in request.yaml_content:
            return ImportResult(
                success=False,
                sites=ImportSummary(errors=["site '<unknown>': Missing required name"]),
            )
        return ImportResult(success=True, sites=ImportSummary(created=1))

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)

    with pytest.raises(RuntimeError, match="Instance bootstrap import failed"):
        await run_startup_bootstrap(_fake_db(), bootstrap_dir=tmp_path)

    assert [row["status"] for row in store.records] == ["failed"]
    assert store.applied is False

    bundle_file.write_text(_site_bundle("Retry HQ"), encoding="utf-8")
    result = await run_startup_bootstrap(_fake_db(), bootstrap_dir=tmp_path)

    assert result.status == "applied"
    assert store.imports == 2
    assert [row["status"] for row in store.records] == ["failed", "success"]


@pytest.mark.asyncio
async def test_startup_bootstrap_can_preserve_enabled_schedules(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "10-sites.yaml").write_text(_site_bundle("Bootstrap HQ"), encoding="utf-8")

    async def fake_import_single_yaml(
        _request,
        _db,
        *,
        created_by,
        post_commit_actions,
        force_schedule_disabled,
        pending_default_targets,
        allow_host_access,
    ):
        store.imports += 1
        assert created_by == BOOTSTRAP_ACTOR
        assert post_commit_actions == []
        assert force_schedule_disabled is False
        return ImportResult(success=True, schedules=ImportSummary(created=1))

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)

    result = await run_startup_bootstrap(
        _fake_db(),
        bootstrap_dir=tmp_path,
        enable_schedules=True,
    )

    assert result.status == "applied"
    assert store.imports == 1
    assert store.records[0]["counts"].created == 1


@pytest.mark.asyncio
async def test_startup_bootstrap_warning_only_failure_records_failed_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "10-invalid.yaml").write_text("schema_version: 99\n", encoding="utf-8")

    async def fake_import_single_yaml(*_args, **_kwargs) -> ImportResult:
        return ImportResult(
            success=False,
            warnings=["Unsupported schema version: 99 (supported: [2])"],
        )

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)

    with pytest.raises(RuntimeError, match="Unsupported schema version"):
        await run_startup_bootstrap(_fake_db(), bootstrap_dir=tmp_path)

    assert store.records[0]["status"] == "failed"
    assert store.records[0]["errors"] == [
        "10-invalid.yaml: Unsupported schema version: 99 (supported: [2])"
    ]


@pytest.mark.asyncio
async def test_startup_bootstrap_concurrent_attempts_are_serialized(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "10-sites.yaml").write_text(_site_bundle("Concurrent HQ"), encoding="utf-8")

    async def fake_import_single_yaml(*_args, **_kwargs) -> ImportResult:
        store.imports += 1
        await asyncio.sleep(0.01)
        return ImportResult(success=True, sites=ImportSummary(created=1))

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)

    async def run_one() -> str:
        result = await run_startup_bootstrap(_fake_db(), bootstrap_dir=tmp_path)
        return result.status

    statuses = await asyncio.gather(run_one(), run_one())

    assert sorted(statuses) == ["applied", "skipped"]
    assert store.imports == 1
    assert len(store.records) == 1


@pytest.mark.asyncio
async def test_startup_bootstrap_failed_import_skips_secret_sync_and_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A failed import must stay uncommitted so the failure path can roll it back.

    Regression: the secret post-commit step used to `db.commit()` before checking
    `result.success`, durably persisting a partial import that bootstrap then
    reported as failed.
    """
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "10-sites.yaml").write_text(_site_bundle("Partial HQ"), encoding="utf-8")

    async def fake_import_single_yaml(*_args, **kwargs) -> ImportResult:
        store.imports += 1
        kwargs["post_commit_actions"].append(object())
        return ImportResult(
            success=False,
            sites=ImportSummary(created=1, errors=["site 'x': invalid"]),
        )

    synced: list[Any] = []

    async def fake_run_secret_backend_syncs(_db, actions) -> None:
        synced.extend(actions)

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)
    monkeypatch.setattr(
        startup_bootstrap, "run_secret_backend_syncs", fake_run_secret_backend_syncs
    )

    db = _FakeDb()
    with pytest.raises(RuntimeError, match="Instance bootstrap import failed"):
        await run_startup_bootstrap(cast(AsyncSession, db), bootstrap_dir=tmp_path)

    assert synced == []
    assert db.rollbacks == 1
    # Only the failed-run marker commit; nothing committed the partial import.
    assert db.commits == 1
    assert [row["status"] for row in store.records] == ["failed"]


@pytest.mark.asyncio
async def test_startup_bootstrap_later_bundle_failure_keeps_earlier_bundle_durable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Pin the cross-bundle semantics: earlier successful bundles stay committed.

    Bundles import in lexical order without fail-fast. A successful bundle with
    secret post-commit actions commits durably (metadata plus backend sync)
    before later bundles run; a later failure rolls back only its own work and
    records a failed run, so the retry on next startup converges via upserts.
    """
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "10-ok.yaml").write_text(_site_bundle("Durable HQ"), encoding="utf-8")
    (tmp_path / "20-bad.yaml").write_text(_site_bundle("Failing HQ"), encoding="utf-8")

    async def fake_import_single_yaml(request, _db, **kwargs) -> ImportResult:
        store.imports += 1
        if "Durable HQ" in request.yaml_content:
            kwargs["post_commit_actions"].append(object())
            return ImportResult(success=True, sites=ImportSummary(created=1))
        return ImportResult(
            success=False,
            sites=ImportSummary(errors=["site 'Failing HQ': invalid"]),
        )

    synced: list[Any] = []

    async def fake_run_secret_backend_syncs(_db, actions) -> None:
        synced.extend(actions)

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)
    monkeypatch.setattr(
        startup_bootstrap, "run_secret_backend_syncs", fake_run_secret_backend_syncs
    )

    db = _FakeDb()
    with pytest.raises(RuntimeError, match="Instance bootstrap import failed"):
        await run_startup_bootstrap(cast(AsyncSession, db), bootstrap_dir=tmp_path)

    # Both bundles were attempted (no fail-fast across bundles).
    assert store.imports == 2
    # The successful bundle's secret action was synced and committed durably:
    # metadata commit + per-action commit, then the failed-run marker commit.
    assert len(synced) == 1
    assert db.commits == 3
    # Only the failing bundle's work was rolled back.
    assert db.rollbacks == 1
    assert [row["status"] for row in store.records] == ["failed"]
    assert store.applied is False


def _provider_bundle() -> str:
    return "schema_version: 2\n# 05-inventory-marker\n"


def _fake_sync_result(added: int = 15) -> SimpleNamespace:
    return SimpleNamespace(
        status="ok",
        counts=SimpleNamespace(items_added=added, items_updated=0, items_stale=0, items_restored=0),
        duration_ms=1,
    )


@pytest.mark.asyncio
async def test_startup_bootstrap_syncs_provider_after_its_bundle_before_later_bundle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """An enabled provider is synced between its own bundle and a later one.

    This is what lets a git inventory provider imported in an early bundle have
    its devices present before a later bundle's flows import — so flow
    preselected default targets resolve to real device ids. The provider is
    synced exactly once (the `startup` trigger), after its bundle and before the
    next bundle imports.
    """
    _install_marker_fakes(monkeypatch)
    (tmp_path / "05-inventory.yaml").write_text(_provider_bundle(), encoding="utf-8")
    (tmp_path / "10-flows.yaml").write_text(_site_bundle("Flows HQ"), encoding="utf-8")

    events: list[str] = []

    async def fake_import_single_yaml(request, _db, **_kwargs) -> ImportResult:
        if "05-inventory-marker" in request.yaml_content:
            events.append("import:05")
            # The provider only becomes visible once its bundle is imported.
            _db.provider_ids.append("prov-1")
            return ImportResult(success=True, inventory_providers=ImportSummary(created=1))
        events.append("import:10")
        return ImportResult(success=True, sites=ImportSummary(created=1))

    calls: list[tuple[str, str]] = []

    async def fake_run_provider_sync(_db, *, provider_id, trigger_source) -> SimpleNamespace:
        events.append(f"sync:{provider_id}")
        calls.append((provider_id, trigger_source))
        return _fake_sync_result()

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)
    monkeypatch.setattr(startup_bootstrap, "run_provider_sync", fake_run_provider_sync)

    db = _FakeDb()
    result = await run_startup_bootstrap(cast(AsyncSession, db), bootstrap_dir=tmp_path)

    assert result.status == "applied"
    # Synced once, via the startup trigger, and never re-attempted for later bundles.
    assert calls == [("prov-1", "startup")]
    # Ordering: provider bundle → its sync → the flows bundle.
    assert events == ["import:05", "sync:prov-1", "import:10"]


@pytest.mark.asyncio
async def test_startup_bootstrap_provider_sync_failure_is_non_fatal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A provider sync failure is a warning, never a bootstrap failure."""
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "05-inventory.yaml").write_text(_provider_bundle(), encoding="utf-8")

    async def fake_import_single_yaml(request, _db, **_kwargs) -> ImportResult:
        _db.provider_ids.append("prov-x")
        return ImportResult(success=True, inventory_providers=ImportSummary(created=1))

    async def failing_sync(_db, *, provider_id, trigger_source) -> SimpleNamespace:
        raise RuntimeError("git remote unreachable")

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)
    monkeypatch.setattr(startup_bootstrap, "run_provider_sync", failing_sync)

    db = _FakeDb()
    result = await run_startup_bootstrap(cast(AsyncSession, db), bootstrap_dir=tmp_path)

    # Bootstrap still succeeds; the failure is surfaced as a warning.
    assert result.status == "applied"
    warnings = store.records[0]["warnings"]
    failures = [w for w in warnings if "prov-x" in w and "sync failed" in w]
    # Attempted after its bundle and once more after the last bundle; each
    # best-effort attempt rolled back only its own partial work.
    assert len(failures) == 2
    assert db.rollbacks == 2


@pytest.mark.asyncio
async def test_startup_bootstrap_failure_recording_errors_do_not_mask_import_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _install_marker_fakes(monkeypatch)
    (tmp_path / "10-sites.yaml").write_text(_site_bundle("Failing HQ"), encoding="utf-8")

    async def fake_import_single_yaml(*_args, **_kwargs) -> ImportResult:
        raise RuntimeError("import exploded")

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)

    db = _FakeDb()

    async def failing_commit() -> None:
        raise ConnectionError("database gone away")

    db.commit = failing_commit  # type: ignore[method-assign]

    # The commit that records the failed run raises too; the original import
    # error must still be what aborts startup.
    with pytest.raises(RuntimeError, match="import exploded"):
        await run_startup_bootstrap(cast(AsyncSession, db), bootstrap_dir=tmp_path)


def test_single_yaml_parse_disables_schedules_unless_explicitly_allowed() -> None:
    yaml_content = b"""
schema_version: 2
schedules:
  - name: nightly-check
    flow: Demo Flow
    schedule_type: recurring
    cron_expression: "0 2 * * *"
    timezone: UTC
    enabled: true
"""

    disabled = parse(yaml_content)
    enabled = parse(yaml_content, force_schedule_disabled=False)

    assert disabled[PlatformSyncResourceFamily.SCHEDULE][0]["status"] == "disabled"
    assert enabled[PlatformSyncResourceFamily.SCHEDULE][0]["status"] == "active"


class _FakeLockConnection:
    def __init__(self, sink: list[tuple[str, dict[str, Any] | None]]) -> None:
        self._sink = sink

    async def execute(self, statement, params: dict[str, Any] | None = None):
        self._sink.append((str(statement), params))
        return None


class _FakeLockConnectionCM:
    def __init__(self, sink: list[tuple[str, dict[str, Any] | None]]) -> None:
        self._sink = sink

    async def __aenter__(self) -> _FakeLockConnection:
        return _FakeLockConnection(self._sink)

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _FakeLockEngine:
    """Stand-in for `create_async_engine(url, ...)` that records lock statements."""

    def __init__(self, url: Any, **kwargs: Any) -> None:
        self.url = url
        self.kwargs = kwargs
        self.disposed = False
        self.sink: list[tuple[str, dict[str, Any] | None]] = []

    def connect(self) -> _FakeLockConnectionCM:
        return _FakeLockConnectionCM(self.sink)

    async def dispose(self) -> None:
        self.disposed = True


@pytest.mark.asyncio
async def test_startup_bootstrap_uses_postgres_advisory_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDb(dialect="postgresql")
    lock_engines: list[_FakeLockEngine] = []

    def fake_create_async_engine(url: Any, **kwargs: Any) -> _FakeLockEngine:
        engine = _FakeLockEngine(url, **kwargs)
        lock_engines.append(engine)
        return engine

    monkeypatch.setattr(startup_bootstrap, "create_async_engine", fake_create_async_engine)

    async with startup_bootstrap._bootstrap_lock(cast(AsyncSession, db)):
        pass

    # The lock/unlock must go through the dedicated connection, not the session.
    assert db.executed == []
    # The lock engine must be a separate, minimally-sized pool so it can never
    # compete with the session for a connection from the app's main pool.
    assert lock_engines[0].kwargs == {"pool_size": 1, "max_overflow": 0}
    assert lock_engines[0].disposed is True
    statements = [statement for statement, _params in lock_engines[0].sink]
    assert statements == [
        "SELECT pg_advisory_lock(:lock_key)",
        "SELECT pg_advisory_unlock(:lock_key)",
    ]


@pytest.mark.asyncio
async def test_startup_bootstrap_retries_a_failed_provider_sync_after_the_last_bundle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A provider that failed after its own bundle gets one more try at the end.

    The canonical case: bundle 05 declares a provider whose token ref points at
    a secret bundle 10 defines. The first sync fails, the flows bundle still
    imports, and the final pass finds the secret in place.
    """
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "05-inventory.yaml").write_text(_provider_bundle(), encoding="utf-8")
    (tmp_path / "10-secrets.yaml").write_text(_site_bundle("Secrets HQ"), encoding="utf-8")

    events: list[str] = []

    async def fake_import_single_yaml(request, _db, **_kwargs) -> ImportResult:
        if "05-inventory-marker" in request.yaml_content:
            events.append("import:05")
            _db.provider_ids.append("prov-1")
            return ImportResult(success=True, inventory_providers=ImportSummary(created=1))
        events.append("import:10")
        return ImportResult(success=True, sites=ImportSummary(created=1))

    outcomes = iter(["error", "ok"])

    async def fake_run_provider_sync(_db, *, provider_id, trigger_source) -> SimpleNamespace:
        status = next(outcomes)
        events.append(f"sync:{provider_id}:{status}")
        result = _fake_sync_result()
        result.status = status
        return result

    monkeypatch.setattr(startup_bootstrap, "import_single_yaml", fake_import_single_yaml)
    monkeypatch.setattr(startup_bootstrap, "run_provider_sync", fake_run_provider_sync)

    db = _FakeDb()
    result = await run_startup_bootstrap(cast(AsyncSession, db), bootstrap_dir=tmp_path)

    assert result.status == "applied"
    assert events == ["import:05", "sync:prov-1:error", "import:10", "sync:prov-1:ok"]
    warnings = store.records[0]["warnings"]
    assert [w for w in warnings if "sync finished with status error" in w] == [
        "inventory provider prov-1: sync finished with status error"
    ]


_LAB_FLOW = "Net: Wait for OSPF convergence"


def _lab_flow_bundle(names: list[str]) -> str:
    """A bundle with one flow whose required ``targets`` field defaults to ``names``."""
    import yaml

    definition = {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {"id": "done", "type": "terminal", "name": "Done", "terminal_status": "success"},
            ],
            "edges": [{"id": "e", "source": "start:start", "target": "done"}],
        },
        "form": {
            "nodes": [
                {
                    "id": "f_targets",
                    "kind": "field",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {
                        "field_id": "targets",
                        "field_type": "inventory.device",
                        "label": "Routers",
                        "required": True,
                        "config": {"role": "targets", "multiple": True},
                        "default_value": names,
                    },
                }
            ],
            "edges": [],
        },
    }
    return yaml.safe_dump(
        {"schema_version": 2, "flows": [{"name": _LAB_FLOW, "definition": definition}]}
    )


async def _lab_flow(db: AsyncSession):
    from sqlalchemy import select

    from apps.api.models import FlowDefinition

    return (
        await db.execute(select(FlowDefinition).where(FlowDefinition.name == _LAB_FLOW))
    ).scalar_one()


def _targets_default(flow) -> list[str]:
    return flow.definition_json["form"]["nodes"][0]["data"]["default_value"]


_LAB_IMPORT_WARNING = (
    f"Flow '{_LAB_FLOW}': default targets of field 'targets' name devices that do not "
    "exist, or that match more than one device: {names}; the field was imported without them."
)


@pytest.mark.asyncio
async def test_startup_bootstrap_resolves_flow_default_targets_after_the_provider_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    db_session,
) -> None:
    """A flow imported before its provider's devices exist gets its defaults at the end.

    A provider syncs only after the bundle that declares it, so a flow in that
    same bundle imports first and its default targets name devices that are
    not there yet. The pass after the last provider sync resolves them and
    commits the flow again, so a run no longer finds its required targets
    empty.
    """
    from sqlalchemy import select

    from apps.api.models import Device

    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "05-lab.yaml").write_text(_lab_flow_bundle(["lab-r1", "lab-r2"]), encoding="utf-8")

    async def fake_provider_sync(db, *, attempted, warnings, retry=None) -> list[str]:
        if retry is None and "lab-inventory" not in attempted:
            attempted.add("lab-inventory")
            db.add_all(
                [
                    Device(name="lab-r1", mgmt_host="192.0.2.1"),
                    Device(name="lab-r2", mgmt_host="192.0.2.2"),
                ]
            )
            await db.commit()
        return []

    monkeypatch.setattr(
        startup_bootstrap, "_sync_bootstrap_inventory_providers", fake_provider_sync
    )

    result = await run_startup_bootstrap(db_session, bootstrap_dir=tmp_path)

    assert result.status == "applied"
    flow = await _lab_flow(db_session)
    ids = {row.name: str(row.id) for row in (await db_session.execute(select(Device))).scalars()}
    assert _targets_default(flow) == [ids["lab-r1"], ids["lab-r2"]]
    # Committed again, so runs (which read the committed version) see it.
    assert flow.committed_version == 2
    assert store.records[0]["warnings"] == [
        _LAB_IMPORT_WARNING.format(names="lab-r1, lab-r2"),
        f"Flow '{_LAB_FLOW}': default targets of field 'targets' resolved after the "
        "inventory sync: lab-r1, lab-r2",
    ]


@pytest.mark.asyncio
async def test_startup_bootstrap_reports_default_targets_still_missing_after_the_last_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    db_session,
) -> None:
    """A provider that never syncs leaves the names out, and bootstrap says so."""
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "10-flows.yaml").write_text(_lab_flow_bundle(["lab-r1"]), encoding="utf-8")

    result = await run_startup_bootstrap(db_session, bootstrap_dir=tmp_path)

    assert result.status == "applied"
    flow = await _lab_flow(db_session)
    assert _targets_default(flow) == []
    assert flow.committed_version == 1
    assert store.records[0]["warnings"] == [
        _LAB_IMPORT_WARNING.format(names="lab-r1"),
        f"Flow '{_LAB_FLOW}': default targets of field 'targets' still name devices "
        "that do not exist after the final inventory sync: lab-r1",
    ]


@pytest.mark.asyncio
async def test_startup_bootstrap_default_target_resolution_failure_is_non_fatal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    db_session,
) -> None:
    """A failed late resolution is a warning; the imported flow stays durable."""
    store = _install_marker_fakes(monkeypatch)
    (tmp_path / "10-flows.yaml").write_text(_lab_flow_bundle(["lab-r1"]), encoding="utf-8")

    async def failing_resolution(*_args, **_kwargs):
        raise RuntimeError("inventory exploded")

    monkeypatch.setattr(startup_bootstrap, "resolve_late_default_targets", failing_resolution)

    result = await run_startup_bootstrap(db_session, bootstrap_dir=tmp_path)

    assert result.status == "applied"
    assert (
        f"Flow '{_LAB_FLOW}': resolving default targets again failed (inventory exploded)"
        in store.records[0]["warnings"]
    )
    assert _targets_default(await _lab_flow(db_session)) == []


@pytest.mark.asyncio
async def test_startup_bootstrap_imports_container_host_access_options(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    db_session,
) -> None:
    """The mounted bundles come from whoever deploys the instance, an admin at least.

    An interactive import takes ``privileged`` and the other host-access
    options only from an admin; bootstrap keeps them as written.
    """
    import yaml
    from sqlalchemy import select

    from apps.api.models import FlowDefinition

    _install_marker_fakes(monkeypatch)
    step = {
        "id": "s",
        "type": "step",
        "name": "Lab",
        "handler": "container.run",
        "params": {"image": "docker:cli", "privileged": True},
    }
    definition = {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                step,
                {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "s"},
                {"source": "s", "source_outcome": "success", "target": "end"},
            ],
        }
    }
    (tmp_path / "10-lab.yaml").write_text(
        yaml.safe_dump(
            {"schema_version": 2, "flows": [{"name": "Lab Flow", "definition": definition}]}
        ),
        encoding="utf-8",
    )

    result = await run_startup_bootstrap(db_session, bootstrap_dir=tmp_path)

    assert result.status == "applied"
    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Lab Flow"))
    ).scalar_one()
    stored = next(node for node in flow.definition_json["graph"]["nodes"] if node["id"] == "s")
    assert stored["params"]["privileged"] is True
