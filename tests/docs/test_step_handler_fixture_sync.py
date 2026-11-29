# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The step-handler fixture must match what the installed wheels register.

``apps/ui/e2e/fixtures/step-handler-types.json`` is load-bearing twice: it is
the e2e mock for the flow editor's handler catalog *and* the only input of
``scripts/docs_gen/emit_step_handlers.py``. Nothing used to verify it against
the registry, so ``task docs:verify-sync`` could prove the generated page
matched the fixture while the fixture itself lagged the plugin wheels - which
it did, by 19 config fields across 13 handlers, including ``container.run``'s
egress-firewall controls.

This is the missing gate. It compares the committed fixture with a live dump
(the same call the API serves) and names the drifted fields.

**Why it is conditional.** The step-handler wheels are editable path installs
from the sibling ``../hegemony-step-plugins`` working tree
(``[tool.uv.sources]``), so a "live" dump means *whatever revision that checkout
sits at* - not a fixed input. The committed fixture must correspond to the
revision this repo declares, i.e. the ``.github/plugin-pins.json`` pin, which is
exactly what CI's ``checkout-siblings`` materialises (detached at the pin,
symlinked as ``../<repo>``). A developer's clone is usually at some other
revision, and comparing against it would fail for a drift they did not cause and
cannot fix. So the gate runs only when the sibling checkout *is* at the pin -
always true in CI, true locally when you are synced to it - and otherwise skips
saying which two revisions disagree.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "apps/ui/e2e/fixtures/step-handler-types.json"
REFRESH = "task docs:fixtures:refresh"


def _load_dump_module():
    """Import the hyphenated dump script by path (not an importable module)."""
    spec = importlib.util.spec_from_file_location(
        "dump_step_handler_types", REPO_ROOT / "scripts/dump-step-handler-types.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _render() -> str:
    """A fresh dump, with this process's environment given back afterwards.

    The dump clears every ``HEGEMONY_*`` variable so local configuration never
    reaches the artifact. The tests that run after it in this process need
    the ones tests/conftest.py set (HEGEMONY_AUDIT_STRICT_VOCABULARY, say).
    """
    saved = dict(os.environ)
    try:
        return _load_dump_module().render()
    finally:
        os.environ.clear()
        os.environ.update(saved)


# One source of truth for the condition, shared with `task docs:verify-fixtures`.
_MISMATCH = _load_dump_module().pin_mismatch_reason()
pytestmark = pytest.mark.skipif(
    _MISMATCH is not None,
    reason=(
        f"{_MISMATCH}; the committed fixture tracks the pin, which CI enforces. "
        f"To refresh it, check the sibling out at the pin and run '{REFRESH}'."
    ),
)


def _properties(schema: Any) -> set[str]:
    """Top-level config-schema property names, tolerant of any JSON shape."""
    if not isinstance(schema, Mapping):
        return set()
    props = cast(Mapping[str, Any], schema).get("properties")
    return set(props) if isinstance(props, Mapping) else set()


def _by_id(payload: Any) -> dict[str, Mapping[str, Any]]:
    """Index a catalog payload by handler id."""
    items = payload.get("items")
    assert isinstance(items, list), "catalog payload must carry an 'items' list"
    catalog: dict[str, Mapping[str, Any]] = {}
    for item in items:
        entry = cast(Mapping[str, Any], item)
        catalog[str(entry["handler_id"])] = entry
    return catalog


@pytest.fixture(scope="module")
def catalogs() -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    """Return ``(committed, live)`` handler catalogs keyed by handler id."""
    committed = _by_id(json.loads(FIXTURE.read_text(encoding="utf-8")))
    live = _by_id(json.loads(_render()))
    return committed, live


def test_fixture_covers_the_installed_handler_set(catalogs) -> None:
    """The fixture lists exactly the handlers the pinned wheels register."""
    committed, live = catalogs
    missing = sorted(set(committed) - set(live))
    added = sorted(set(live) - set(committed))
    assert not added, (
        f"Handlers registered by the pinned wheels but absent from the fixture: {added} - "
        f"run '{REFRESH}' and commit the fixture plus the regenerated "
        "docs/reference/step-handlers.md."
    )
    assert not missing, (
        f"Handlers in the fixture that the pinned wheels no longer register: {missing} - "
        f"run '{REFRESH}'. If they are missing because this environment installed only "
        "part of the handler set, sync with the dev group ('uv sync') first."
    )


def test_fixture_schemas_match_the_installed_wheels(catalogs) -> None:
    """Every shared handler's config schema and metadata is byte-current.

    Compares only handlers present on both sides, so a partial install still
    catches the real drift class: a schema field or description changed upstream
    that never reached the fixture.
    """
    committed, live = catalogs
    problems: list[str] = []
    for handler_id in sorted(set(committed) & set(live)):
        want, got = live[handler_id], committed[handler_id]
        undocumented = sorted(
            _properties(want.get("config_schema")) - _properties(got.get("config_schema"))
        )
        stale = sorted(
            _properties(got.get("config_schema")) - _properties(want.get("config_schema"))
        )
        if undocumented:
            problems.append(f"{handler_id}: fields in code, missing from fixture: {undocumented}")
        if stale:
            problems.append(f"{handler_id}: fields in fixture, gone from code: {stale}")
        for field in ("display_name", "description", "category", "supported_kinds", "hidden"):
            if got.get(field) != want.get(field):
                problems.append(f"{handler_id}.{field}: {got.get(field)!r} != {want.get(field)!r}")
    assert not problems, (
        "The committed step-handler fixture no longer matches the installed wheels, so "
        "docs/reference/step-handlers.md and the flow-editor e2e mock are both wrong:\n  "
        + "\n  ".join(problems)
        + f"\n\nRun '{REFRESH}' and commit the fixture plus the regenerated reference page."
    )


def test_fixture_is_byte_identical_to_a_fresh_dump() -> None:
    """The committed bytes equal the dump, formatting included.

    Byte equality is what makes ``task docs:verify-fixtures`` usable as a CI
    gate; oxfmt is kept off this file (apps/ui/.prettierignore) so the Python
    generator alone owns its formatting.
    """
    assert FIXTURE.read_text(encoding="utf-8") == _render(), (
        f"{FIXTURE.relative_to(REPO_ROOT)} differs from a fresh dump (ordering or "
        f"formatting). Run '{REFRESH}' and commit the result."
    )
