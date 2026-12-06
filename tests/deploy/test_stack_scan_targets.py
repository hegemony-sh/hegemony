# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The image list the daily stack scan works from.

What goes wrong here is silent: an image the scan never sees has no alerts, and
nobody notices that absence. So the tests hold the list against the deploy tree
itself, and check that the categories, which key each image's alert history in
code scanning, stay distinct and do not move with a version bump.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts import stack_scan_targets as targets_module  # noqa: E402
from scripts.image_inventory import collect_references  # noqa: E402


def test_every_third_party_service_image_is_scanned() -> None:
    scanned = {image for _, image in targets_module.targets(REPO_ROOT)}
    expected = set()
    for reference in collect_references(REPO_ROOT):
        if reference.role != "service" or reference.source.name in targets_module.EXCLUDED_SOURCES:
            continue
        image = targets_module.resolve(targets_module.bare(reference.raw))
        if image is not None and not image.startswith(targets_module.OWN_PREFIX):
            expected.add(image)
    assert scanned == expected
    # Independent of resolve(): the only reference it may drop is one whose tag
    # is a required variable (${VAR:?...} or ${VAR?...}), which has no version
    # to scan. Anything else dropped would go unscanned without a sound, so a
    # plain ${VAR} with no default fails here on purpose: give it a default, or
    # make it required, and the scan knows what to do with it.
    for reference in collect_references(REPO_ROOT):
        if reference.role != "service" or reference.source.name in targets_module.EXCLUDED_SOURCES:
            continue
        raw = targets_module.bare(reference.raw)
        if targets_module.resolve(raw) is None:
            assert re.search(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?\?", raw), raw
    # The images the stack cannot run without; a parser regression that drops
    # one of them must fail here, not leave it unscanned.
    names = {image.split(":", 1)[0] for image in scanned}
    assert {"postgres", "caddy", "temporalio/server", "openbao/openbao"} <= names


def test_own_images_and_the_temporal_upgrade_steps_are_left_out() -> None:
    images = [image for _, image in targets_module.targets(REPO_ROOT)]
    assert not [image for image in images if image.startswith(targets_module.OWN_PREFIX)]
    assert not [image for image in images if "@sha256:" in image]


def test_categories_are_distinct() -> None:
    slugs = [slug for slug, _ in targets_module.targets(REPO_ROOT)]
    assert len(slugs) == len(set(slugs))


@pytest.mark.parametrize(
    ("image", "slug"),
    [
        ("docker:29-dind", "docker-dind"),
        ("docker:30-dind", "docker-dind"),
        ("docker:29-cli", "docker-cli"),
        ("caddy:2.11-alpine", "caddy-alpine"),
        ("keycloak/keycloak:26.8.2", "keycloak-keycloak"),
        ("ghcr.io/project-zot/zot:v2.1.21", "ghcr-io-project-zot-zot"),
        ("temporalio/ui:2.59.0", "temporalio-ui"),
        ("localhost:5000/team/image:1.2", "localhost-5000-team-image"),
        ("postgres@sha256:" + "0" * 64, "postgres"),
    ],
)
def test_a_category_keeps_the_variant_and_drops_the_version(image: str, slug: str) -> None:
    assert targets_module.category(image) == slug


@pytest.mark.parametrize(
    ("raw", "cleaned"),
    [
        ('"caddy:2.11-alpine"', "caddy:2.11-alpine"),
        ("'caddy:2.11-alpine'", "caddy:2.11-alpine"),
        ("caddy:2.11-alpine # the proxy", "caddy:2.11-alpine"),
        ('"caddy:2.11-alpine" # the proxy', "caddy:2.11-alpine"),
        ('"ghcr.io/hegemony-sh/hegemony/api:1.0.3"', "ghcr.io/hegemony-sh/hegemony/api:1.0.3"),
    ],
)
def test_yaml_quotes_and_comments_are_stripped(raw: str, cleaned: str) -> None:
    assert targets_module.bare(raw) == cleaned


def test_a_quoted_own_image_is_still_left_out(tmp_path: Path) -> None:
    compose = tmp_path / "deploy" / "compose"
    compose.mkdir(parents=True)
    (compose / "docker-compose.yml").write_text(
        "services:\n"
        "  api:\n"
        '    image: "ghcr.io/hegemony-sh/hegemony/api:1.0.3"\n'
        "  proxy:\n"
        '    image: "caddy:2.11-alpine" # the proxy\n',
        encoding="utf-8",
    )
    assert targets_module.targets(tmp_path) == [("caddy-alpine", "caddy:2.11-alpine")]


def test_an_own_image_named_through_a_default_is_left_out(tmp_path: Path) -> None:
    compose = tmp_path / "deploy" / "compose"
    compose.mkdir(parents=True)
    (compose / "docker-compose.yml").write_text(
        "services:\n"
        "  api:\n"
        "    image: ${API_IMAGE:-ghcr.io/hegemony-sh/hegemony/api:dev}\n"
        "  db:\n"
        "    image: postgres:${POSTGRES_TAG-15-alpine}\n",
        encoding="utf-8",
    )
    assert targets_module.targets(tmp_path) == [("postgres-alpine", "postgres:15-alpine")]


@pytest.mark.parametrize(
    ("raw", "resolved"),
    [
        (
            "ghcr.io/project-zot/zot:${HEGEMONY_REGISTRY_IMAGE_TAG:-v2.1.21}",
            "ghcr.io/project-zot/zot:v2.1.21",
        ),
        ("postgres:${POSTGRES_TAG-15-alpine}", "postgres:15-alpine"),
        ("${PROXY_IMAGE:-caddy:2.11-alpine}", "caddy:2.11-alpine"),
        ("caddy:2.11-alpine", "caddy:2.11-alpine"),
        ("ghcr.io/hegemony-sh/hegemony/api:${HEGEMONY_IMAGE_TAG:?required}", None),
        ("image:${TAG}", None),
        ("image:$TAG", None),
    ],
)
def test_a_variable_tag_resolves_to_its_default_or_not_at_all(
    raw: str, resolved: str | None
) -> None:
    assert targets_module.resolve(raw) == resolved


def test_two_images_in_one_category_are_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        targets_module,
        "targets",
        lambda _root: [
            ("postgres-alpine", "postgres:15-alpine"),
            ("postgres-alpine", "postgres:17-alpine"),
        ],
    )
    assert targets_module.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "postgres-alpine" in captured.err


def test_the_list_is_printed_one_category_image_and_repository_per_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert targets_module.main() == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines
    rows = [line.split(" ") for line in lines]
    assert all(len(row) == 3 for row in rows)
    # The workflow scans <repository>@<digest>: the repository must be the
    # image without its tag, never a reference that still carries one.
    for _slug, image, repository in rows:
        assert image.startswith(repository + ":")
        assert ":" not in repository.rsplit("/", 1)[-1]


def test_a_registry_port_stays_in_the_repository(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        targets_module,
        "targets",
        lambda _root: [
            ("caddy-alpine", "caddy:2.11-alpine"),
            ("localhost-5000-team-image", "localhost:5000/team/image:1.2"),
        ],
    )
    assert targets_module.main() == 0
    assert capsys.readouterr().out.splitlines() == [
        "caddy-alpine caddy:2.11-alpine caddy",
        "localhost-5000-team-image localhost:5000/team/image:1.2 localhost:5000/team/image",
    ]
