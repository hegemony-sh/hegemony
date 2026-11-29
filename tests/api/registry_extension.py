# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Turn the registry extension on for a test, with the settings the test needs.

The extension (``extensions/registry``) is installed in the test environment
like in the API image, and off until its switch row says otherwise: its
routes answer 404 and it grants no step access until then.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hegemony_registry import EXTENSION_ID
from hegemony_registry.pages import PAGES
from hegemony_registry.settings import RegistrySettings, registry_settings
from packages.core.extensions import ExtensionPage


async def create_registry_tables(db: Any) -> None:
    """Create the extension's own table, as its migration does on a real database.

    The test database is built from the platform's models; the registry's
    migration itself is tested in ``tests/api/test_registry_migrations.py``.
    """
    from hegemony_registry.models import RegistryBase

    connection = await db.connection()
    await connection.run_sync(RegistryBase.metadata.create_all)


async def enable_registry(db: Any) -> None:
    """Create the extension's table and store its switch as on."""
    from apps.api.models import PlatformExtension

    await create_registry_tables(db)
    db.add(PlatformExtension(id=EXTENSION_ID, enabled=True))
    await db.commit()


def set_registry_settings(monkeypatch: pytest.MonkeyPatch, **values: Any) -> RegistrySettings:
    """Set fields of the settings the platform built for the extension, for one test."""
    settings = registry_settings()
    for key, value in values.items():
        monkeypatch.setattr(settings, key, value)
    return settings


async def disable_registry(db: Any) -> None:
    """Store the extension's switch as off."""
    from apps.api.models import PlatformExtension

    row = await db.get(PlatformExtension, EXTENSION_ID)
    row.enabled = False
    await db.commit()


def page(page_id: str) -> ExtensionPage:
    """One of the extension's pages, by id."""
    return next(item for item in PAGES if item.id == page_id)


def _condition_key(condition: str) -> str:
    key = condition.removeprefix("!")
    for operator in ("!=", "="):
        key = key.split(operator, 1)[0]
    return key


def page_keys(item: ExtensionPage) -> tuple[set[str], set[str]]:
    """The value keys a table page reads on each row, and on its whole response.

    Rows: its item key, its columns, its row link's parameters, its row
    buttons' queries and conditions. The whole response: its header links' and
    buttons'.
    """
    rows = {column.key for column in item.columns}
    if item.item_key:
        rows.add(item.item_key)
    if item.row_link is not None:
        rows |= set(item.row_link.params.values())
        rows |= {_condition_key(c) for c in item.row_link.when}
    for action in item.row_actions:
        rows |= set(action.query.values()) | {_condition_key(c) for c in action.when}
    top: set[str] = set()
    for link in item.links:
        top |= set(link.params.values()) | {_condition_key(c) for c in link.when}
    for action in item.actions:
        top |= set(action.query.values()) | {_condition_key(c) for c in action.when}
    return rows, top


def has_key(value: Any, key: str) -> bool:
    """Whether ``value`` carries the dotted ``key`` (a None value counts: it is answered)."""
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            return False
        value = value[part]
    return True


def assert_page_reads_the_answer(page_id: str, answer: Any, params: dict[str, str]) -> None:
    """Every key the page reads is in the answer (rows and response) or its URL parameters."""
    item = page(page_id)
    rows_keys, top_keys = page_keys(item)
    rows = answer if not item.items_key else answer[item.items_key]
    assert rows, f"{page_id}: no rows to check"
    for row in rows:
        missing = {k for k in rows_keys if not has_key(row, k) and k not in params}
        assert not missing, (page_id, missing)
    if top_keys:
        missing = {k for k in top_keys if not has_key(answer, k) and k not in params}
        assert not missing, (page_id, missing)


#: The registry's pages as ``GET /api/extensions`` serves them, for the web
#: app's end-to-end test (e2e/registry-extension.spec.ts).
WEB_FIXTURE = Path(__file__).resolve().parents[2] / "apps/ui/e2e/fixtures/registry-extension.json"


def web_fixture() -> str:
    """The registry extension as the API lists it while it is on, as JSON text."""
    from apps.api.schemas import ExtensionMenuItemRead, ExtensionPageRead, ExtensionRead
    from hegemony_registry import extension

    declared = extension()
    read = ExtensionRead(
        id=declared.id,
        name=declared.name,
        description=declared.description,
        version="0.1.0",
        pages=[ExtensionPageRead.model_validate(item) for item in declared.pages],
        menu=[ExtensionMenuItemRead.model_validate(item) for item in declared.menu],
    )
    return json.dumps(read.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":  # pragma: no cover - regenerates the fixture by hand
    import os

    # The API's schemas load the platform settings, which want these two.
    os.environ.setdefault("HEGEMONY_DATABASE_URL", "sqlite+aiosqlite://")
    os.environ.setdefault("HEGEMONY_TEMPORAL_HOST", "localhost:7233")
    WEB_FIXTURE.write_text(web_fixture(), encoding="utf-8")
    print(f"wrote {WEB_FIXTURE}")
