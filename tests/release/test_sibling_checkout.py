# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``task siblings:checkout`` puts each plugin checkout at its pinned commit."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

from scripts.release.pins import Pin
from scripts.release.sibling_checkout import checkout, git_env, plan

COMMIT = "a" * 40
PIN = Pin(repo="hegemony-step-plugins", ref="v0.59.0", commit=COMMIT)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "hegemony"
    root.mkdir()
    return root


def test_a_missing_checkout_is_cloned_then_set_to_the_commit(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    target = str(tmp_path / "hegemony-step-plugins")

    assert plan(PIN, root) == [
        ["git", "clone", "-q", "https://github.com/hegemony-sh/hegemony-step-plugins.git", target],
        ["git", "-C", target, "fetch", "-q", "origin", COMMIT],
        ["git", "-C", target, "checkout", "-q", "--detach", COMMIT],
    ]


def test_an_existing_checkout_is_fetched_not_cloned(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (tmp_path / "hegemony-step-plugins" / ".git").mkdir(parents=True)

    commands = plan(PIN, root)

    assert [command[3] for command in commands] == ["fetch", "checkout"]


def test_a_checkout_with_changes_is_left_alone(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (tmp_path / "hegemony-step-plugins" / ".git").mkdir(parents=True)
    ran: list[Sequence[str]] = []

    def run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        ran.append(cmd)
        return subprocess.CompletedProcess(list(cmd), 0, stdout=" M README.md\n", stderr="")

    problems = checkout([PIN], root, run=run)

    assert problems == ["hegemony-step-plugins: has uncommitted changes, left as it is"]
    assert all("checkout" not in cmd for cmd in ran)


def test_a_failed_fetch_is_reported_and_stops_that_repository(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (tmp_path / "hegemony-step-plugins" / ".git").mkdir(parents=True)
    ran: list[Sequence[str]] = []

    def run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        ran.append(cmd)
        failed = "fetch" in cmd
        return subprocess.CompletedProcess(
            list(cmd), 1 if failed else 0, stdout="", stderr="not found" if failed else ""
        )

    problems = checkout([PIN], root, run=run)

    assert len(problems) == 1 and "fetch" in problems[0] and "not found" in problems[0]
    assert not any("checkout" in cmd for cmd in ran)


def test_git_env_drops_the_repository_location_variables() -> None:
    environ = {
        "GIT_DIR": "/x/.git",
        "GIT_WORK_TREE": "/x",
        "GIT_INDEX_FILE": "i",
        "GIT_OBJECT_DIRECTORY": "o",
        "HOME": "/home/u",
        "GIT_SSH_COMMAND": "ssh",
    }
    assert git_env(environ) == {"HOME": "/home/u", "GIT_SSH_COMMAND": "ssh"}
