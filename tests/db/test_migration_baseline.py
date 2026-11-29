# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform's migration chain starts at the 1.0.0 baseline; what the migrate command does about it.

No server needed (``tests/db/test_migration_baseline_postgresql.py`` runs the real
thing): the check of a database's revision, and the command's wiring around it on
a SQLite file with ``alembic_version`` in it.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.script import ScriptDirectory

from apps.api import migrate
from apps.api.migrate import (
    BASELINE_REVISION,
    UnsupportedRevision,
    check_platform_revision,
    known_revisions,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Revisions of the chains the baseline replaced. None of them is this chain's, so the
#: command refuses a database at any of them instead of passing it off as current.
_REPLACED_REVISIONS = (
    # The release candidates' chain. Its first revision's id is the one the baseline
    # must not reuse: a database there lacks what 002 to 004 added.
    "001_baseline",
    "002_add_run_status_waiting_window",
    "003_add_permission_step_up_overrides",
    "004_add_platform_setting_overrides",
    # The internal chain before them.
    "001_initial",
    "084_trusted_cas",
    "085_rename_interface_graph_to_form",
)


def test_the_chain_starts_at_the_baseline() -> None:
    script = ScriptDirectory.from_config(migrate._alembic_config())  # noqa: SLF001
    assert script.get_bases() == [BASELINE_REVISION]
    assert not set(_REPLACED_REVISIONS) & known_revisions()


@pytest.mark.parametrize("current", [[], [BASELINE_REVISION]])
def test_an_empty_database_or_one_on_the_chain_passes(current: list[str]) -> None:
    check_platform_revision(current, known_revisions())


@pytest.mark.parametrize(
    "current",
    [
        *([revision] for revision in _REPLACED_REVISIONS),
        ["999_from_a_newer_version"],
        # Two revisions: not a database this chain left.
        ["004_add_platform_setting_overrides", BASELINE_REVISION],
    ],
)
def test_any_other_revision_is_refused(current: list[str]) -> None:
    with pytest.raises(UnsupportedRevision, match="does not have") as refused:
        check_platform_revision(current, known_revisions())
    assert (
        "Databases created before 1.0.0 are not supported: start from an empty database"
    ) in str(refused.value)


class _Calls:
    """What the command ran, in order, in place of Alembic and the extensions."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, database: Path) -> None:
        self.calls: list[str] = []
        url = f"sqlite+aiosqlite:///{database}"
        monkeypatch.setattr(migrate, "get_settings", lambda: SimpleNamespace(database_url=url))
        monkeypatch.setattr(migrate, "upgrade_platform", lambda: self.calls.append("upgrade"))
        monkeypatch.setattr(migrate, "refused_extensions", lambda: [])

        async def extensions(connection: object) -> tuple[list[object], dict[str, str]]:
            self.calls.append("extensions")
            return [], {}

        monkeypatch.setattr(migrate, "upgrade_extensions_locked", extensions)


def _database_at(path: Path, *revisions: str) -> Path:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(255) NOT NULL)")
        connection.executemany(
            "INSERT INTO alembic_version VALUES (?)", [(revision,) for revision in revisions]
        )
        connection.commit()
    return path


def test_the_command_upgrades_a_database_without_a_version_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _Calls(monkeypatch, tmp_path / "empty.db")

    assert migrate.main([]) == 0
    assert run.calls == ["upgrade", "extensions"]


def test_the_command_refuses_any_other_revision_and_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = _Calls(
        monkeypatch, _database_at(tmp_path / "other.db", "004_add_platform_setting_overrides")
    )

    assert migrate.main([]) == 1
    assert run.calls == []
    refusal = capsys.readouterr().err
    assert (
        "revision '004_add_platform_setting_overrides', which this version of Hegemony does not have"
        in refusal
    )
    assert "start from an empty database" in refusal


def test_only_the_retention_path_lifts_the_audit_trigger() -> None:
    """The bypass setting of the append-only ``audit_logs`` trigger is a maintenance affordance.

    Application code other than the retention path in ``apps/api/audit.py`` must not set it:
    a call site that does would defeat the trigger. Revisions under
    ``apps/api/alembic/versions/`` are not scanned. The baseline names the setting, and a
    later data migration that has to touch ``audit_logs`` sets it, as
    ``docs/development/migrations.md`` tells it to; the guard is about call sites in the
    application.
    """
    revisions = REPO_ROOT / "apps" / "api" / "alembic" / "versions"
    hits = [
        str(path.relative_to(REPO_ROOT))
        for path in sorted((REPO_ROOT / "apps").rglob("*.py"))
        if revisions not in path.parents
        and "hegemony.audit_maintenance" in path.read_text(encoding="utf-8")
    ]
    assert hits == ["apps/api/audit.py"], hits
