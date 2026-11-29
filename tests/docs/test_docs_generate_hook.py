# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ``docs-generate`` pre-commit hook runs when any source of a generated page changes.

Each emitter names its sources (``SOURCES``). A source the hook's ``files``
pattern does not match lets a commit change it without regenerating the pages,
which then only fails later, in ``tests/docs/test_reference_sync.py`` or CI.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from scripts.docs_gen import EMITTER_NAMES
from scripts.docs_gen.cli import load_emitter

REPO_ROOT = Path(__file__).resolve().parents[2]


def _hook_pattern() -> re.Pattern[str]:
    config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    for repo in config["repos"]:
        for hook in repo.get("hooks", []):
            if hook.get("id") == "docs-generate":
                return re.compile(hook["files"].strip())
    raise AssertionError("no docs-generate hook in .pre-commit-config.yaml")


def _sources() -> list[str]:
    sources: set[str] = set()
    for name in EMITTER_NAMES:
        for source in load_emitter(name).SOURCES:
            if "*" in source:
                # A glob stands for the files it matches today.
                sources |= {
                    path.relative_to(REPO_ROOT).as_posix() for path in REPO_ROOT.glob(source)
                }
            else:
                sources.add(source)
    return sorted(sources)


@pytest.mark.parametrize("source", _sources())
def test_the_hook_runs_when_a_source_changes(source: str) -> None:
    assert _hook_pattern().search(source), f"docs-generate hook does not watch {source}"
