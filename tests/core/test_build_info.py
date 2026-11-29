# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The build metadata a process reports: release, commit and build date."""

from __future__ import annotations

from pathlib import Path

import pytest

from packages.core.version import (
    BUILD_COMMIT_ENV,
    BUILD_DATE_ENV,
    HEGEMONY_VERSION,
    UNKNOWN,
    get_build_info,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def test_reads_commit_and_date_stamped_by_the_image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BUILD_COMMIT_ENV, COMMIT)
    monkeypatch.setenv(BUILD_DATE_ENV, "2026-11-18T10:00:00Z")

    build = get_build_info()

    assert build.version == HEGEMONY_VERSION
    assert build.commit == COMMIT
    assert build.build_date == "2026-11-18T10:00:00Z"
    assert build.log_fields() == {
        "hegemony_version": HEGEMONY_VERSION,
        "build_commit": COMMIT,
        "build_date": "2026-11-18T10:00:00Z",
    }


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_or_blank_values_read_unknown(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    """Outside a published image nothing is stamped, and a blank build-arg is not a value."""
    for name in (BUILD_COMMIT_ENV, BUILD_DATE_ENV):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    build = get_build_info()

    assert build.commit == UNKNOWN
    assert build.build_date == UNKNOWN


@pytest.mark.parametrize("image", ["api", "worker", "scheduler"])
def test_every_python_image_stamps_the_build(image: str) -> None:
    """The publish workflow passes both values; each image must turn them into its environment."""
    dockerfile = (REPO_ROOT / "deploy" / "compose" / f"Dockerfile.{image}").read_text(
        encoding="utf-8"
    )

    for name in (BUILD_COMMIT_ENV, BUILD_DATE_ENV):
        assert f"ARG {name}=unknown" in dockerfile
        assert f"{name}=${{{name}}}" in dockerfile


def test_publish_workflow_passes_the_build_values() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(
        encoding="utf-8"
    )

    assert (
        f"{BUILD_COMMIT_ENV}=${{{{ fromJSON(steps.meta.outputs.json).labels['org.opencontainers.image.revision'] }}}}"
        in workflow
    )
    assert (
        f"{BUILD_DATE_ENV}=${{{{ fromJSON(steps.meta.outputs.json).labels['org.opencontainers.image.created'] }}}}"
        in workflow
    )


def test_bump_script_still_matches_the_version_line() -> None:
    """scripts/bump-version.sh rewrites ``__version__ = "..."`` with an anchored sed."""
    source = (REPO_ROOT / "packages" / "core" / "version.py").read_text(encoding="utf-8")

    assert f'\n__version__ = "{HEGEMONY_VERSION}"\n' in source
