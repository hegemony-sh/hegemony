# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The agent guard hooks in .github/hooks, run as the agents run them."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BLOCK_DANGEROUS = REPO_ROOT / ".github" / "hooks" / "block-dangerous-commands.sh"
GUARD_SENSITIVE = REPO_ROOT / ".github" / "hooks" / "guard-sensitive-files.sh"


@pytest.fixture
def no_jq_path(tmp_path: Path) -> str:
    """A PATH whose jq fails as a missing one does, so the sed fallback runs."""
    fake = tmp_path / "bin"
    fake.mkdir()
    jq = fake / "jq"
    jq.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    jq.chmod(0o755)
    return f"{fake}{os.pathsep}{os.environ.get('PATH', os.defpath)}"


def _run(hook: Path, payload: dict, path: str | None = None) -> dict:
    env = dict(os.environ)
    if path is not None:
        env["PATH"] = path
    result = subprocess.run(
        ["bash", str(hook)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO_ROOT,
        env=env,
    )
    return json.loads(result.stdout)


def _decision(output: dict) -> str:
    """ "continue" only for the hook's explicit go-ahead; anything else must name
    a decision, so a missing or malformed answer fails the test."""
    if output == {"continue": True}:
        return "continue"
    return output["hookSpecificOutput"]["permissionDecision"]


def _bash(command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command, "description": "x"}}


@pytest.mark.parametrize(
    "command",
    [
        'git push "--force" origin HEAD',
        "git push '-f' origin HEAD",
        "git push --force",
        "git push origin +main",
        "git push -uf origin HEAD",
        "git push -fo ci.skip origin HEAD",
        "git push --force>push.log",
        "git push origin +main>push.log",
    ],
)
def test_force_push_is_denied_even_when_quoted(command: str) -> None:
    assert _decision(_run(BLOCK_DANGEROUS, _bash(command))) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "git push origin my-feature",
        "git push origin feat/a+b",
        "git status",
        "git push -ofast origin HEAD",
        "git push -o ci.skip origin HEAD",
        "git push origin main>push.log",
    ],
)
def test_ordinary_push_and_branch_names_are_allowed(command: str) -> None:
    assert _decision(_run(BLOCK_DANGEROUS, _bash(command))) == "continue"


@pytest.mark.parametrize(
    "command",
    [
        'echo "ready"; git push --force',
        'git push "--force" origin HEAD',
        "git push --force",
    ],
)
def test_force_push_is_denied_without_jq(command: str, no_jq_path: str) -> None:
    assert _decision(_run(BLOCK_DANGEROUS, _bash(command), no_jq_path)) == "deny"


def test_plain_command_is_allowed_without_jq(no_jq_path: str) -> None:
    payload = _bash('echo "ready"')
    assert _decision(_run(BLOCK_DANGEROUS, payload, no_jq_path)) == "continue"


def _multi_replace(*paths: str) -> dict:
    return {
        "tool_name": "multi_replace_string_in_file",
        "tool_input": {
            "explanation": "x",
            "replacements": [{"filePath": p, "oldString": "a", "newString": "b"} for p in paths],
        },
    }


@pytest.mark.parametrize("with_jq", [True, False])
def test_bulk_edit_with_a_protected_target_asks(with_jq: bool, no_jq_path: str) -> None:
    payload = _multi_replace("README.md", ".claude/settings.json")
    output = _run(GUARD_SENSITIVE, payload, None if with_jq else no_jq_path)
    assert _decision(output) == "ask"


def test_bulk_edit_of_ordinary_files_continues() -> None:
    payload = _multi_replace("README.md", "docs/index.md")
    assert _decision(_run(GUARD_SENSITIVE, payload)) == "continue"


def test_single_edit_of_protected_file_still_asks() -> None:
    payload = {"tool_name": "Edit", "tool_input": {"file_path": ".env"}}
    assert _decision(_run(GUARD_SENSITIVE, payload)) == "ask"


def test_a_payload_without_paths_continues_without_jq(no_jq_path: str) -> None:
    """A no-match path search is no path, not a failed hook."""
    payload = {"tool_name": "Edit", "tool_input": {"old_string": "a", "new_string": "b"}}
    assert _decision(_run(GUARD_SENSITIVE, payload, no_jq_path)) == "continue"


@pytest.mark.parametrize("with_jq", [True, False])
def test_a_protected_path_with_an_escaped_quote_asks(with_jq: bool, no_jq_path: str) -> None:
    payload = _multi_replace('config"archive/.env')
    output = _run(GUARD_SENSITIVE, payload, None if with_jq else no_jq_path)
    assert _decision(output) == "ask"


def test_a_path_the_fallback_cannot_decode_asks(no_jq_path: str) -> None:
    """A \\u escape is valid JSON the sed fallback does not decode; it asks."""
    raw = r'{"tool_name": "Edit", "tool_input": {"file_path": "a\u002eenv"}}'
    result = subprocess.run(
        ["bash", str(GUARD_SENSITIVE)],
        input=raw,
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO_ROOT,
        env={**os.environ, "PATH": no_jq_path},
    )
    assert _decision(json.loads(result.stdout)) == "ask"


def test_an_escaped_backslash_in_a_path_is_read_without_jq(no_jq_path: str) -> None:
    payload = {"tool_name": "Edit", "tool_input": {"file_path": "C:\\work\\notes.txt"}}
    assert _decision(_run(GUARD_SENSITIVE, payload, no_jq_path)) == "continue"


@pytest.mark.parametrize("with_jq", [True, False])
@pytest.mark.parametrize(
    "file_path",
    [".claude\\settings.json", "C:\\work\\repo\\.github\\hooks\\guard.sh", "C:\\work\\repo\\.env"],
)
def test_a_protected_windows_path_asks(file_path: str, with_jq: bool, no_jq_path: str) -> None:
    """Native Windows sessions pass backslash paths; the rules still apply."""
    payload = {"tool_name": "Write", "tool_input": {"file_path": file_path, "content": "x"}}
    path = None if with_jq else no_jq_path
    assert _decision(_run(GUARD_SENSITIVE, payload, path)) == "ask"
