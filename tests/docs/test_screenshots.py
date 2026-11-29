# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Screenshot policy checks (Pillar 6): documentation images are generated.

Every image a documentation page shows must come from the docs-shots
manifest (``apps/ui/e2e/docs-shots/manifest.json``), rendered by
``task docs:screenshots`` against mocked data - never hand-captured. These
tests enforce the pairing in both directions and keep the manifest honest;
pixel content is deliberately ungated (rasterization is not deterministic
across platforms).
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from scripts.docs_gen.common import REPO_ROOT

MANIFEST = REPO_ROOT / "apps/ui/e2e/docs-shots/manifest.json"
SCREENSHOT_DIR = REPO_ROOT / "docs/assets/screenshots"
IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _manifest_shots() -> list[dict[str, str]]:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))["shots"]


def _tracked_doc_pages() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "docs/**/*.md", "docs/*.md"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [REPO_ROOT / line for line in out.stdout.splitlines() if line]


def test_manifest_shape() -> None:
    """Every shot has a kebab-case unique name, a route, and alt text."""
    shots = _manifest_shots()
    names = [shot["name"] for shot in shots]
    assert len(names) == len(set(names)), "duplicate shot names"
    for shot in shots:
        assert NAME_RE.fullmatch(shot["name"]), f"bad shot name: {shot['name']!r}"
        assert shot["route"].strip(), f"{shot['name']}: empty route"
        assert shot["alt"].strip(), f"{shot['name']}: empty alt text"


def test_every_shot_is_committed() -> None:
    """Each manifest entry has its rendered PNG in docs/assets/screenshots/."""
    missing = [
        shot["name"]
        for shot in _manifest_shots()
        if not (SCREENSHOT_DIR / f"{shot['name']}.png").is_file()
    ]
    assert not missing, f"manifest shots without a PNG (run: task docs:screenshots): {missing}"


def test_no_orphan_screenshots() -> None:
    """Every committed screenshot is named by the manifest (no strays)."""
    names = {shot["name"] for shot in _manifest_shots()}
    orphans = sorted(path.name for path in SCREENSHOT_DIR.glob("*") if path.stem not in names)
    assert not orphans, f"files in {SCREENSHOT_DIR} not named by the manifest: {orphans}"


def test_doc_images_come_from_the_manifest() -> None:
    """Documentation pages may only embed generated screenshots, with alt text."""
    names = {shot["name"] for shot in _manifest_shots()}
    errors: list[str] = []
    for page in _tracked_doc_pages():
        for match in IMAGE_RE.finditer(page.read_text(encoding="utf-8")):
            alt, target = match.group(1), match.group(2)
            rel = page.relative_to(REPO_ROOT)
            if target.startswith(("http://", "https://")):
                errors.append(f"{rel}: remote image {target} (docs images must be generated)")
                continue
            resolved = (page.parent / target).resolve()
            if resolved.parent != SCREENSHOT_DIR.resolve() or resolved.suffix != ".png":
                errors.append(f"{rel}: image outside docs/assets/screenshots/: {target}")
                continue
            if resolved.stem not in names:
                errors.append(f"{rel}: image {target} not named by the docs-shots manifest")
            if not alt.strip():
                errors.append(f"{rel}: image {target} needs alt text (the in-app view shows it)")
    assert not errors, "\n".join(errors)
