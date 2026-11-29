# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Guard the single source of truth for sibling repository pins.

Workflows check out the plugin siblings through the ``checkout-siblings``
composite action, which reads ``.github/plugin-pins.json``: one
``{"ref": <tag, branch or SHA>, "commit": <40-hex>}`` entry per repository.
These tests fail when a pin is malformed or when a workflow reintroduces a
hardcoded sibling SHA that a future pin bump would silently miss. The demo
repository is deliberately absent: it adopts platform releases, never the
reverse (docs/development/release-process.md).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PINS_PATH = REPO_ROOT / ".github" / "plugin-pins.json"
ACTION_PATH = REPO_ROOT / ".github" / "actions" / "checkout-siblings" / "action.yml"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

SIBLING_REPOS = {
    "hegemony-inventory-plugins",
    "hegemony-notification-plugins",
    "hegemony-secret-plugins",
    "hegemony-step-plugins",
}


def test_plugin_pins_file_pins_every_sibling() -> None:
    pins = json.loads(PINS_PATH.read_text(encoding="utf-8"))
    assert set(pins) == SIBLING_REPOS
    for repo, pin in pins.items():
        assert set(pin) == {"ref", "commit"}, f"{repo}: expected a ref and a commit, got {pin!r}"
        assert isinstance(pin["ref"], str) and pin["ref"].strip(), f"{repo}: empty ref"
        sha = pin["commit"]
        assert re.fullmatch(r"[0-9a-f]{40}", sha), f"{repo}: {sha!r} is not a full SHA"


def test_checkout_siblings_action_reads_the_pins_file() -> None:
    action = ACTION_PATH.read_text(encoding="utf-8")
    assert ".github/plugin-pins.json" in action


def test_pin_bumps_retrigger_the_docs_gates() -> None:
    """A pin bump changes the documented handler set, so it must re-run docs jobs.

    ``docs/reference/step-handlers.md`` is generated from the catalog the pinned
    step-handler wheels register. Without these two triggers, bumping a pin
    changes what the docs *should* say while ``docs-integrity`` (CI) and the
    ``docs-generate`` hook (local) both sit out the change.
    """
    ci = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    # `docs_sources` appears first in the job's `outputs:` block; the path list
    # lives in the paths-filter `filters:` block further down.
    assert "filters: |" in ci, "ci.yml no longer declares a paths-filter block"
    filters = ci.split("filters: |", 1)[1]
    docs_sources = filters.split("docs_sources:", 1)[1].split("doc_refs:", 1)[0]
    assert "'.github/plugin-pins.json'" in docs_sources, (
        "add '.github/plugin-pins.json' to the docs_sources paths-filter in ci.yml so a "
        "pin bump re-runs docs-integrity"
    )

    precommit = (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert r"\.github/plugin-pins\.json" in precommit, (
        "add .github/plugin-pins.json to the docs-generate hook's files regex in "
        ".pre-commit-config.yaml"
    )


def test_workflows_have_no_hardcoded_sibling_pins() -> None:
    """Full SHAs in workflows are only allowed on `uses:` action pins."""
    for workflow in sorted(WORKFLOWS_DIR.glob("*.yml")):
        for number, line in enumerate(workflow.read_text(encoding="utf-8").splitlines(), start=1):
            if re.search(r"\b[0-9a-f]{40}\b", line):
                assert "uses:" in line, f"{workflow.name}:{number}: {line.strip()}"


def test_workflows_use_the_checkout_siblings_action() -> None:
    """Every job needing the sibling plugin checkouts uses the shared action."""
    expected = {
        # python-checks, license-compliance, security-scans, lint-and-test,
        # objectstore-compat, registry-compat, postgres-tests. The licence gate
        # and pip-audit need the siblings because the api/worker extras they
        # scan resolve to editable path dependencies in the sibling plugin repos;
        # the two round trips and the PostgreSQL-only tests because
        # `uv sync --all-extras` resolves the same editable path dependencies.
        "ci.yml": 7,
        # security, license-compliance, objectstore-compat, registry-compat,
        # cron-compat, docker-scan. The round trips need the siblings because
        # `uv sync --all-extras` resolves editable sibling path dependencies.
        "ci-heavy.yml": 6,
        # build-and-push, attribution. The attribution job needs the siblings
        # for the same reason the licence gate does: it runs `uv sync --frozen`,
        # which resolves the first-party plugin wheels from local paths and
        # fails outright when those paths are absent.
        "docker-publish.yml": 2,
    }
    for name, count in expected.items():
        content = (WORKFLOWS_DIR / name).read_text(encoding="utf-8")
        actual = content.count("uses: ./.github/actions/checkout-siblings")
        assert actual == count, f"{name}: {actual} != {count}"
        # No legacy per-repo checkout steps may remain.
        assert "plugin sources" not in content, name
        assert "sibling checkout" not in content.replace("checkout-siblings", ""), name
