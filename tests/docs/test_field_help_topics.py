# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every help topic a step setting names (`x_help`) opens a bundled help page.

A handler marks a setting whose effect needs explaining, such as the legacy
SSH opt-in, with ``x_help``; the step editor shows "What does this allow?"
under it (``FieldHelpLink``). A topic without a page would show no link at
all, so the explanation would silently disappear.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "apps/ui/e2e/fixtures/step-handler-types.json"
LINK = ROOT / "apps/ui/src/components/help/FieldHelpLink.tsx"
MANIFEST = ROOT / "apps/ui/src/generated/help-manifest.ts"


def _help_topics(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        topic = node.get("x_help")
        if isinstance(topic, str):
            yield topic
        for value in node.values():
            yield from _help_topics(value)
    elif isinstance(node, list):
        for value in node:
            yield from _help_topics(value)


def _wired_pages() -> dict[str, str]:
    block = LINK.read_text().split("FIELD_HELP_PAGES", 1)[1].split("};", 1)[0]
    return dict(re.findall(r"'([^']+)':\s*'([^']+)'", block))


def test_every_named_topic_opens_a_bundled_page() -> None:
    topics = set(_help_topics(json.loads(FIXTURE.read_text())))
    assert "legacy-ssh-algorithms" in topics, "the legacy SSH opt-in names its help topic"
    pages = _wired_pages()
    manifest = MANIFEST.read_text()
    for topic in sorted(topics):
        assert topic in pages, f"x_help topic {topic!r} has no page in FieldHelpLink.tsx"
        assert (ROOT / pages[topic]).is_file(), pages[topic]
        assert f'"{pages[topic]}"' in manifest, f"{pages[topic]} is not in the help bundle"
