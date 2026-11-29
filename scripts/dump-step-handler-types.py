#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Dump the live step-handler catalog in the shape of ``GET /flows/step-handler-types``.

The committed fixture ``apps/ui/e2e/fixtures/step-handler-types.json`` is both
the e2e mock for the flow editor and the input of
``scripts/docs_gen/emit_step_handlers.py``. It therefore has to match what the
installed step-handler wheels actually register - a stale fixture silently
makes the generated reference page wrong *and* lets the editor's e2e tests pass
against a schema no plugin serves.

Regenerating used to be a hand-run one-liner in a comment in
``apps/ui/e2e/mocks/api.ts``; nothing verified it. This script is the
executable form (``task docs:fixtures:refresh``) and
``tests/docs/test_step_handler_fixture_sync.py`` is the gate.

The dump requires the step-handler wheels to be importable, so run it with the
project environment (``uv run``) after ``uv sync --frozen --all-extras``; the
pinned sibling checkouts supply the first-party handler set.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

OUTPUT = "apps/ui/e2e/fixtures/step-handler-types.json"
PINS = REPO_ROOT / ".github/plugin-pins.json"
SIBLING = "hegemony-step-plugins"


def pin_mismatch_reason() -> str | None:
    """Explain why this checkout cannot be compared to the pin, else ``None``.

    The step-handler wheels are editable path installs from the sibling
    ``../hegemony-step-plugins`` working tree, so a dump reflects whatever
    revision that checkout sits at. The committed fixture tracks the revision
    this repo declares in ``.github/plugin-pins.json`` - which is what CI's
    ``checkout-siblings`` materialises. Comparing against any other revision
    would report drift the developer did not cause and cannot fix, so both
    ``--check`` and ``tests/docs/test_step_handler_fixture_sync.py`` stand down
    in that case and let CI be the authority.
    """
    checkout = REPO_ROOT.parent / SIBLING
    if not (checkout / ".git").exists():
        return f"{SIBLING} checkout not found at {checkout}"
    try:
        pinned = str(json.loads(PINS.read_text(encoding="utf-8"))[SIBLING]["commit"])
        head = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        return f"could not resolve the {SIBLING} revision ({exc})"
    if head != pinned:
        return f"{SIBLING} is at {head[:12]} but .github/plugin-pins.json pins {pinned[:12]}"
    return None


def _set_deterministic_env() -> None:
    """Pin the environment so the dump never depends on local configuration.

    Mirrors ``scripts/export-openapi.py`` and ``scripts/docs_gen/cli.py``:
    importing API modules needs a few settings, and any other ``HEGEMONY_*``
    variable from the developer's shell must not leak into the artifact.
    """
    for key in [k for k in os.environ if k.startswith("HEGEMONY_")]:
        del os.environ[key]
    os.environ["HEGEMONY_DATABASE_URL"] = "postgresql+asyncpg://x:x@localhost/x"
    os.environ["HEGEMONY_TEMPORAL_HOST"] = "localhost:7233"
    os.environ["HEGEMONY_AUTH_DISABLED"] = "true"
    os.environ["HEGEMONY_KEYCLOAK_PUBLIC_ISSUER"] = "http://localhost:8081/realms/hegemony"
    os.environ["OTEL_SDK_DISABLED"] = "true"


def render() -> str:
    """Return the catalog JSON exactly as the fixture stores it (2-space, LF)."""
    _set_deterministic_env()

    from apps.api.routers.flows.handler_types import get_step_handler_types

    response = asyncio.run(get_step_handler_types())
    payload = {"items": [item.model_dump(mode="json") for item in response.items]}
    return json.dumps(payload, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Write the fixture, or with ``--check`` report whether it is stale."""
    args = list(sys.argv[1:] if argv is None else argv)
    check = "--check" in args

    if check:
        mismatch = pin_mismatch_reason()
        if mismatch:
            print(
                f"::notice::skipping the step-handler fixture check - {mismatch}. "
                "The fixture tracks the pinned revision; CI enforces it there."
            )
            return 0

    content = render()
    path = REPO_ROOT / OUTPUT
    current = path.read_text(encoding="utf-8") if path.is_file() else None

    if check:
        if current == content:
            print(f"✓ {OUTPUT} matches the live step-handler registry")
            return 0
        print(
            f"::error::{OUTPUT} is out of sync with the installed step-handler wheels!",
            file=sys.stderr,
        )
        print(
            "Run 'task docs:fixtures:refresh' and commit the fixture plus the "
            "regenerated docs/reference/step-handlers.md",
            file=sys.stderr,
        )
        return 1

    if current == content:
        print(f"unchanged {OUTPUT}")
        return 0
    path.write_text(content, encoding="utf-8", newline="\n")
    os.chmod(path, 0o644)
    print(f"wrote {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
