# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the step-handler catalog from the committed e2e handler-types fixture.

Step handlers ship as out-of-tree plugin wheels. The fixture
``apps/ui/e2e/fixtures/step-handler-types.json`` - a real
``GET /flows/step-handler-types`` response - is this page's input rather than
the live registry, so generation stays deterministic and independent of which
optional wheels happen to be installed in the generating environment.

That indirection is only safe because the fixture is *gated*:
``tests/docs/test_step_handler_fixture_sync.py`` compares it against a live
dump of the installed wheels (``task docs:verify-fixtures``), and
``task docs:fixtures:refresh`` regenerates both the fixture and this page.
Without that gate the page silently described a stale handler set - it once
omitted 19 config fields across 13 handlers, ``container.run``'s
egress-firewall controls among them.

The page still documents the *pinned* wheel set, which is not necessarily the
set a given deployment installs; that scope note is rendered on the page, and a
live instance self-documents its real plugin set at Settings → Installed
Plugins.
"""

from __future__ import annotations

import json
from typing import Any

from scripts.docs_gen.common import (
    REPO_ROOT,
    code_span,
    escape_markup,
    finalize,
    page_header,
    table,
)

OUTPUT = "docs/reference/step-handlers.md"
SOURCES = ["apps/ui/e2e/fixtures/step-handler-types.json"]

FIXTURE_PATH = REPO_ROOT / "apps/ui/e2e/fixtures/step-handler-types.json"


def _schema_type(prop: dict[str, Any]) -> str:
    """Render a JSON-Schema property's type compactly.

    An optional field (``anyOf`` with ``null``, as pydantic writes
    ``int | None``) reads as its type ``, or empty``.
    """
    if "anyOf" in prop and "enum" not in prop and "type" not in prop:
        options = [option for option in prop["anyOf"] if isinstance(option, dict)]
        types = [_schema_type(option) for option in options if option.get("type") != "null"]
        optional = len(types) < len(options)
        rendered = " / ".join(dict.fromkeys(types)) or "null"
        return f"{rendered}, or empty" if optional and types else rendered
    if "enum" in prop:
        return "enum: " + ", ".join(str(v) for v in prop["enum"])
    type_name = prop.get("type")
    if isinstance(type_name, list):
        return " / ".join(str(t) for t in type_name)
    if type_name == "array":
        items = prop.get("items") or {}
        item_type = items.get("type", "object")
        return f"array of {item_type}"
    return str(type_name or "object")


def _schema_default(prop: dict[str, Any]) -> str:
    """Render a JSON-Schema property's default value."""
    if "default" not in prop:
        return ""
    return code_span(json.dumps(prop["default"], sort_keys=True))


def _config_table(schema: dict[str, Any]) -> str:
    """Render a handler's top-level config fields as a table."""
    properties = schema.get("properties") or {}
    if not properties:
        return "This handler takes no configuration.\n"
    required = set(schema.get("required") or [])
    rows = []
    for key, prop in properties.items():
        label = prop.get("title") or ""
        description = prop.get("description") or ""
        text = label if label else ""
        if description and description.lower() != label.lower():
            text = f"{label} — {description}" if label else description
        if key in required:
            text = f"{text} (required)".strip()
        rows.append((code_span(key), _schema_type(prop), _schema_default(prop), text))
    return table(("Key", "Type", "Default", "Description"), rows)


def render() -> str:
    """Render the step-handler catalog page."""
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    items = sorted(fixture["items"], key=lambda item: item["handler_id"])
    visible = [item for item in items if not item.get("hidden")]
    hidden = [item for item in items if item.get("hidden")]

    sections: list[str] = []
    for item in visible:
        heading = f"## {code_span(item['handler_id'])}\n\n"
        display_name = escape_markup(str(item.get("display_name") or item["handler_id"]))
        meta_bits = [f"**{display_name}**"]
        if item.get("category"):
            meta_bits.append(f"category: {escape_markup(str(item['category']))}")
        kinds = item.get("supported_kinds") or []
        if kinds:
            meta_bits.append("kinds: " + ", ".join(code_span(k) for k in sorted(kinds)))
        section = heading + " · ".join(meta_bits) + "\n\n"
        if item.get("description"):
            section += escape_markup(item["description"].strip()) + "\n\n"
        section += _config_table(item.get("config_schema") or {})
        sections.append(section)

    hidden_section = ""
    if hidden:
        hidden_rows = [
            (code_span(item["handler_id"]), item.get("description") or "") for item in hidden
        ]
        hidden_section = (
            "## Internal handlers\n"
            "\n"
            "These handlers are registered but hidden from the step palette; "
            "flows use them indirectly (for example through notification or "
            "monitor nodes).\n"
            "\n" + table(("Handler", "Description"), hidden_rows)
        )

    body = (
        "# Step Handler Catalog\n"
        "\n"
        "> **Scope:** this catalog documents the handler set shipped with the "
        "demo/e2e plugin wheels. Handlers are pluggable and installed per "
        "instance — your instance lists its live handler set under "
        "**Settings → Installed Plugins**, and the flow editor's step palette shows the "
        "same configuration forms rendered from these schemas. In the app, "
        "the Help drawer's **Installed Handlers** topic (on the flow editor) "
        "shows the live catalog instead of this pinned one, including each "
        "handler's own documentation page when its plugin ships one.\n"
        "\n"
        "Handlers are grouped into namespaces by their id prefix (for example "
        f"{code_span('netcli.*')} for network-CLI steps). Configuration tables "
        "list top-level fields; nested objects are edited structurally in the "
        "flow editor.\n"
        "\n" + "\n".join(sections) + ("\n" + hidden_section if hidden_section else "")
    )
    return finalize(page_header(SOURCES) + "\n" + body)
