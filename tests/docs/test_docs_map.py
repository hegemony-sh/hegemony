# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Completeness meta-test for ``docs/docs-map.yaml``.

Keeps the docs map honest the same way :mod:`tests.deploy.test_ci_plugin_pins`
keeps the plugin pins honest: the mapping file must cover exactly the real
route table, reference only real files, and account for every doc page.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import pytest

from scripts.docs_gen import EMITTER_NAMES
from scripts.docs_gen.cli import load_emitter
from scripts.docs_gen.docs_map import (
    _to_entry,
    iter_entries,
    load_docs_map,
    tracked_files,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_TSX = REPO_ROOT / "apps/ui/src/App.tsx"

ROUTE_PATH_RE = re.compile(r"path: '([^']*)'")


def _app_routes() -> set[str]:
    routes = set(ROUTE_PATH_RE.findall(APP_TSX.read_text(encoding="utf-8")))
    assert routes, (
        "No routes parsed from apps/ui/src/App.tsx - the route table format "
        "changed; update ROUTE_PATH_RE in tests/docs/test_docs_map.py."
    )
    return routes


def test_ui_routes_cover_the_route_table_exactly() -> None:
    """Every App.tsx route has a docs-map entry and no entry is stale."""
    data = load_docs_map()
    mapped = [raw["route"] for raw in data["ui_routes"]]
    assert len(mapped) == len(set(mapped)), "duplicate route keys in docs-map.yaml"

    app_routes = _app_routes()
    missing = app_routes - set(mapped)
    stale = set(mapped) - app_routes
    assert not missing, (
        f"Routes missing from docs/docs-map.yaml: {sorted(missing)} - add an entry "
        "(or 'docs: none' with a reason) for each new route."
    )
    assert not stale, (
        f"docs/docs-map.yaml lists routes that no longer exist: {sorted(stale)} - "
        "remove or rename the entries."
    )


def test_entries_reference_real_files_and_globs() -> None:
    """Mapped docs exist; every watch glob matches at least one tracked file."""
    data = load_docs_map()
    tracked = tracked_files()
    problems: list[str] = []
    for entry in iter_entries(data):
        if entry.opted_out:
            if not entry.reason.strip():
                problems.append(f"{entry.key}: 'docs: none' requires a non-empty reason")
            continue
        if not entry.watch:
            problems.append(f"{entry.key}: mapped entry needs 'watch' globs (or 'page')")
        for doc in entry.docs:
            if not (REPO_ROOT / doc).is_file():
                problems.append(f"{entry.key}: doc does not exist: {doc}")
        for glob in entry.watch:
            if not fnmatch.filter(tracked, glob):
                problems.append(f"{entry.key}: watch glob matches no tracked file: {glob}")
    assert not problems, "\n".join(problems)


def test_subsystem_ids_are_unique() -> None:
    """Subsystem ids are unique so gate output is unambiguous."""
    data = load_docs_map()
    ids = [raw["id"] for raw in data["subsystems"]]
    assert len(ids) == len(set(ids)), "duplicate subsystem ids in docs-map.yaml"


def test_generated_section_matches_emitters() -> None:
    """The generated section mirrors the emitter registry exactly."""
    data = load_docs_map()
    from_map = {(raw["doc"], raw["emitter"]) for raw in data["generated"]}
    from_code = {(load_emitter(name).OUTPUT, name) for name in EMITTER_NAMES}
    assert from_map == from_code, (
        "docs-map.yaml 'generated' section is out of sync with scripts/docs_gen "
        f"emitters.\nmap: {sorted(from_map)}\ncode: {sorted(from_code)}"
    )


def test_no_orphan_docs() -> None:
    """Every docs/**/*.md is mapped, generated, or explicitly unmapped_ok."""
    data = load_docs_map()
    unmapped_ok = data.get("unmapped_ok") or []
    missing_reasons = [
        raw.get("path", raw) if isinstance(raw, dict) else raw
        for raw in unmapped_ok
        if not (
            isinstance(raw, dict)
            and isinstance(raw.get("path"), str)
            and raw["path"].strip()
            and str(raw.get("reason") or "").strip()
        )
    ]
    assert not missing_reasons, (
        f"'unmapped_ok' entries need a path and a reason: {missing_reasons} - "
        "this escape hatch must stay as auditable as 'docs: none'."
    )
    accounted: set[str] = {str(raw["path"]) for raw in unmapped_ok}
    for entry in iter_entries(data):
        accounted.update(entry.docs)
    accounted.update(raw["doc"] for raw in data["generated"])

    all_docs = {
        path for path in tracked_files() if path.startswith("docs/") and path.endswith(".md")
    }
    orphans = all_docs - accounted
    assert not orphans, (
        f"Docs not accounted for in docs/docs-map.yaml: {sorted(orphans)} - map them "
        "to code, list them under 'generated', or add them to 'unmapped_ok'."
    )
    ghosts = {doc for doc in accounted if not (REPO_ROOT / doc).is_file()}
    assert not ghosts, f"docs-map.yaml references missing docs: {sorted(ghosts)}"


def test_scalar_docs_and_watch_values_are_normalized() -> None:
    """A YAML scalar where a list is expected must not iterate per-character."""
    entry = _to_entry({"docs": "docs/features/webhooks.md", "watch": "apps/api/*"}, key="x")
    assert entry.docs == ("docs/features/webhooks.md",)
    assert entry.watch == ("apps/api/*",)
    with pytest.raises(ValueError, match="'docs' must be a string or a list"):
        _to_entry({"docs": {"not": "valid"}}, key="x")
    with pytest.raises(ValueError, match="'docs' must be a string or a list"):
        _to_entry({"docs": [{"path": "not-a-string"}]}, key="x")
