# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the docs-freshness gate's pure violation logic."""

from __future__ import annotations

import importlib.util
import json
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


SHA_A = "a" * 40
SHA_B = "b" * 40


def _diff(removed: list[str], added: list[str]) -> str:
    lines = ["--- a/.github/workflows/ci.yml", "+++ b/.github/workflows/ci.yml", "@@ -1 +1 @@"]
    return "\n".join([*lines, *(f"-{line}" for line in removed), *(f"+{line}" for line in added)])


def test_a_pin_moved_to_another_sha_of_the_same_action_is_pin_only() -> None:
    diff = _diff(
        [f"      - uses: actions/checkout@{SHA_A} # v5", f"        uses: org/act@{SHA_A}"],
        [f"      - uses: actions/checkout@{SHA_B} # v6", f"        uses: org/act@{SHA_B}"],
    )
    assert check_docs_freshness.is_pin_only_diff(diff)


def test_a_different_action_or_any_other_line_is_not_pin_only() -> None:
    other_action = _diff([f"- uses: actions/checkout@{SHA_A}"], [f"- uses: evil/checkout@{SHA_B}"])
    other_line = _diff(
        [f"- uses: actions/checkout@{SHA_A}", "  runs-on: ubuntu-latest"],
        [f"- uses: actions/checkout@{SHA_B}", "  runs-on: self-hosted"],
    )
    new_step = _diff([], [f"- uses: actions/checkout@{SHA_B}"])
    tag_pin = _diff([f"- uses: actions/checkout@{SHA_A}"], ["- uses: actions/checkout@v6"])
    for diff in (other_action, other_line, new_step, tag_pin):
        assert not check_docs_freshness.is_pin_only_diff(diff)


UV_LOCK = """version = 1
requires-python = ">=3.12"

[[package]]
name = "app"
version = "1.0.0"
source = {{ editable = "." }}
dependencies = [{{ name = "lib" }}{extra_dep}]

[[package]]
name = "lib"
version = "{lib_version}"
source = {{ registry = "https://pypi.org/simple" }}
sdist = {{ url = "https://example.invalid/lib-{lib_version}.tar.gz", hash = "sha256:{digest}" }}
"""


def _uv(lib_version: str = "1.0", digest: str = "0" * 64, extra_dep: str = "") -> str:
    return UV_LOCK.format(lib_version=lib_version, digest=digest, extra_dep=extra_dep)


def test_a_uv_lock_version_bump_is_cosmetic() -> None:
    before, after = _uv(), _uv(lib_version="1.1", digest="1" * 64)
    assert check_docs_freshness.is_cosmetic_change("uv.lock", before, after, "")


def test_a_uv_lock_with_a_new_link_or_marker_is_not_cosmetic() -> None:
    new_link = _uv(extra_dep=', { name = "other" }')
    new_marker = _uv(extra_dep=', { name = "lib", marker = "sys_platform == \'win32\'" }')
    for after in (new_link, new_marker):
        assert not check_docs_freshness.is_cosmetic_change("uv.lock", _uv(), after, "")


def _npm(packages: dict[str, dict]) -> str:
    return json.dumps({"lockfileVersion": 3, "packages": packages})


NPM_BASE = {
    "": {"version": "1.0.0", "dependencies": {"a": "^1"}},
    "node_modules/a": {"version": "1.0.0", "integrity": "sha512-x", "license": "MIT"},
}


def test_a_package_lock_version_bump_is_cosmetic() -> None:
    bumped = {
        "": {"version": "1.0.1", "dependencies": {"a": "^1"}},
        "node_modules/a": {"version": "1.2.0", "integrity": "sha512-y", "license": "MIT"},
    }
    assert check_docs_freshness.is_cosmetic_change(
        "apps/ui/package-lock.json", _npm(NPM_BASE), _npm(bumped), ""
    )


def test_a_package_lock_with_a_new_package_or_changed_flag_is_not_cosmetic() -> None:
    new_package = {**NPM_BASE, "node_modules/b": {"version": "1.0.0"}}
    now_dev = {**NPM_BASE, "node_modules/a": {**NPM_BASE["node_modules/a"], "dev": True}}
    new_license = {
        **NPM_BASE,
        "node_modules/a": {**NPM_BASE["node_modules/a"], "license": "GPL-3.0"},
    }
    for after in (new_package, now_dev, new_license):
        assert not check_docs_freshness.is_cosmetic_change(
            "apps/ui/package-lock.json", _npm(NPM_BASE), _npm(after), ""
        )


def test_added_deleted_and_other_files_are_never_cosmetic() -> None:
    pin = _diff([f"- uses: actions/checkout@{SHA_A}"], [f"- uses: actions/checkout@{SHA_B}"])
    assert not check_docs_freshness.is_cosmetic_change(".github/workflows/ci.yml", None, "x", pin)
    assert not check_docs_freshness.is_cosmetic_change("uv.lock", _uv(), None, "")
    assert not check_docs_freshness.is_cosmetic_change("scripts/generate-sbom.py", "a", "b", pin)
