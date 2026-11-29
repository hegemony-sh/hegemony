# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Documentation must not trigger npm auditing; audit inputs must still trigger it."""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
_GLOB_TOKENS = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}


def _jobs():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]


def _glob_match(path, pattern):
    # dorny/paths-filter matches with picomatch, where `*` stays inside one
    # path segment. fnmatch lets `*` cross `/`, so a pattern the real filter
    # never fires on (`apps/ui/*.mjs` for a script in apps/ui/scripts) would
    # still pass here.
    parts = re.split(r"(\*\*/|\*\*|\*)", pattern)
    regex = "".join(_GLOB_TOKENS.get(part, re.escape(part)) for part in parts)
    return re.fullmatch(regex, path) is not None


def test_audit_runs_on_its_own_inputs_without_narrowing_ui_builds():
    jobs = _jobs()
    audit = jobs["audit-ui"]
    assert "changes" in audit["needs"]
    # The whole condition, not its parts: `!cancelled()` survives the skipped
    # changes job on pushes, and `&&` in place of `||` would never run at all.
    assert audit["if"] == (
        "${{ !cancelled() && (github.event_name == 'push'"
        " || needs.changes.outputs.ui_audit == 'true') }}"
    )
    # Fail-open like every other area, and always on for a pull request into
    # an N.x line, which has no push run to audit after the merge.
    assert jobs["changes"]["outputs"]["ui_audit"] == (
        "${{ (steps.filter.outcome == 'failure' || (github.base_ref != ''"
        " && github.base_ref != 'main'))"
        " && 'true' || steps.filter.outputs.ui_audit }}"
    )
    assert "needs.changes.outputs.ui == 'true'" in jobs["typecheck-ui"]["if"]
    assert "npm run audit:ci" in [step.get("run") for step in audit["steps"]]


@pytest.mark.parametrize(
    ("path", "audited"),
    [
        ("docs/guides/approvals.md", False),
        ("apps/ui/src/generated/help/approvals.md", False),
        ("apps/ui/src/App.tsx", False),
        ("apps/api/openapi.json", False),
        # Dependency inputs that npm audit never reads.
        ("uv.lock", False),
        ("pyproject.toml", False),
        ("deploy/compose/Dockerfile.api", False),
        ("sbom/hegemony-ui.cdx.json", False),
        ("THIRD-PARTY-LICENSES.json", False),
        ("apps/ui/package.json", True),
        ("apps/ui/package-lock.json", True),
        ("apps/ui/.npmrc", True),
        ("apps/ui/scripts/audit-ci.mjs", True),
        ("apps/ui/scripts/audit-policy.mjs", True),
        (".github/workflows/ci.yml", True),
    ],
)
def test_ui_audit_filter_covers_audit_inputs_only(path, audited):
    changes = _jobs()["changes"]
    filter_step = next(step for step in changes["steps"] if step.get("id") == "filter")
    patterns = yaml.safe_load(filter_step["with"]["filters"])["ui_audit"]
    assert any(_glob_match(path, pattern) for pattern in patterns) is audited


@pytest.mark.parametrize(
    ("path", "pattern", "matched"),
    [
        ("apps/ui/scripts/audit-ci.mjs", "apps/ui/scripts/audit-*.mjs", True),
        ("apps/ui/scripts/audit-ci.mjs", "apps/ui/*.mjs", False),
        ("apps/ui/src/App.tsx", "apps/ui/**", True),
        ("README.md", "**/*.md", True),
        ("docs/guides/approvals.md", "**/*.md", True),
    ],
)
def test_glob_match_follows_paths_filter_rules(path, pattern, matched):
    assert _glob_match(path, pattern) is matched
