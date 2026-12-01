# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""When the step-handler fixture check may compare, and when it must stand down.

The check in ``tests/docs/test_step_handler_fixture_sync.py`` compares the
committed fixture with the handlers the installed wheels register. That is only
meaningful when the installed wheels are exactly the locked releases, so
``pin_mismatch_reason`` decides. These tests exercise it directly, because the
fixture-sync tests skip themselves on exactly the cases tested here.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_dump_module():
    """Import the hyphenated dump script by path (not an importable module)."""
    spec = importlib.util.spec_from_file_location(
        "dump_step_handler_types_guard", REPO_ROOT / "scripts/dump-step-handler-types.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


DUMP = _load_dump_module()

LOCK = """\
version = 1
[[package]]
name = "hegemony-steps-general"
version = "1.2.3"
[[package]]
name = "hegemony-transport-netmiko"
version = "1.2.3"
"""


class _Dist:
    """The two things the guard reads from an installed distribution."""

    def __init__(self, version: str, direct_url: dict | None = None) -> None:
        self.version = version
        self._direct_url = direct_url

    def read_text(self, name: str) -> str | None:
        if name == "direct_url.json" and self._direct_url is not None:
            return json.dumps(self._direct_url)
        return None


@pytest.fixture
def lock_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "uv.lock").write_text(LOCK, encoding="utf-8")
    monkeypatch.setattr(DUMP, "REPO_ROOT", tmp_path)
    return tmp_path


def _installed(monkeypatch: pytest.MonkeyPatch, dists: dict[str, _Dist]) -> None:
    def distribution(name: str) -> _Dist:
        if name not in dists:
            raise importlib.metadata.PackageNotFoundError(name)
        return dists[name]

    monkeypatch.setattr(importlib.metadata, "distribution", distribution)


@pytest.mark.usefixtures("lock_root")
def test_the_locked_releases_installed_may_be_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(monkeypatch, {"hegemony-steps-general": _Dist("1.2.3")})
    # The transport registers no handler, so its absence does not matter.
    assert DUMP.pin_mismatch_reason() is None


@pytest.mark.usefixtures("lock_root")
def test_a_missing_handler_wheel_stands_the_check_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare `uv sync` leaves the handler wheels out; comparing would be false drift."""
    _installed(monkeypatch, {})
    reason = DUMP.pin_mismatch_reason()
    assert reason == "hegemony-steps-general is not installed; run `uv sync --all-extras`"


@pytest.mark.usefixtures("lock_root")
def test_another_version_stands_the_check_down(monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(monkeypatch, {"hegemony-steps-general": _Dist("1.2.4")})
    assert DUMP.pin_mismatch_reason() == (
        "hegemony-steps-general is installed at 1.2.4 but uv.lock pins 1.2.3"
    )


@pytest.mark.usefixtures("lock_root")
def test_an_editable_checkout_stands_the_check_down(monkeypatch: pytest.MonkeyPatch) -> None:
    editable = {"url": "file:///x", "dir_info": {"editable": True}}
    _installed(monkeypatch, {"hegemony-steps-general": _Dist("1.2.3", editable)})
    reason = DUMP.pin_mismatch_reason()
    assert reason is not None
    assert "editable install" in reason
