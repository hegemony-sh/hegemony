# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every PostgreSQL-only test module runs in the CI job that has a database.

Those modules skip themselves unless ``HEGEMONY_TEST_DATABASE_URL`` names a
migrated PostgreSQL database, so the main suite (SQLite) always skips them.
Only ci.yml's ``postgres-tests`` job provides one, and its test step runs a
fixed file list. A module missing from that list never runs anywhere, and
nothing turns red: these tests fail instead.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = REPO_ROOT / "tests"
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
JOB = "postgres-tests"
STEP = "PostgreSQL-only tests"
# Checks that the models and the migrations agree; it must run after the
# others so it also sees any table they left behind.
LAST = "tests/db/test_autogenerate_drift_postgresql.py"


def _postgres_only_modules() -> set[str]:
    return {
        path.relative_to(REPO_ROOT).as_posix()
        for path in TESTS_DIR.rglob("test_*.py")
        if path != Path(__file__).resolve()
        and "HEGEMONY_TEST_DATABASE_URL" in path.read_text(encoding="utf-8")
    }


def _step_modules() -> list[str]:
    jobs = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]
    assert JOB in jobs, f"ci.yml lost its {JOB} job"
    steps = [s for s in jobs[JOB]["steps"] if s.get("name") == STEP]
    assert len(steps) == 1, f"expected exactly one {STEP!r} step"
    return re.findall(r"tests/\S+\.py", steps[0]["run"])


def test_every_postgres_only_module_runs_in_ci() -> None:
    modules = _postgres_only_modules()
    assert modules, "found no module that reads HEGEMONY_TEST_DATABASE_URL"
    missing = sorted(modules - set(_step_modules()))
    assert not missing, f"add to the {STEP!r} step in ci.yml: {missing}"


def test_step_names_only_existing_modules_once() -> None:
    listed = _step_modules()
    assert len(listed) == len(set(listed)), f"listed twice: {listed}"
    gone = [module for module in listed if not (REPO_ROOT / module).is_file()]
    assert not gone, f"the {STEP!r} step names missing files: {gone}"


def test_autogenerate_drift_runs_last() -> None:
    assert _step_modules()[-1] == LAST
