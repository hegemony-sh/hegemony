# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: the platform's autogenerate proposes nothing on a migrated database.

``task db:revision`` runs ``alembic revision --autogenerate`` through
``apps/api/alembic/env.py``. On a database at the newest revision, each
operation it proposes is a difference between the models and the migrations.
Every later revision would carry it, and one left in by mistake drops a real
index or makes a duplicate one.

This runs that env.py, with its ``include_object``, against the database
``HEGEMONY_TEST_DATABASE_URL`` names, after ``python -m apps.api.migrate`` ran
on it, and skips otherwise. Autogenerate does not compare an index's method,
operator class or WHERE, so this cannot catch those.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import render_python_code
from alembic.config import Config
from alembic.operations.ops import UpgradeOps

from apps.api import migrate
from packages.core.settings import reset_settings

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: The platform's own revisions and the env.py that ``task db:revision`` runs.
_PLATFORM_ALEMBIC = Path(migrate.__file__).parent / "alembic"

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)


def test_the_platforms_autogenerate_proposes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    proposed: list[UpgradeOps] = []

    def capture(context: Any, revision: Any, directives: list[Any]) -> None:
        proposed.append(directives[0].upgrade_ops)
        directives[:] = []  # write no revision file

    # No ini file: Alembic's logging setup would replace the test run's.
    config = Config()
    config.set_main_option("script_location", str(_PLATFORM_ALEMBIC))
    monkeypatch.setenv("HEGEMONY_DATABASE_URL", _PG_URL)
    reset_settings()
    try:
        # Refuses a database that is not at the newest revision.
        command.revision(
            config, message="drift", autogenerate=True, process_revision_directives=capture
        )
    finally:
        reset_settings()

    assert len(proposed) == 1
    assert proposed[0].is_empty(), (
        "The models and the migrations differ; the next revision would carry:\n"
        + render_python_code(proposed[0])
    )
