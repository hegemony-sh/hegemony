# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Alembic revision graph must stay linear.

Two branches that each add "the next" migration off the same parent leave two
heads, and ``alembic upgrade head`` then refuses to run on every deployment.
The integration suite never notices (it builds the schema from the models), so
this guards the graph itself.
"""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_single_head() -> None:
    config = Config(str(REPO_ROOT / "apps/api/alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "apps/api/alembic"))
    config.set_main_option("path_separator", "os")
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1, f"multiple Alembic heads: {heads}"
