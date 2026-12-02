# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``task plugins:link``: editable installs of the sibling plugins the lock contains."""

from __future__ import annotations

from scripts.release.plugin_link import link_command
from tests.release.conftest import Workspace


def _lock(workspace: Workspace, names: list[str]) -> None:
    body = "".join(
        f'[[package]]\nname = "{name}"\nversion = "0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        for name in names
    )
    (workspace.root / "uv.lock").write_text("version = 1\n" + body, encoding="utf-8")


def test_links_only_the_packages_the_lock_contains(workspace: Workspace) -> None:
    _lock(workspace, ["hegemony-step-sdk", "hegemony_steps_general", "httpx"])
    command = link_command(workspace.root)
    assert command[:4] == ["uv", "pip", "install", "--no-deps"]
    paths = command[5::2]
    assert all(flag == "-e" for flag in command[4::2])
    base = workspace.root.parent / "hegemony-step-plugins"
    assert paths == [str(base / "packages/step_sdk"), str(base / "plugins/steps_general")]


def test_nothing_to_link_without_plugin_packages_in_the_lock(workspace: Workspace) -> None:
    _lock(workspace, ["httpx"])
    assert link_command(workspace.root) == ["uv", "pip", "install", "--no-deps"]
