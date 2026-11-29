# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the docs-freshness gate's pure violation logic."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from scripts.docs_gen.docs_map import MappedEntry

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script_module():
    spec = importlib.util.spec_from_file_location(
        "check_docs_freshness", REPO_ROOT / "scripts/check-docs-freshness.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check_docs_freshness = _load_script_module()

MAPPED = MappedEntry(
    key="route:webhooks",
    docs=("docs/features/webhooks.md",),
    watch=("apps/ui/src/pages/Webhook*.tsx",),
)
OPTED_OUT = MappedEntry(key="route:runs", docs=(), watch=(), reason="backlog")


def test_source_change_without_doc_is_a_violation() -> None:
    """Touching a watched source without the mapped doc trips the gate."""
    violations = check_docs_freshness.find_violations(
        [MAPPED], ["apps/ui/src/pages/WebhookForm.tsx"]
    )
    assert len(violations) == 1
    assert violations[0].entry.key == "route:webhooks"
    assert violations[0].changed == ("apps/ui/src/pages/WebhookForm.tsx",)


def test_source_change_with_doc_passes() -> None:
    """Changing the mapped doc in the same diff satisfies the gate."""
    violations = check_docs_freshness.find_violations(
        [MAPPED],
        ["apps/ui/src/pages/WebhookForm.tsx", "docs/features/webhooks.md"],
    )
    assert violations == []


def test_unrelated_change_passes() -> None:
    """Diffs that do not touch watched sources never trip the gate."""
    violations = check_docs_freshness.find_violations([MAPPED], ["apps/api/main.py"])
    assert violations == []


def test_opted_out_entries_are_skipped() -> None:
    """docs: none entries are never enforced."""
    violations = check_docs_freshness.find_violations([OPTED_OUT], ["apps/ui/src/pages/Runs.tsx"])
    assert violations == []


def test_glob_crosses_directories() -> None:
    """fnmatch semantics: * crosses / so directory globs cover nested files."""
    entry = MappedEntry(
        key="subsystem:flow-interface",
        docs=("docs/features/flow-interface-builder.md",),
        watch=("apps/api/services/flow_interface/*",),
    )
    violations = check_docs_freshness.find_violations(
        [entry], ["apps/api/services/flow_interface/field_types/core.py"]
    )
    assert len(violations) == 1


def test_trailer_regex_accepts_reason_and_rejects_empty() -> None:
    """The Docs-Not-Needed trailer needs a non-empty reason on the same line."""
    trailer_re = check_docs_freshness.TRAILER_RE
    assert trailer_re.search("fix(ui): tweak\n\nDocs-Not-Needed: pure refactor\n")
    assert not trailer_re.search("fix(ui): tweak\n\nDocs-Not-Needed:\n")
    assert not trailer_re.search("fix(ui): mentions Docs-Not-Needed: inline")
