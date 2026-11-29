# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the developer-command reference from Taskfile ``desc:`` fields."""

from __future__ import annotations

from pathlib import Path

import yaml

from scripts.docs_gen.common import REPO_ROOT, code_span, finalize, page_header, table

OUTPUT = "docs/reference/commands.md"
SOURCES = ["Taskfile.yml", "deploy/compose/Taskfile.yml"]


def described_tasks(taskfile_path: Path, prefix: str = "") -> list[tuple[str, str]]:
    """Return ``(task name, description)`` pairs for non-internal described tasks.

    Args:
        taskfile_path: Absolute path of the Taskfile to parse.
        prefix: Namespace prefix for included Taskfiles (e.g. ``compose:``).
    """
    data = yaml.safe_load(taskfile_path.read_text(encoding="utf-8"))
    rows: list[tuple[str, str]] = []
    for name, spec in (data.get("tasks") or {}).items():
        if not isinstance(spec, dict):
            continue
        if spec.get("internal"):
            continue
        desc = spec.get("desc")
        if not desc:
            continue
        rows.append((f"{prefix}{name}", str(desc)))
    return rows


def render() -> str:
    """Render the developer-command reference page."""
    root_rows = [
        (code_span(f"task {name}"), desc)
        for name, desc in described_tasks(REPO_ROOT / "Taskfile.yml")
    ]
    compose_rows = [
        (code_span(f"task {name}"), desc)
        for name, desc in described_tasks(
            REPO_ROOT / "deploy/compose/Taskfile.yml", prefix="compose:"
        )
    ]

    body = (
        "# Developer Commands\n"
        "\n"
        "Hegemony uses [Task](https://taskfile.dev/) as the canonical command "
        "runner: if CI or pre-commit runs a check, it is runnable through a "
        "task listed here. Descriptions come from the Taskfiles' "
        f"{code_span('desc:')} fields.\n"
        "\n"
        "## Root tasks\n"
        "\n" + table(("Command", "Description"), root_rows) + "\n"
        "## Compose stack tasks\n"
        "\n"
        "Compose tasks live in "
        f"{code_span('deploy/compose/Taskfile.yml')} and are invoked through "
        f"the {code_span('compose:')} namespace.\n"
        "\n" + table(("Command", "Description"), compose_rows)
    )
    return finalize(page_header(SOURCES) + "\n" + body)
