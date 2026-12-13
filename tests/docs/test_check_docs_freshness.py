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


WORKFLOW = """jobs:
  build:
    steps:
      - uses: actions/checkout@{a} # v5
      - run: make
  publish:
    steps:
      - uses: org/act@{b}
"""


def test_a_pin_moved_to_another_sha_of_the_same_action_is_pin_only() -> None:
    before = WORKFLOW.format(a=SHA_A, b=SHA_A)
    after = WORKFLOW.format(a=SHA_B, b=SHA_B).replace("# v5", "# v6")
    assert check_docs_freshness.is_pin_only_change(before, after)


def test_a_moved_step_another_action_or_any_other_line_is_not_pin_only() -> None:
    before = WORKFLOW.format(a=SHA_A, b=SHA_A)
    pinned = WORKFLOW.format(a=SHA_B, b=SHA_B)
    other_action = pinned.replace("actions/checkout@", "evil/checkout@")
    other_line = pinned.replace("run: make", "run: make release")
    tag_pin = pinned.replace(f"actions/checkout@{SHA_B}", "actions/checkout@v6")
    # The checkout step leaves `build` for `publish`, unchanged and at the same SHA.
    moved = before.replace(f"      - uses: actions/checkout@{SHA_A} # v5\n", "").replace(
        f"      - uses: org/act@{SHA_A}\n",
        f"      - uses: org/act@{SHA_A}\n      - uses: actions/checkout@{SHA_A} # v5\n",
    )
    for after in (other_action, other_line, tag_pin, moved, before):
        assert not check_docs_freshness.is_pin_only_change(before, after)


def test_a_quoted_pin_moved_to_another_sha_is_pin_only() -> None:
    before = WORKFLOW.format(a=SHA_A, b=SHA_A).replace(
        f"uses: org/act@{SHA_A}", f'uses: "org/act@{SHA_A}"'
    )
    after = before.replace(SHA_A, SHA_B)
    assert check_docs_freshness.is_pin_only_change(before, after)
    unbalanced = before.replace(f'"org/act@{SHA_A}"', f'"org/act@{SHA_B}')
    assert not check_docs_freshness.is_pin_only_change(before, unbalanced)


DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DOCKERFILE = """# syntax=docker/dockerfile:1.29@sha256:{a}
ARG GO_IMAGE_DIGEST=sha256:{b}
FROM golang:1.26-bookworm@${{GO_IMAGE_DIGEST}} AS builder
FROM python:3.12-slim@sha256:{a} AS base
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:{b} /uv /usr/local/bin/uv
RUN uv sync --frozen
"""


def test_an_image_digest_moved_to_another_digest_is_digest_only() -> None:
    before = DOCKERFILE.format(a=DIGEST_A, b=DIGEST_A)
    after = DOCKERFILE.format(a=DIGEST_B, b=DIGEST_B)
    assert check_docs_freshness.is_digest_only_change(before, after)
    assert check_docs_freshness.is_cosmetic_change("deploy/compose/Dockerfile.api", before, after)
    assert check_docs_freshness.is_cosmetic_change(".clusterfuzzlite/Dockerfile", before, after)
    compose = "services:\n  temporal:\n    image: temporalio/server:1.29@sha256:{d}\n"
    assert check_docs_freshness.is_cosmetic_change(
        "deploy/compose/docker-compose.otel.yml",
        compose.format(d=DIGEST_A),
        compose.format(d=DIGEST_B),
    )


def test_a_new_tag_image_or_line_or_an_added_digest_is_not_digest_only() -> None:
    before = DOCKERFILE.format(a=DIGEST_A, b=DIGEST_A)
    moved = DOCKERFILE.format(a=DIGEST_B, b=DIGEST_B)
    new_tag = moved.replace("uv:0.13.15@", "uv:0.14.0@")
    new_image = moved.replace("python:3.12-slim@", "python:3.13-slim@")
    other_line = moved.replace("uv sync --frozen", "uv sync --frozen --all-extras")
    unpinned = before.replace(f"python:3.12-slim@sha256:{DIGEST_A}", "python:3.12-slim")
    for after in (new_tag, new_image, other_line, before):
        assert not check_docs_freshness.is_digest_only_change(before, after)
    # Pinning an image that had no digest changes what is built from.
    assert not check_docs_freshness.is_digest_only_change(unpinned, before)
    # A longer hex run is not a digest, so it is not blanked.
    assert not check_docs_freshness.is_digest_only_change(
        before.replace(DIGEST_A, DIGEST_A + "a", 1), before.replace(DIGEST_A, DIGEST_B + "b", 1)
    )


def test_a_checksum_outside_an_image_reference_is_not_digest_only() -> None:
    """A sha256 in a RUN line, an unused ARG or a compose value is a checksum, not an image pin."""
    before = DOCKERFILE.format(a=DIGEST_A, b=DIGEST_A)
    # A download checked against its sha256 in a RUN line is a build input, not an image pin.
    run_check = "RUN echo 'sha256:{d}  tool.tgz' | sha256sum -c -\n"
    assert not check_docs_freshness.is_digest_only_change(
        before + run_check.format(d=DIGEST_A), before + run_check.format(d=DIGEST_B)
    )
    # An ARG digest that no image reference uses is a checksum like any other.
    unused_arg = "ARG TOOL_SHA256=sha256:{d}\n"
    assert not check_docs_freshness.is_digest_only_change(
        unused_arg.format(d=DIGEST_A) + before, unused_arg.format(d=DIGEST_B) + before
    )
    # An `@` outside an image line does not make a checksum an image digest,
    # nor does it make an ARG one: only an image line's use counts.
    run_ref = "RUN fetch tool@sha256:{d} && fetch other@${{TOOL_SHA256}}\n"
    assert not check_docs_freshness.is_digest_only_change(
        unused_arg.format(d=DIGEST_A) + before + run_ref.format(d=DIGEST_A),
        unused_arg.format(d=DIGEST_B) + before + run_ref.format(d=DIGEST_A),
    )
    assert not check_docs_freshness.is_digest_only_change(
        before + run_ref.format(d=DIGEST_A), before + run_ref.format(d=DIGEST_B)
    )
    # A RUN line with an image mount: only the mount's image is a reference,
    # not the command that follows it.
    mount_run = "RUN --mount=type=bind,from=alpine,target=/mnt echo @${{TOOL_SHA256}}\n"
    assert not check_docs_freshness.is_digest_only_change(
        unused_arg.format(d=DIGEST_A) + before + mount_run.format(),
        unused_arg.format(d=DIGEST_B) + before + mount_run.format(),
    )
    # Mount syntax inside the command is text, not one of RUN's own options.
    echoed = "RUN echo --mount=type=bind,from=alpine@${{TOOL_SHA256}}\n"
    assert not check_docs_freshness.is_digest_only_change(
        unused_arg.format(d=DIGEST_A) + before + echoed.format(),
        unused_arg.format(d=DIGEST_B) + before + echoed.format(),
    )
    mounted = (
        "RUN --network=none --mount=type=cache,target=/c "
        "--mount=type=bind,from=alpine:3@sha256:{d},target=/mnt true\n"
    )
    assert check_docs_freshness.is_digest_only_change(
        before + mounted.format(d=DIGEST_A), before + mounted.format(d=DIGEST_B)
    )
    # Only a service's own `image:` key is an image; one under `environment:`
    # (or anywhere else) is a value like any other.
    env_image = "services:\n  api:\n    environment:\n      image: bundle@sha256:{d}\n"
    assert not check_docs_freshness.is_cosmetic_change(
        "deploy/compose/docker-compose.otel.yml",
        env_image.format(d=DIGEST_A),
        env_image.format(d=DIGEST_B),
    )
    for value in ("sha256:{d}", "bundle@sha256:{d}"):
        compose = "services:\n  api:\n    environment:\n      BUNDLE: " + value + "\n"
        assert not check_docs_freshness.is_cosmetic_change(
            "deploy/compose/docker-compose.otel.yml",
            compose.format(d=DIGEST_A),
            compose.format(d=DIGEST_B),
        )


def test_only_dockerfiles_and_compose_files_get_the_digest_rule() -> None:
    before = DOCKERFILE.format(a=DIGEST_A, b=DIGEST_A)
    after = DOCKERFILE.format(a=DIGEST_B, b=DIGEST_B)
    assert not check_docs_freshness.is_cosmetic_change("docs/features/sbom.md", before, after)
    assert not check_docs_freshness.is_cosmetic_change("deploy/compose/Taskfile.yml", before, after)
    assert check_docs_freshness.is_image_file("deploy/compose/Dockerfile.ui.prod")
    assert check_docs_freshness.is_image_file("deploy/worker.Dockerfile")
    assert check_docs_freshness.is_image_file("compose.yaml")
    assert not check_docs_freshness.is_image_file("deploy/compose/.env.prod.example")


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
    assert check_docs_freshness.is_cosmetic_change("uv.lock", before, after)


def test_a_uv_lock_with_a_new_link_or_marker_is_not_cosmetic() -> None:
    new_link = _uv(extra_dep=', { name = "other" }')
    new_marker = _uv(extra_dep=', { name = "lib", marker = "sys_platform == \'win32\'" }')
    moved_source = _uv().replace('editable = "."', 'editable = "apps/app"')
    for after in (new_link, new_marker, moved_source):
        assert not check_docs_freshness.is_cosmetic_change("uv.lock", _uv(), after)


TWO_LIBS = """version = 1
requires-python = ">=3.12"

[[package]]
name = "app"
version = "1.0.0"
source = {{ editable = "." }}
dependencies = [{{ name = "lib", version = "{target}" }}]

[[package]]
name = "lib"
version = "{old}"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "lib"
version = "{new}"
source = {{ registry = "https://pypi.org/simple" }}
"""


def test_a_link_retargeted_between_locked_versions_is_not_cosmetic() -> None:
    before = TWO_LIBS.format(target="1.0.0", old="1.0.0", new="2.0.0")
    retargeted = TWO_LIBS.format(target="2.0.0", old="1.0.0", new="2.0.0")
    bumped = TWO_LIBS.format(target="1.0.1", old="1.0.1", new="2.0.0")
    # A bump past the other locked version: uv now writes 2.0.0 first.
    crossed = TWO_LIBS.format(target="3.0.0", old="2.0.0", new="3.0.0")
    assert not check_docs_freshness.is_cosmetic_change("uv.lock", before, retargeted)
    assert check_docs_freshness.is_cosmetic_change("uv.lock", before, bumped)
    assert check_docs_freshness.is_cosmetic_change("uv.lock", before, crossed)


TWO_APPS = """version = 1
requires-python = ">=3.12"

[[package]]
name = "app"
version = "{app_one}"
source = {{ registry = "https://pypi.org/simple" }}
dependencies = [{{ name = "lib", version = "{one_target}" }}{one_extra}]

[[package]]
name = "app"
version = "{app_two}"
source = {{ registry = "https://pypi.org/simple" }}
dependencies = [{{ name = "lib", version = "{two_target}" }}{two_extra}]

[[package]]
name = "lib"
version = "1.0.0"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "lib"
version = "2.0.0"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "other"
version = "1.0.0"
source = {{ registry = "https://pypi.org/simple" }}
"""


def _two_apps(**fields: str) -> str:
    values = {
        "app_one": "1.0.0",
        "app_two": "2.0.0",
        "one_target": "1.0.0",
        "two_target": "2.0.0",
        "one_extra": "",
        "two_extra": "",
    }
    values.update(fields)
    return TWO_APPS.format(**values)


def test_links_swapped_between_versions_of_one_owner_are_not_cosmetic() -> None:
    swapped = _two_apps(one_target="2.0.0", two_target="1.0.0")
    assert not check_docs_freshness.is_cosmetic_change("uv.lock", _two_apps(), swapped)


def test_a_link_moved_between_versions_of_one_owner_is_not_cosmetic() -> None:
    other = ', { name = "other" }'
    before, moved = _two_apps(one_extra=other), _two_apps(two_extra=other)
    assert not check_docs_freshness.is_cosmetic_change("uv.lock", before, moved)


def test_an_owner_version_bump_with_the_same_links_is_cosmetic() -> None:
    bumped = _two_apps(app_one="1.1.0")
    # A bump past the other locked version: uv now writes 2.0.0 first.
    crossed = _two_apps(app_one="2.0.0", app_two="3.0.0", one_target="2.0.0", two_target="1.0.0")
    assert check_docs_freshness.is_cosmetic_change("uv.lock", _two_apps(), bumped)
    assert check_docs_freshness.is_cosmetic_change("uv.lock", _two_apps(), crossed)
    retargeted = _two_apps(app_one="1.1.0", one_target="2.0.0")
    assert not check_docs_freshness.is_cosmetic_change("uv.lock", _two_apps(), retargeted)


def test_owner_bumps_that_keep_their_links_are_cosmetic_however_they_cross() -> None:
    crossed = _two_apps(app_one="2.0.0", app_two="3.0.0", one_target="2.0.0", two_target="1.0.0")
    # The index URL is not structure: app 2.0.0 still pairs with itself.
    moved_index = crossed.replace("https://pypi.org/simple", "https://mirror.example/simple")
    # Both owners bumped, app 1 past app 2: each still keeps its own link.
    both = _two_apps(app_one="2.1.0", app_two="3.0.0", one_target="2.0.0", two_target="1.0.0")
    for after in (moved_index, both):
        assert check_docs_freshness.is_cosmetic_change("uv.lock", _two_apps(), after)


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
        "apps/ui/package-lock.json", _npm(NPM_BASE), _npm(bumped)
    )


def test_a_package_lock_with_a_new_package_or_changed_flag_is_not_cosmetic() -> None:
    new_package = {**NPM_BASE, "node_modules/b": {"version": "1.0.0"}}
    now_dev = {**NPM_BASE, "node_modules/a": {**NPM_BASE["node_modules/a"], "dev": True}}
    new_license = {
        **NPM_BASE,
        "node_modules/a": {**NPM_BASE["node_modules/a"], "license": "GPL-3.0"},
    }
    a = NPM_BASE["node_modules/a"]
    now_link = {**NPM_BASE, "node_modules/a": {**a, "link": True}}
    bundles = {**NPM_BASE, "node_modules/a": {**a, "bundleDependencies": ["c"]}}
    optional_peer = {
        **NPM_BASE,
        "node_modules/a": {**a, "peerDependenciesMeta": {"c": {"optional": True}}},
    }
    for after in (new_package, now_dev, new_license, now_link, bundles, optional_peer):
        assert not check_docs_freshness.is_cosmetic_change(
            "apps/ui/package-lock.json", _npm(NPM_BASE), _npm(after)
        )


def test_two_copies_reaching_one_version_is_not_cosmetic() -> None:
    """The SBOM merges copies at one version into one component, so its count moves."""
    nested = {
        **NPM_BASE,
        "node_modules/b": {"version": "5.0.1"},
        "node_modules/a/node_modules/b": {"version": "3.4.3"},
    }
    merged = {**nested, "node_modules/a/node_modules/b": {"version": "5.0.1"}}
    bumped = {**nested, "node_modules/a/node_modules/b": {"version": "3.4.4"}}
    assert not check_docs_freshness.is_cosmetic_change(
        "apps/ui/package-lock.json", _npm(nested), _npm(merged)
    )
    assert check_docs_freshness.is_cosmetic_change(
        "apps/ui/package-lock.json", _npm(nested), _npm(bumped)
    )


def test_added_deleted_and_other_files_are_never_cosmetic() -> None:
    pinned = WORKFLOW.format(a=SHA_A, b=SHA_A)
    assert not check_docs_freshness.is_cosmetic_change(".github/workflows/ci.yml", None, pinned)
    assert not check_docs_freshness.is_cosmetic_change("uv.lock", _uv(), None)
    assert not check_docs_freshness.is_cosmetic_change("scripts/generate-sbom.py", "a", "b")
