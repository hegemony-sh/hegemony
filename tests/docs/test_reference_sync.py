# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Guard generated reference docs against drifting from their sources of truth.

Mirrors the idiom of :mod:`tests.core.test_version_sync`: render each emitter
in-process and require byte equality with the committed page, so a plain
``task test`` catches stale generated docs even without pre-commit or CI.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.docs_gen import EMITTER_NAMES
from scripts.docs_gen.cli import expand_selection, load_emitter

REPO_ROOT = Path(__file__).resolve().parents[2]


def _rendered_files(emitter) -> dict[str, str]:
    """All files an emitter renders (multi-file emitters expose render_all)."""
    if hasattr(emitter, "render_all"):
        return emitter.render_all()
    return {emitter.OUTPUT: emitter.render()}


@pytest.mark.parametrize("name", EMITTER_NAMES)
def test_generated_reference_page_is_in_sync(name: str) -> None:
    """Each committed generated file equals a fresh render of its emitter."""
    emitter = load_emitter(name)
    for rel, rendered in _rendered_files(emitter).items():
        output_path = REPO_ROOT / rel
        assert output_path.is_file(), (
            f"{rel} is missing - run 'task docs:generate' and commit the result."
        )
        assert output_path.read_text(encoding="utf-8") == rendered, (
            f"{rel} is out of sync with {', '.join(emitter.SOURCES)} - "
            "run 'task docs:generate' and commit the result."
        )


@pytest.mark.parametrize("name", EMITTER_NAMES)
def test_owned_dirs_hold_no_orphans(name: str) -> None:
    """A file in an emitter-owned directory that a render does not produce is stale."""
    emitter = load_emitter(name)
    rendered = set(_rendered_files(emitter))
    for owned in getattr(emitter, "OWNED_DIRS", ()):
        for path in sorted((REPO_ROOT / owned).glob("**/*")):
            rel = str(path.relative_to(REPO_ROOT))
            if path.is_file():
                assert rel in rendered, (
                    f"{rel} is an orphaned generated file - run 'task docs:generate' "
                    "(it deletes files whose source page is no longer mapped)."
                )


@pytest.mark.parametrize("name", EMITTER_NAMES)
def test_render_is_deterministic(name: str) -> None:
    """Rendering twice produces identical bytes (the determinism contract)."""
    emitter = load_emitter(name)
    assert _rendered_files(emitter) == _rendered_files(emitter)


def test_only_selection_closes_over_help_content() -> None:
    """A partial --only selection can never leave the help bundle stale.

    ``help_content`` bundles every documentation page, so every emitter that
    writes one is embedded: selecting any emitter must pull in the whole
    embedded group plus ``help_content`` itself, ordered by EMITTER_NAMES so
    help_content still runs last.
    """
    for seed in EMITTER_NAMES:
        expanded = expand_selection((seed,))
        assert set(expanded) == set(EMITTER_NAMES), f"--only {seed} must expand to all emitters"
        assert expanded[-1] == "help_content", "help_content must run last"
        assert list(expanded) == [n for n in EMITTER_NAMES if n in set(expanded)]


def test_every_emitter_declares_contract() -> None:
    """Emitters expose OUTPUT under an allowed generated root plus sources."""
    allowed_roots = (
        (REPO_ROOT / "docs/reference").resolve(),
        (REPO_ROOT / "apps/ui/src/generated").resolve(),
    )
    # Pages that live outside those roots because they are entry points a
    # reader navigates to by path. Listed one by one so a generator can never
    # take over a hand-written page by accident.
    allowed_files = {(REPO_ROOT / "docs/index.md").resolve()}
    for name in EMITTER_NAMES:
        emitter = load_emitter(name)
        output_path = (REPO_ROOT / emitter.OUTPUT).resolve()
        assert (
            any(output_path.is_relative_to(root) for root in allowed_roots)
            or output_path in allowed_files
        ), f"{name}: OUTPUT escapes the generated-docs roots: {emitter.OUTPUT}"
        assert emitter.SOURCES, name
        for source in emitter.SOURCES:
            if any(char in source for char in "*?["):
                assert list(REPO_ROOT.glob(source)), (
                    f"{name}: source pattern matches nothing: {source}"
                )
            else:
                assert (REPO_ROOT / source).exists(), f"{name}: missing source {source}"


@pytest.mark.parametrize(
    "path",
    [
        "/config-exchange/operations",
        "/hooks/{path_token}",
        "/internal/schedules/{schedule_id}/trigger",
        "/approvals/{approval_id}/decision",
        "/runs/{run_id}/approvals/{approval_id}/decision",
    ],
)
def test_routes_with_several_entry_shapes_report_mixed_snapshots(path: str) -> None:
    emitter = load_emitter("audit_events")
    row = next(line for line in emitter.render().splitlines() if f"`{path}`" in line)
    assert row.rstrip().endswith("| mixed |")
