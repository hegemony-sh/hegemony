# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform does not import ``hegemony_transport_support``.

That package is internal to the built-in device transports in the step
plugins repository and promises no stable API: a refactor there must not
break the platform. The worker keeps its own asyncssh mapping of the SDK's
SSH policy (``apps/worker/ssh_policy.py``); the public contract is
``hegemony_step_sdk``.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN = "hegemony_transport_support"
SCANNED = ("apps", "packages", "scripts", "extensions")
SKIPPED_DIRS = {"node_modules", ".venv", "__pycache__"}


def _imported_modules(tree: ast.AST) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.lineno, node.module))
        elif (
            # importlib.import_module("...") and __import__("...")
            isinstance(node, ast.Call)
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and getattr(node.func, "attr", getattr(node.func, "id", ""))
            in {
                "import_module",
                "__import__",
            }
        ):
            found.append((node.lineno, node.args[0].value))
    return found


def _is_forbidden(module: str) -> bool:
    return module == FORBIDDEN or module.startswith(FORBIDDEN + ".")


def test_detects_every_import_form():
    source = (
        "import hegemony_transport_support.ssh\n"
        "from hegemony_transport_support import ssh\n"
        "def f():\n"
        "    from hegemony_transport_support.ssh import asyncssh_algorithms\n"
        "    importlib.import_module('hegemony_transport_support.ssh')\n"
        "import hegemony_transport_netmiko\n"
    )
    lines = [line for line, module in _imported_modules(ast.parse(source)) if _is_forbidden(module)]
    assert sorted(lines) == [1, 2, 4, 5]


def test_platform_code_does_not_import_transport_support():
    offenders = []
    for top in SCANNED:
        for path in sorted((REPO_ROOT / top).rglob("*.py")):
            if SKIPPED_DIRS.intersection(path.parts):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            offenders += [
                f"{path.relative_to(REPO_ROOT)}:{line}"
                for line, module in _imported_modules(tree)
                if _is_forbidden(module)
            ]
    assert not offenders, (
        f"{FORBIDDEN} is internal to the built-in device transports; "
        f"use apps/worker/ssh_policy.py or hegemony_step_sdk instead: {offenders}"
    )
