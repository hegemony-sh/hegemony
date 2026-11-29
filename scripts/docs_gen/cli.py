# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""CLI for regenerating and verifying generated reference documentation.

Invoked through ``scripts/generate-docs.py`` (``task docs:generate`` /
``task docs:verify-sync``). ``--check`` renders without writing and exits
non-zero when any committed page is out of sync, printing the head of a
unified diff and the fix command.
"""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import importlib
import os
import sys
from types import ModuleType

from scripts.docs_gen import EMITTER_NAMES
from scripts.docs_gen.common import REPO_ROOT

DIFF_HEAD_LINES = 40


def _set_deterministic_env() -> None:
    """Pin the environment so rendering never depends on local configuration.

    Mirrors the fake-env preamble in ``scripts/export-openapi.py``: importing
    API modules requires a handful of settings, and any other ``HEGEMONY_*``
    variable from the developer's shell must not leak into generated output.
    """
    for key in [k for k in os.environ if k.startswith("HEGEMONY_")]:
        del os.environ[key]
    os.environ["HEGEMONY_DATABASE_URL"] = "postgresql+asyncpg://x:x@localhost/x"
    os.environ["HEGEMONY_TEMPORAL_HOST"] = "localhost:7233"
    os.environ["HEGEMONY_AUTH_DISABLED"] = "true"
    os.environ["HEGEMONY_KEYCLOAK_PUBLIC_ISSUER"] = "http://localhost:8081/realms/hegemony"
    os.environ["OTEL_SDK_DISABLED"] = "true"


def load_emitter(name: str) -> ModuleType:
    """Import the emitter module for a registry name."""
    return importlib.import_module(f"scripts.docs_gen.emit_{name}")


def expand_selection(selected: tuple[str, ...]) -> tuple[str, ...]:
    """Close a ``--only`` selection over the help-content dependency.

    ``help_content`` embeds pages other emitters generate (its ``SOURCES``
    lists them). A selection touching either side of that edge pulls in the
    whole group - the embedded upstreams plus ``help_content`` itself - so a
    single ``--only`` invocation can never leave ``help-content.ts`` stale or
    embed stale upstream pages. Order follows ``EMITTER_NAMES`` (help_content
    last). Call only after the deterministic env is set: emitters import
    settings-touching modules.
    """
    help_sources = load_emitter("help_content").SOURCES
    embedded = {
        name
        for name in EMITTER_NAMES
        if name != "help_content"
        and any(fnmatch.fnmatch(load_emitter(name).OUTPUT, pattern) for pattern in help_sources)
    }
    chosen = set(selected)
    if chosen & (embedded | {"help_content"}):
        chosen |= embedded | {"help_content"}
    return tuple(name for name in EMITTER_NAMES if name in chosen)


def main(argv: list[str] | None = None) -> int:
    """Run the generator CLI; returns a process exit code."""
    parser = argparse.ArgumentParser(description="Regenerate docs/reference pages.")
    parser.add_argument(
        "--only",
        action="append",
        choices=EMITTER_NAMES,
        help=(
            "Limit to one emitter (repeatable); a selection that touches the "
            "help bundle or a page it embeds is expanded to the whole group. "
            "Default: all."
        ),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify committed pages match a fresh render; write nothing.",
    )
    args = parser.parse_args(argv)

    _set_deterministic_env()

    names = expand_selection(tuple(args.only)) if args.only else EMITTER_NAMES
    stale: list[str] = []
    for name in names:
        emitter = load_emitter(name)
        # A multi-file emitter exposes render_all() (relpath -> content) and
        # OWNED_DIRS - directories where any file a fresh render does not
        # produce is an orphan (e.g. the per-page help copy of a page that is
        # no longer mapped). Single-file emitters keep the OUTPUT + render()
        # contract.
        outputs = emitter.render_all() if hasattr(emitter, "render_all") else None
        if outputs is None:
            outputs = {emitter.OUTPUT: emitter.render()}
        orphans = [
            str(path.relative_to(REPO_ROOT))
            for owned in getattr(emitter, "OWNED_DIRS", ())
            for path in sorted((REPO_ROOT / owned).glob("**/*"))
            if path.is_file() and str(path.relative_to(REPO_ROOT)) not in outputs
        ]

        for rel, content in outputs.items():
            output_path = REPO_ROOT / rel
            current = output_path.read_text(encoding="utf-8") if output_path.is_file() else None
            if args.check:
                if current == content:
                    continue
                stale.append(rel)
                diff = difflib.unified_diff(
                    (current or "").splitlines(keepends=True),
                    content.splitlines(keepends=True),
                    fromfile=f"committed/{rel}",
                    tofile=f"generated/{rel}",
                )
                sys.stderr.writelines(list(diff)[:DIFF_HEAD_LINES])
                continue
            if current != content:
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(content, encoding="utf-8", newline="\n")
                os.chmod(output_path, 0o644)
                print(f"wrote {rel}")
            else:
                print(f"unchanged {rel}")

        for rel in orphans:
            if args.check:
                stale.append(rel)
                print(f"orphaned generated file: {rel}", file=sys.stderr)
            else:
                (REPO_ROOT / rel).unlink()
                print(f"removed {rel}")

    if stale:
        print(
            "\n❌ Generated reference docs are out of sync: " + ", ".join(stale),
            file=sys.stderr,
        )
        print(
            "Run 'task docs:generate' and commit the updated pages.",
            file=sys.stderr,
        )
        return 1
    if args.check:
        print("✓ generated reference docs are in sync")
    return 0
