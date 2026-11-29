# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The step SDK range: the floor and pin it reads, and the floor's wheel it fetches."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from scripts.release.manifest import ReleaseNotFoundError, ResolverError
from scripts.release.pins import ReleaseTrainError
from scripts.release.sdk_range import find_wheel, main, sdk_bounds, sdk_floor
from tests.release.conftest import SiblingSpec, Workspace, build_workspace

FLOOR_WHEEL = "hegemony_step_sdk-1.0.0-py3-none-any.whl"
FLOOR_BYTES = b"the 1.0.0 wheel"


def _workspace(tmp_path: Path, floor: str = "1.0.0", sdk: str = "1.0.2") -> Workspace:
    workspace = build_workspace(
        tmp_path,
        [
            SiblingSpec(
                "hegemony-step-plugins",
                "hegemony-step-sdk",
                "0.58.0",
                {"plugins/steps_general": "hegemony-steps-general"},
                sdk_version=sdk,
            )
        ],
    )
    workspace.write_pyproject(
        {
            "dependencies": [f"hegemony-step-sdk>={floor},<1.1.0"],
            "api": ["hegemony-steps-general>=0.58.0,<0.59.0"],
        }
    )
    return workspace


class FakeReleases:
    """Releases v0.56.0..v0.58.0: the first two published SDK 1.0.0, the last 1.0.2."""

    def __init__(self, *, corrupt: bool = False, newer: int = 0, failing: str = "") -> None:
        self.corrupt = corrupt
        self.asked: list[str] = []
        #: Releases after v0.58.0 that publish SDK 1.0.2 too.
        self.newer = [f"v0.{59 + n}.0" for n in range(newer)]
        #: A tag whose lookup fails for another reason than a missing release.
        self.failing = failing

    def release_tags(self, repo_url: str) -> list[str]:
        assert repo_url == "https://github.com/hegemony-sh/hegemony-step-plugins"
        return ["v0.55.0", "v0.56.0", "v0.57.0", "v0.58.0", *self.newer]

    def sha256sums(self, owner: str, repo: str, tag: str) -> str:
        self.asked.append(tag)
        if tag == self.failing:
            raise ResolverError("HTTP 403: rate limit exceeded")
        if tag == "v0.55.0":
            raise ReleaseNotFoundError("no release")
        sdk = "1.0.0" if tag in ("v0.56.0", "v0.57.0") else "1.0.2"
        name = f"hegemony_step_sdk-{sdk}-py3-none-any.whl"
        digest = hashlib.sha256(FLOOR_BYTES).hexdigest()
        return f"{digest}  dist/{name}\n{'0' * 64}  dist/hegemony_steps_general-x.whl\n"

    def release_asset(self, owner: str, repo: str, tag: str, name: str) -> bytes:
        return b"tampered" if self.corrupt else FLOOR_BYTES


def test_the_bounds_are_the_floor_and_the_pinned_sdk(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    assert sdk_floor(workspace.pyproject) == "1.0.0"
    assert sdk_bounds(workspace.root) == ("1.0.0", "1.0.2")


def test_a_floor_above_the_pin_is_refused(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, floor="1.0.3")
    with pytest.raises(ReleaseTrainError, match="above the pinned SDK 1.0.2"):
        sdk_bounds(workspace.root)


def test_the_floor_wheel_comes_from_the_newest_release_that_has_it() -> None:
    releases = FakeReleases()
    tag, name, data = find_wheel(releases, "hegemony-sh", "1.0.0")
    assert (tag, name, data) == ("v0.57.0", FLOOR_WHEEL, FLOOR_BYTES)
    assert releases.asked == ["v0.58.0", "v0.57.0"]


def test_a_floor_older_than_many_releases_is_still_found() -> None:
    releases = FakeReleases(newer=150)
    tag, name, _ = find_wheel(releases, "hegemony-sh", "1.0.0")
    assert (tag, name) == ("v0.57.0", FLOOR_WHEEL)
    assert len(releases.asked) == 152


def test_a_lookup_failure_is_reported_not_skipped() -> None:
    """A refused token or a rate limit is not "no release publishes it"."""
    releases = FakeReleases(failing="v0.58.0")
    with pytest.raises(ResolverError, match="rate limit"):
        find_wheel(releases, "hegemony-sh", "1.0.0")
    assert releases.asked == ["v0.58.0"]


def test_a_wheel_that_does_not_match_its_checksum_is_refused() -> None:
    with pytest.raises(ResolverError, match="SHA256SUMS says"):
        find_wheel(FakeReleases(corrupt=True), "hegemony-sh", "1.0.0")


def test_a_version_no_release_published_is_reported() -> None:
    with pytest.raises(ResolverError, match="no release publishes hegemony-step-sdk 0.9.0"):
        find_wheel(FakeReleases(), "hegemony-sh", "0.9.0")


def test_the_cli_downloads_the_floor_wheel(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = _workspace(tmp_path)
    target = tmp_path / "wheels"

    assert main(["--root", str(workspace.root)]) == 0
    assert capsys.readouterr().out == "1.0.0 1.0.2\n"
    assert main(["--root", str(workspace.root), "--download", str(target)], FakeReleases()) == 0
    assert (target / FLOOR_WHEEL).read_bytes() == FLOOR_BYTES


def test_the_cli_downloads_nothing_when_the_floor_is_the_pin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = _workspace(tmp_path, sdk="1.0.0")
    target = tmp_path / "wheels"

    assert main(["--root", str(workspace.root), "--download", str(target)], FakeReleases()) == 0
    assert "nothing to download" in capsys.readouterr().out
    assert not target.exists()


@pytest.mark.parametrize(("code", "missing"), [(404, True), (401, False), (403, False)])
def test_only_a_missing_release_counts_as_not_found(
    monkeypatch: pytest.MonkeyPatch, code: int, missing: bool
) -> None:
    import urllib.error

    from scripts.release.manifest import GitHubResolver

    resolver = GitHubResolver("")

    def refuse(request, timeout):  # noqa: ANN001, ANN202
        raise urllib.error.HTTPError(request.full_url, code, "refused", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(resolver._opener, "open", refuse)
    with pytest.raises(ResolverError) as raised:
        resolver.sha256sums("hegemony-sh", "hegemony-step-plugins", "v0.56.0")
    assert isinstance(raised.value, ReleaseNotFoundError) is missing
