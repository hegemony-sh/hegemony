# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Loader and matching helpers for ``docs/docs-map.yaml``.

Shared by the completeness meta-test (:mod:`tests.docs.test_docs_map`) and the
PR freshness gate (``scripts/check-docs-freshness.py``) so both consumers use
identical glob semantics: :func:`fnmatch.fnmatch`, where ``*`` matches across
``/``.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import yaml

from scripts.docs_gen.common import REPO_ROOT

DOCS_MAP_PATH = REPO_ROOT / "docs/docs-map.yaml"


@dataclass(frozen=True)
class MappedEntry:
    """One enforceable docs-map entry (a UI route or a backend subsystem)."""

    key: str
    docs: tuple[str, ...]
    watch: tuple[str, ...]
    reason: str = ""

    @property
    def opted_out(self) -> bool:
        """True for ``docs: none`` entries (no freshness enforcement)."""
        return not self.docs


def load_docs_map(path: Path | None = None) -> dict[str, Any]:
    """Parse the docs-map YAML file."""
    map_path = path or DOCS_MAP_PATH
    data = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{map_path}: docs-map root must be a mapping")
    return data


def _as_list(value: Any, key: str, field: str) -> list[str]:
    """Coerce a YAML scalar to a one-element list; reject other shapes loudly.

    Without this, ``docs: docs/foo.md`` (scalar instead of list) would be
    iterated character by character and fail far from the actual mistake.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        if not all(isinstance(item, str) for item in value):
            raise ValueError(f"{key}: '{field}' must be a string or a list of strings")
        return list(value)
    raise ValueError(f"{key}: '{field}' must be a string or a list of strings")


def _to_entry(raw: dict[str, Any], key: str) -> MappedEntry:
    docs_value = raw.get("docs")
    if docs_value == "none" or docs_value is None:
        return MappedEntry(key=key, docs=(), watch=(), reason=str(raw.get("reason") or ""))
    watch = _as_list(raw.get("watch"), key, "watch")
    if raw.get("page"):
        watch.append(str(raw["page"]))
    return MappedEntry(key=key, docs=tuple(_as_list(docs_value, key, "docs")), watch=tuple(watch))


def iter_entries(data: dict[str, Any]) -> list[MappedEntry]:
    """Return all route and subsystem entries as :class:`MappedEntry` objects."""
    entries: list[MappedEntry] = []
    for raw in data.get("ui_routes") or []:
        entries.append(_to_entry(raw, key=f"route:{raw['route']}"))
    for raw in data.get("subsystems") or []:
        entries.append(_to_entry(raw, key=f"subsystem:{raw['id']}"))
    return entries


def matches_any(path: str, globs: tuple[str, ...] | list[str]) -> bool:
    """True when a repo-relative path matches any docs-map glob."""
    return any(fnmatch(path, glob) for glob in globs)


def tracked_files() -> list[str]:
    """List git-tracked repo-relative paths."""
    out = subprocess.run(
        ["git", "ls-files"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [line for line in out.splitlines() if line]
