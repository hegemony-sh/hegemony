# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Regression tests for the documentation link checker script."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts/check-doc-links.py"


def _load_script_module() -> Any:
    spec = importlib.util.spec_from_file_location("check_doc_links", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_check_doc_links_accepts_in_repo_targets(tmp_path) -> None:
    """Relative links and docs references inside the repo should pass."""
    repo_root = (tmp_path / "repo").resolve()
    docs_dir = repo_root / "docs"
    apps_dir = repo_root / "apps"
    docs_dir.mkdir(parents=True)
    apps_dir.mkdir(parents=True)

    markdown_file = docs_dir / "guide.md"
    markdown_file.write_text("[intro](./intro.md)\n", encoding="utf-8")
    (docs_dir / "intro.md").write_text("intro\n", encoding="utf-8")

    python_file = apps_dir / "example.py"
    python_file.write_text('"""See docs/intro.md for details."""\n', encoding="utf-8")

    module = _load_script_module()
    module.REPO_ROOT = repo_root
    module.tracked_files = lambda pattern: [markdown_file] if pattern == "*.md" else [python_file]

    assert module.check_markdown_links() == []
    assert module.check_source_doc_refs() == []


def test_check_doc_links_rejects_targets_outside_repo(tmp_path) -> None:
    """Existing files outside the repo root must still be reported as broken."""
    repo_root = (tmp_path / "repo").resolve()
    docs_dir = repo_root / "docs"
    apps_dir = repo_root / "apps"
    docs_dir.mkdir(parents=True)
    apps_dir.mkdir(parents=True)

    outside_doc = tmp_path / "outside.md"
    outside_doc.write_text("outside\n", encoding="utf-8")

    markdown_file = docs_dir / "guide.md"
    markdown_file.write_text("[escape](../../outside.md)\n", encoding="utf-8")

    python_file = apps_dir / "example.py"
    python_file.write_text("# docs/../../outside.md\n", encoding="utf-8")

    module = _load_script_module()
    module.REPO_ROOT = repo_root
    module.tracked_files = lambda pattern: [markdown_file] if pattern == "*.md" else [python_file]

    assert module.check_markdown_links() == ["docs/guide.md: broken link -> ../../outside.md"]
    assert module.check_source_doc_refs() == [
        "apps/example.py: references missing doc -> docs/../../outside.md"
    ]


def test_check_doc_links_accepts_angle_bracket_and_titled_destinations(tmp_path) -> None:
    """Markdown links with angle-bracketed paths or titles should still be checked."""
    repo_root = (tmp_path / "repo").resolve()
    docs_dir = repo_root / "docs"
    docs_dir.mkdir(parents=True)

    markdown_file = docs_dir / "guide.md"
    markdown_file.write_text(
        '[intro](<./intro guide.md> "Overview")\n[ref](./reference.md "Reference")\n',
        encoding="utf-8",
    )
    (docs_dir / "intro guide.md").write_text("intro\n", encoding="utf-8")
    (docs_dir / "reference.md").write_text("reference\n", encoding="utf-8")

    module = _load_script_module()
    module.REPO_ROOT = repo_root
    module.tracked_files = lambda pattern: [markdown_file] if pattern == "*.md" else []

    assert module.check_markdown_links() == []


def test_check_source_doc_refs_scans_config_and_markdown_files(tmp_path) -> None:
    """Bare docs/*.md mentions in TS/JSON/YAML/Markdown files are validated."""
    repo_root = (tmp_path / "repo").resolve()
    docs_dir = repo_root / "docs"
    ui_dir = repo_root / "apps" / "ui"
    docs_dir.mkdir(parents=True)
    ui_dir.mkdir(parents=True)

    (docs_dir / "real.md").write_text("real\n", encoding="utf-8")

    config_file = ui_dir / ".oxlintrc.json"
    config_file.write_text('{"message": "See docs/real.md and docs/gone.md"}\n', encoding="utf-8")
    yaml_file = repo_root / "docs-map.yaml"
    yaml_file.write_text("docs:\n  - docs/gone.md\n", encoding="utf-8")

    module = _load_script_module()
    module.REPO_ROOT = repo_root
    module.tracked_files = lambda pattern: [] if pattern == "*.md" else [config_file, yaml_file]

    assert module.check_source_doc_refs() == [
        "apps/ui/.oxlintrc.json: references missing doc -> docs/gone.md",
        "docs-map.yaml: references missing doc -> docs/gone.md",
    ]


def test_check_source_doc_refs_ignores_foreign_repo_paths_and_test_fixtures(tmp_path) -> None:
    """Repo-qualified paths and Python files outside apps//packages/ are skipped."""
    repo_root = (tmp_path / "repo").resolve()
    (repo_root / "docs").mkdir(parents=True)
    (repo_root / "tests").mkdir(parents=True)

    md_file = repo_root / "docs" / "design.md"
    md_file.write_text(
        "Update `hegemony-demo/docs/walkthrough.md` in the bundle repo.\n",
        encoding="utf-8",
    )
    fixture_py = repo_root / "tests" / "test_fixture.py"
    fixture_py.write_text('REF = "docs/does-not-exist.md"\n', encoding="utf-8")

    module = _load_script_module()
    module.REPO_ROOT = repo_root
    module.tracked_files = lambda pattern: [md_file] if pattern == "*.md" else [md_file, fixture_py]

    assert module.check_source_doc_refs() == []
