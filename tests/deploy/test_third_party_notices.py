# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The JavaScript half of the attribution list reproduces licence texts.

WHY THIS FILE EXISTS. The published ``ui`` image serves a bundle built from
several hundred MIT, ISC and BSD packages. Those licences ask for the copyright
notice and the licence text to accompany every copy, and bundling strips the
comment headers that would otherwise carry them. The list copied into the image
is what carries them instead -- and until it reproduced the texts, it named each
package's licence and nothing more, so it carried none of them.

These tests drive ``npm_section`` against a fake ``license-checker`` report, so
they need neither ``node_modules`` nor the network.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "generate-third-party-notices.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("generate_third_party_notices", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def notices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, dict]:
    """The script, pointed at a fake UI tree and a fake license-checker report."""
    module = _load()
    (tmp_path / "node_modules").mkdir()
    monkeypatch.setattr(module, "UI_DIR", tmp_path)
    report: dict = {}
    monkeypatch.setattr(module, "run", lambda command, cwd=None: json.dumps(report))
    return module, report


def _package(root: Path, name: str, files: dict[str, str]) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    for file_name, text in files.items():
        (directory / file_name).write_text(text, encoding="utf-8")
    return directory


def test_licence_and_notice_texts_are_reproduced(notices, tmp_path: Path) -> None:
    module, report = notices
    left = _package(
        tmp_path,
        "left-pad",
        {"LICENSE": "MIT License\n\nCopyright (c) 2016 Example Author\n"},
    )
    toolkit = _package(
        tmp_path,
        "toolkit",
        {
            "LICENSE.md": "MIT License\n\nCopyright (c) 2024 Toolkit Inc.\n",
            "NOTICE": "Toolkit NOTICE",
        },
    )
    report["left-pad@1.3.0"] = {"licenses": "MIT", "licenseFile": str(left / "LICENSE")}
    report["toolkit@2.0.0"] = {
        "licenses": "MIT",
        "licenseFile": str(toolkit / "LICENSE.md"),
        "noticeFile": str(toolkit / "NOTICE"),
    }

    section = module.npm_section()

    assert "### License texts" in section
    assert "Copyright (c) 2016 Example Author" in section
    assert "Copyright (c) 2024 Toolkit Inc." in section
    assert "Toolkit NOTICE" in section
    assert "ship no license file" not in section


def test_a_readme_is_not_presented_as_a_licence(notices, tmp_path: Path) -> None:
    """license-checker falls back to the README when a package has no licence file.

    That README is usage documentation. Printing it as the licence would claim a
    text the package never provided, so the package is named as shipping none.
    """
    module, report = notices
    bare = _package(tmp_path, "bare", {"README.md": "# bare\n\nInternal utility.\n"})
    report["bare@1.0.0"] = {"licenses": "ISC", "licenseFile": str(bare / "README.md")}

    section = module.npm_section()

    assert "Internal utility." not in section
    # No heading over no texts: the publish workflow treats the heading as proof
    # that the texts are there.
    assert "### License texts" not in section
    assert "### Packages that ship no license file" in section
    assert "- bare@1.0.0 (ISC)" in section


def test_a_licence_quoting_markdown_cannot_break_out_of_its_block(notices, tmp_path: Path) -> None:
    module, report = notices
    quoting = _package(tmp_path, "quoting", {"LICENSE": "MIT\n\n```\nnot the end\n```\n"})
    report["quoting@1.0.0"] = {"licenses": "MIT", "licenseFile": str(quoting / "LICENSE")}

    section = module.npm_section()

    assert "````text\nMIT\n\n```\nnot the end\n```\n````" in section
