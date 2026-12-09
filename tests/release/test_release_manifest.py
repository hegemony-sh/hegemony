# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The release gate and the manifest it publishes.

``build`` must refuse a release whose pins are not released tags, and the
manifest it writes otherwise must have the fixed shape the demo repository
consumes. ``--check`` must accept a branch pin between releases without touching
the network. The network is a fake resolver throughout; the sibling checkouts
are real git repositories (see ``conftest.py``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scripts.release import manifest as manifest_module
from scripts.release.floors import check_floors
from scripts.release.manifest import (
    IMAGES,
    SCHEMA_VERSION,
    GitHubResolver,
    ResolverError,
    _parse_ls_remote,
    inspect,
    main,
    parse_sha256sums,
    wheel_for,
)
from scripts.release.pins import ReleaseTrainError, load_pins, pinned_versions, read_sibling
from tests.release.conftest import SiblingSpec, Workspace, build_workspace, digest_for, wheel_name

OTHER_COMMIT = "f" * 40


class FakeResolver:
    """Answers tag and asset lookups from the workspace, recording every call."""

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace
        self.tags: dict[tuple[str, str], str | None] = {}
        self.calls: list[tuple[str, ...]] = []
        for repo, spec in workspace.siblings.items():
            self.tags[(repo, spec.tag)] = workspace.commits[repo]

    def tag_commit(self, repo_url: str, tag: str) -> str | None:
        self.calls.append(("tag_commit", repo_url, tag))
        repo = repo_url.rpartition("/")[2]
        return self.tags.get((repo, tag))

    def sha256sums(self, owner: str, repo: str, tag: str) -> str:
        self.calls.append(("sha256sums", owner, repo, tag))
        return self.workspace.sha256sums(repo, tag)


class NetworkForbidden:
    """A resolver that fails the test if ``--check`` ever reaches for the network."""

    def tag_commit(self, repo_url: str, tag: str) -> str | None:
        raise AssertionError(f"--check asked the network about {repo_url} {tag}")

    def sha256sums(self, owner: str, repo: str, tag: str) -> str:
        raise AssertionError(f"--check asked the network for {repo} {tag} assets")


# --- build: the happy path ------------------------------------------------------


def test_build_writes_the_manifest_the_demo_consumes(workspace: Workspace) -> None:
    resolver = FakeResolver(workspace)
    report = inspect(workspace.root, build=True, resolver=resolver, version="3.2.0")

    assert report.ok, report.errors
    manifest = report.manifest
    assert manifest is not None
    assert manifest["schema_version"] == SCHEMA_VERSION
    assert manifest["platform"]["version"] == "3.2.0"
    assert (
        set(manifest["platform"]["images"])
        == set(IMAGES)
        == {
            "api",
            "worker",
            "scheduler",
            "ui",
            "egress-nflog",
        }
    )
    assert manifest["platform"]["images"]["api"] == "ghcr.io/hegemony-sh/hegemony/api:3.2.0"
    assert manifest["sdks"] == {"hegemony-inventory-sdk": "0.4.0", "hegemony-step-sdk": "0.3.1"}

    # Plugins in pins-file order; packages sorted by name; the SDK is not a package.
    assert [p["repo"] for p in manifest["plugins"]] == [
        "hegemony-inventory-plugins",
        "hegemony-step-plugins",
    ]
    inventory, steps = manifest["plugins"]
    assert inventory["tag"] == "v0.4.0"
    assert inventory["commit"] == workspace.commits["hegemony-inventory-plugins"]
    assert inventory["packages"] == [
        {
            "name": "hegemony-inventory-netbox",
            "version": "0.4.0",
            "wheel": "https://github.com/hegemony-sh/hegemony-inventory-plugins/releases/download/"
            "v0.4.0/hegemony_inventory_netbox-0.4.0-py3-none-any.whl",
            "sha256": digest_for(wheel_name("hegemony-inventory-netbox", "0.4.0")),
        }
    ]
    assert [p["name"] for p in steps["packages"]] == [
        "hegemony-probe-net",
        "hegemony-steps-general",
        "hegemony-transport-netmiko",
    ]
    for package in steps["packages"]:
        assert re.fullmatch(r"[0-9a-f]{64}", package["sha256"])
        assert package["wheel"].endswith(f"/v0.3.1/{wheel_name(package['name'], '0.3.1')}")
    # Nothing in the manifest names the demo repository.
    assert "demo" not in json.dumps(manifest)


def test_build_cli_writes_the_file_and_check_does_not(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(manifest_module, "GitHubResolver", lambda token: FakeResolver(workspace))
    output = workspace.root / "hegemony-release.json"

    assert main(["--check", "--root", str(workspace.root)]) == 0
    assert not output.exists()

    assert main(["build", "--root", str(workspace.root), "--version", "3.2.0"]) == 0
    written = json.loads(output.read_text(encoding="utf-8"))
    assert written["platform"]["version"] == "3.2.0"
    assert f"wrote {output}" in capsys.readouterr().out


def test_platform_version_defaults_to_pyproject(workspace: Workspace) -> None:
    report = inspect(workspace.root, build=True, resolver=FakeResolver(workspace))
    assert report.ok, report.errors
    assert report.manifest is not None
    assert report.manifest["platform"]["version"] == "3.2.0"  # conftest's pyproject


@pytest.mark.parametrize("version", ["1.0.0-rc.24", "1.1.0"])
def test_the_platform_version_may_be_a_release_candidate(
    workspace: Workspace, version: str
) -> None:
    # semantic-release writes X.Y.Z-rc.N into pyproject.toml on next, and the
    # release-train check runs on every pull request into next.
    pyproject = workspace.root / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace(
            'version = "3.2.0"', f'version = "{version}"'
        ),
        encoding="utf-8",
    )
    assert manifest_module.platform_version(workspace.root) == version


@pytest.mark.parametrize("version", ["1.0", "1.0.0rc24", "1.0.0-beta.1", "v1.0.0"])
def test_other_platform_versions_are_refused(workspace: Workspace, version: str) -> None:
    pyproject = workspace.root / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace(
            'version = "3.2.0"', f'version = "{version}"'
        ),
        encoding="utf-8",
    )
    with pytest.raises(ReleaseTrainError, match="is not a platform version"):
        manifest_module.platform_version(workspace.root)


# --- build: every way the gate closes -------------------------------------------


def test_build_rejects_a_pin_whose_commit_is_not_the_tags(workspace: Workspace) -> None:
    resolver = FakeResolver(workspace)
    resolver.tags[("hegemony-step-plugins", "v0.3.1")] = OTHER_COMMIT

    report = inspect(workspace.root, build=True, resolver=resolver)

    assert not report.ok
    [error] = report.errors
    assert "hegemony-step-plugins" in error
    assert "tag v0.3.1" in error
    assert OTHER_COMMIT[:12] in error
    assert workspace.commits["hegemony-step-plugins"][:12] in error
    # The release under that tag is not consulted for a pin that is not its commit.
    assert ("sha256sums", "hegemony-sh", "hegemony-step-plugins", "v0.3.1") not in resolver.calls


def test_build_rejects_a_missing_release_tag(workspace: Workspace) -> None:
    resolver = FakeResolver(workspace)
    del resolver.tags[("hegemony-inventory-plugins", "v0.4.0")]
    # The pin sits on a merge commit, as pins between releases may.
    workspace.pin("hegemony-inventory-plugins", ref=workspace.commits["hegemony-inventory-plugins"])

    report = inspect(workspace.root, build=True, resolver=resolver)

    assert not report.ok
    assert len(report.errors) == 2, report.errors
    not_a_tag, no_tag = report.errors
    assert "hegemony-inventory-plugins" in not_a_tag
    assert f"ref {workspace.commits['hegemony-inventory-plugins']!r}" in not_a_tag
    assert "release tag v0.4.0" in not_a_tag
    assert (
        "tag v0.4.0 does not exist in https://github.com/hegemony-sh/hegemony-inventory-plugins"
        in no_tag
    )


def test_build_rejects_an_unsatisfied_version_floor(workspace: Workspace) -> None:
    workspace.write_pyproject(
        {
            "dependencies": [
                "hegemony-inventory-sdk>=0.4.0,<0.5.0",
                "hegemony-step-sdk>=0.4.0,<0.5.0",
            ],
            "api": ["hegemony-steps-general>=0.3.0,<0.4.0"],
        }
    )

    report = inspect(workspace.root, build=True, resolver=FakeResolver(workspace))

    assert not report.ok
    [error] = report.errors
    assert "'hegemony-step-sdk>=0.4.0,<0.5.0'" in error
    assert "does not admit the pinned hegemony-step-sdk 0.3.1" in error
    assert "hegemony-step-plugins @ v0.3.1" in error


def test_build_rejects_a_release_without_a_wheel_for_every_package(workspace: Workspace) -> None:
    resolver = FakeResolver(workspace)
    missing = wheel_name("hegemony-probe-net", "0.3.1")
    resolver.sha256sums = lambda owner, repo, tag: (  # type: ignore[method-assign]
        "\n".join(line for line in workspace.sha256sums(repo).splitlines() if missing not in line)
        + "\n"
    )

    report = inspect(workspace.root, build=True, resolver=resolver)

    assert not report.ok
    [error] = report.errors
    assert (
        "hegemony-step-plugins: release v0.3.1 publishes no wheel for hegemony-probe-net 0.3.1"
        in error
    )
    assert "probes/probe_net" in error


def test_build_reports_a_failed_lookup_without_stopping(workspace: Workspace) -> None:
    resolver = FakeResolver(workspace)

    def failing(repo_url: str, tag: str) -> str | None:
        if "inventory" in repo_url:
            raise ResolverError("git ls-remote failed: authentication required")
        return FakeResolver.tag_commit(resolver, repo_url, tag)

    resolver.tag_commit = failing  # type: ignore[method-assign]
    report = inspect(workspace.root, build=True, resolver=resolver)

    assert report.errors == [
        "hegemony-inventory-plugins: git ls-remote failed: authentication required"
    ]
    # The other sibling was still fully resolved.
    assert ("sha256sums", "hegemony-sh", "hegemony-step-plugins", "v0.3.1") in resolver.calls


def test_build_rejects_a_missing_release_of_an_sdk_only_repository(tmp_path: Path) -> None:
    """The pinned release is checked even when no package's wheel is looked up in it."""
    workspace = build_workspace(
        tmp_path,
        [SiblingSpec("hegemony-notification-plugins", "hegemony-notification-sdk", "0.3.5")],
    )
    workspace.write_pyproject({"dependencies": ["hegemony-notification-sdk>=0.3.5,<0.4.0"]})
    resolver = FakeResolver(workspace)

    def no_release(owner: str, repo: str, tag: str) -> str:
        raise ResolverError(f"{owner}/{repo}: no release {tag}")

    resolver.sha256sums = no_release  # type: ignore[method-assign]
    report = inspect(workspace.root, build=True, resolver=resolver, version="3.2.0")

    assert report.errors == [
        "hegemony-notification-plugins: hegemony-sh/hegemony-notification-plugins: "
        "no release v0.3.5"
    ]


def test_a_sibling_at_the_wrong_commit_fails_both_modes(workspace: Workspace) -> None:
    workspace.pin("hegemony-step-plugins", commit=OTHER_COMMIT)

    for build, resolver in ((False, None), (True, FakeResolver(workspace))):
        report = inspect(workspace.root, build=build, resolver=resolver)
        assert not report.ok
        assert any(
            "hegemony-step-plugins: the checkout at" in e and OTHER_COMMIT[:12] in e
            for e in report.errors
        ), report.errors


def test_a_missing_sibling_checkout_is_named(workspace: Workspace) -> None:
    workspace.pin("hegemony-secret-plugins", ref="v0.2.0", commit=OTHER_COMMIT)
    report = inspect(workspace.root, build=False)
    assert any("hegemony-secret-plugins: no checkout at" in e for e in report.errors), report.errors


# --- --check: the relaxed mode between releases ----------------------------------


def test_check_tolerates_a_branch_ref_and_needs_no_network(workspace: Workspace) -> None:
    workspace.pin("hegemony-step-plugins", ref="main")
    workspace.pin("hegemony-inventory-plugins", ref=workspace.commits["hegemony-inventory-plugins"])

    report = inspect(workspace.root, build=False, resolver=NetworkForbidden())

    assert report.ok, report.errors
    assert len(report.warnings) == 2
    assert any("ref 'main' is not the release tag v0.3.1" in w for w in report.warnings)
    assert all("a release will need the tag" in w for w in report.warnings)


def test_check_rejects_a_tag_ref_that_is_not_the_checked_out_version(workspace: Workspace) -> None:
    """A tag-shaped ref that disagrees with the SDK version is a broken pin, not work in progress."""
    workspace.pin("hegemony-step-plugins", ref="v0.3.0")
    report = inspect(workspace.root, build=False)
    assert not report.ok
    [error] = report.errors
    assert "ref 'v0.3.0' is not the release tag v0.3.1" in error


def test_check_cli_exit_codes(
    workspace: Workspace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The CLI prints plain `error:` lines in a shell and `::error::` workflow
    # commands under Actions; pin the shell form so the assertion holds in both.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert main(["--check", "--root", str(workspace.root)]) == 0
    assert "consistent" in capsys.readouterr().out

    workspace.pin("hegemony-step-plugins", commit=OTHER_COMMIT)
    assert main(["--check", "--root", str(workspace.root)]) == 1
    captured = capsys.readouterr()
    assert "error: hegemony-step-plugins: the checkout at" in captured.err
    assert "release train check: 1 problem(s)" in captured.err


def test_check_cli_annotates_the_run_under_actions(
    workspace: Workspace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    workspace.pin("hegemony-step-plugins", commit=OTHER_COMMIT)
    assert main(["--check", "--root", str(workspace.root)]) == 1
    assert "::error::hegemony-step-plugins: the checkout at" in capsys.readouterr().err


def test_cli_requires_exactly_one_mode(workspace: Workspace) -> None:
    with pytest.raises(SystemExit):
        main(["--root", str(workspace.root)])
    with pytest.raises(SystemExit):
        main(["build", "--check", "--root", str(workspace.root)])


# --- the pins file -----------------------------------------------------------------


def test_load_pins_rejects_the_legacy_bare_sha_format(tmp_path: Path) -> None:
    pins = tmp_path / "plugin-pins.json"
    pins.write_text(json.dumps({"hegemony-step-plugins": OTHER_COMMIT}), encoding="utf-8")
    with pytest.raises(ReleaseTrainError, match="bare-SHA format is no longer accepted"):
        load_pins(pins)


def test_load_pins_reports_every_malformed_entry(tmp_path: Path) -> None:
    pins = tmp_path / "plugin-pins.json"
    pins.write_text(
        json.dumps(
            {
                "hegemony-step-plugins": {"ref": "", "commit": OTHER_COMMIT},
                "hegemony-secret-plugins": {"ref": "v0.2.0", "commit": "abc"},
                "hegemony-inventory-plugins": {"ref": "v0.4.0", "commit": OTHER_COMMIT, "sha": "x"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ReleaseTrainError) as raised:
        load_pins(pins)
    message = str(raised.value)
    assert "hegemony-step-plugins: ref must be a non-empty string" in message
    assert "hegemony-secret-plugins: commit must be a full 40-hex SHA" in message
    assert "hegemony-inventory-plugins: unknown key(s) sha" in message


def test_load_pins_keeps_file_order(workspace: Workspace) -> None:
    assert [pin.repo for pin in load_pins(workspace.pins_path)] == [
        "hegemony-inventory-plugins",
        "hegemony-step-plugins",
    ]


def test_read_sibling_keeps_every_package_under_packages(tmp_path: Path) -> None:
    """A second distribution under ``packages/`` is a package the whole train sees."""
    workspace = build_workspace(
        tmp_path,
        [
            SiblingSpec(
                "hegemony-inventory-plugins",
                "hegemony-inventory-sdk",
                "0.4.0",
                {
                    "packages/inventory_common": "hegemony-inventory-common",
                    "plugins/inventory_netbox": "hegemony-inventory-netbox",
                },
            )
        ],
    )
    workspace.write_pyproject(
        {
            "dependencies": ["hegemony-inventory-sdk>=0.4.0,<0.5.0"],
            "api": [
                "hegemony-inventory-common>=0.4.0,<0.5.0",
                "hegemony-inventory-netbox>=0.4.0,<0.5.0",
            ],
        }
    )
    [pin] = load_pins(workspace.pins_path)
    sibling = read_sibling(pin, tmp_path / "hegemony-inventory-plugins")
    # packages/inventory_common sorts before packages/inventory_sdk: the SDK is
    # chosen by name, never by position, and the extra distribution is kept.
    assert sibling.sdk.name == "hegemony-inventory-sdk"
    assert sibling.expected_tag == "v0.4.0"
    assert [package.name for package in sibling.all_packages] == [
        "hegemony-inventory-sdk",
        "hegemony-inventory-common",
        "hegemony-inventory-netbox",
    ]

    # The floors see it: a floor that excludes its version is a violation, not
    # an unknown package.
    pinned = pinned_versions([sibling])
    assert pinned["hegemony-inventory-common"] == ("0.4.0", "hegemony-inventory-plugins @ v0.4.0")
    assert check_floors(workspace.pyproject, pinned) == []
    workspace.write_pyproject(
        {
            "dependencies": ["hegemony-inventory-sdk>=0.4.0,<0.5.0"],
            "api": ["hegemony-inventory-common>=0.3.0,<0.4.0"],
        }
    )
    [violation] = check_floors(workspace.pyproject, pinned)
    assert "does not admit the pinned hegemony-inventory-common 0.4.0" in violation

    # The wheel check sees it: a release without its wheel is refused.
    workspace.write_pyproject({"dependencies": ["hegemony-inventory-sdk>=0.4.0,<0.5.0"]})
    assert inspect(workspace.root, build=True, resolver=FakeResolver(workspace)).ok
    resolver = FakeResolver(workspace)
    missing = wheel_name("hegemony-inventory-common", "0.4.0")
    resolver.sha256sums = lambda owner, repo, tag: (  # type: ignore[method-assign]
        "\n".join(line for line in workspace.sha256sums(repo).splitlines() if missing not in line)
        + "\n"
    )
    report = inspect(workspace.root, build=True, resolver=resolver)
    assert not report.ok
    [error] = report.errors
    assert "publishes no wheel for hegemony-inventory-common 0.4.0" in error


def test_read_sibling_refuses_to_guess_the_sdk(tmp_path: Path) -> None:
    workspace = build_workspace(
        tmp_path,
        [
            SiblingSpec(
                "hegemony-step-plugins",
                "hegemony-step-core",
                "0.3.1",
                {"packages/step_helpers": "hegemony-step-helpers"},
            )
        ],
    )
    [pin] = load_pins(workspace.pins_path)
    with pytest.raises(
        ReleaseTrainError, match=r"cannot tell which package under packages/ is the SDK"
    ):
        read_sibling(pin, tmp_path / "hegemony-step-plugins")


def _own_version_sdk(tmp_path: Path, **packages: str) -> Workspace:
    """A step-plugins sibling whose SDK carries its own version, 1.0.0, at release 0.56.0."""
    workspace = build_workspace(
        tmp_path,
        [
            SiblingSpec(
                "hegemony-step-plugins",
                "hegemony-step-sdk",
                "0.56.0",
                packages
                or {
                    "packages/transport_support": "hegemony-transport-support",
                    "plugins/steps_general": "hegemony-steps-general",
                    "transports/transport_netmiko": "hegemony-transport-netmiko",
                },
                sdk_version="1.0.0",
            )
        ],
    )
    workspace.write_pyproject(
        {
            "dependencies": ["hegemony-step-sdk>=1.0.0,<1.1.0"],
            "api": [
                "hegemony-steps-general>=0.56.0,<0.57.0",
                "hegemony-transport-netmiko>=0.56.0,<0.57.0",
                "hegemony-transport-support>=0.56.0,<0.57.0",
            ],
        }
    )
    return workspace


def test_an_sdk_with_its_own_version_does_not_name_the_tag(tmp_path: Path) -> None:
    """The step SDK changes its version only with its contract: the tag is the
    version every other package carries, and the floors hold each to its own."""
    workspace = _own_version_sdk(tmp_path)
    [pin] = load_pins(workspace.pins_path)
    sibling = read_sibling(pin, tmp_path / "hegemony-step-plugins")

    assert sibling.sdk.version == "1.0.0"
    assert sibling.release_version == "0.56.0"
    assert sibling.expected_tag == "v0.56.0"
    assert check_floors(workspace.pyproject, pinned_versions([sibling])) == []

    report = inspect(workspace.root, build=True, resolver=FakeResolver(workspace), version="3.2.0")
    assert report.ok, report.errors
    assert report.manifest is not None
    assert report.manifest["sdks"] == {"hegemony-step-sdk": "1.0.0"}
    [steps] = report.manifest["plugins"]
    assert steps["tag"] == "v0.56.0"
    assert {package["version"] for package in steps["packages"]} == {"0.56.0"}


def _independent_versions(tmp_path: Path) -> Workspace:
    """Secret plugins at v0.8.0, where only one plugin changed since v0.7.1."""
    workspace = build_workspace(
        tmp_path,
        [
            SiblingSpec(
                "hegemony-secret-plugins",
                "hegemony-secret-sdk",
                "0.8.0",
                {
                    "plugins/secret_vault": "hegemony-secret-vault",
                    "plugins/secret_bitwarden_sm": "hegemony-secret-bitwarden-sm",
                },
                sdk_version="0.7.1",
                older={"plugins/secret_vault": "0.7.1"},
            )
        ],
    )
    workspace.write_pyproject(
        {
            "dependencies": ["hegemony-secret-sdk>=0.7.1,<0.8.0"],
            "api": [
                "hegemony-secret-vault>=0.7.1,<0.8.0",
                "hegemony-secret-bitwarden-sm>=0.8.0,<0.9.0",
            ],
        }
    )
    return workspace


def test_packages_keep_the_version_of_the_release_that_published_them(tmp_path: Path) -> None:
    """A release publishes only what changed: the tag is the highest package version."""
    workspace = _independent_versions(tmp_path)
    [pin] = load_pins(workspace.pins_path)
    sibling = read_sibling(pin, tmp_path / "hegemony-secret-plugins")

    assert sibling.release_version == "0.8.0"
    assert sibling.expected_tag == "v0.8.0"
    assert check_floors(workspace.pyproject, pinned_versions([sibling])) == []


def test_build_takes_each_wheel_from_the_release_that_published_it(tmp_path: Path) -> None:
    workspace = _independent_versions(tmp_path)
    resolver = FakeResolver(workspace)

    report = inspect(workspace.root, build=True, resolver=resolver, version="3.2.0")

    assert report.ok, report.errors
    assert report.manifest is not None
    [secrets] = report.manifest["plugins"]
    assert secrets["tag"] == "v0.8.0"
    base = "https://github.com/hegemony-sh/hegemony-secret-plugins/releases/download"
    assert {package["name"]: package["wheel"] for package in secrets["packages"]} == {
        "hegemony-secret-bitwarden-sm": (
            f"{base}/v0.8.0/{wheel_name('hegemony-secret-bitwarden-sm', '0.8.0')}"
        ),
        "hegemony-secret-vault": f"{base}/v0.7.1/{wheel_name('hegemony-secret-vault', '0.7.1')}",
    }
    # Each release's SHA256SUMS is fetched once.
    fetched = [call[3] for call in resolver.calls if call[0] == "sha256sums"]
    assert sorted(fetched) == ["v0.7.1", "v0.8.0"]


def test_build_names_the_older_release_that_lacks_a_wheel(tmp_path: Path) -> None:
    workspace = _independent_versions(tmp_path)
    resolver = FakeResolver(workspace)
    resolver.sha256sums = lambda owner, repo, tag: (  # type: ignore[method-assign]
        "" if tag == "v0.7.1" else workspace.sha256sums(repo, tag)
    )

    report = inspect(workspace.root, build=True, resolver=resolver, version="3.2.0")

    [error] = report.errors
    assert "release v0.7.1 publishes no wheel for hegemony-secret-vault 0.7.1" in error


# --- the real resolver's parsing ---------------------------------------------------


def test_ls_remote_prefers_the_peeled_commit_of_an_annotated_tag() -> None:
    output = f"{'a' * 40}\trefs/tags/v0.2.0\n{'b' * 40}\trefs/tags/v0.2.0^{{}}\n"
    assert _parse_ls_remote(output, "v0.2.0") == "b" * 40
    # A lightweight tag lists once, already as the commit.
    assert _parse_ls_remote(f"{'c' * 40}\trefs/tags/v0.3.0\n", "v0.3.0") == "c" * 40
    assert _parse_ls_remote("", "v0.4.0") is None
    # Only the exact tag counts: v0.2.0 must not satisfy a lookup of v0.2.0-rc1.
    assert _parse_ls_remote(output, "v0.2.0-rc1") is None


def test_sha256sums_parsing_and_wheel_matching() -> None:
    sums = parse_sha256sums(
        "deadbeef  dist/hegemony_steps_general-0.3.1-py3-none-any.whl\n"
        "cafebabe  dist/hegemony_step_sdk-0.3.1-py3-none-any.whl\n"
        "not a checksum line\n"
        "00000000  dist/README.txt\n"
    )
    assert sums == {
        "hegemony_steps_general-0.3.1-py3-none-any.whl": "deadbeef",
        "hegemony_step_sdk-0.3.1-py3-none-any.whl": "cafebabe",
    }
    assert wheel_for("hegemony-steps-general", "0.3.1", sums) == (
        "hegemony_steps_general-0.3.1-py3-none-any.whl",
        "deadbeef",
    )
    assert wheel_for("Hegemony_Steps.General", "0.3.1", sums) is not None
    assert wheel_for("hegemony-steps-general", "0.3.2", sums) is None
    assert wheel_for("hegemony-steps-shell", "0.3.1", sums) is None


def test_the_resolver_never_reports_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed lookup quotes git's stderr; the token must be scrubbed from it."""
    import subprocess

    token = "ghp_secretsecretsecret"
    resolver = GitHubResolver(token)

    def fake_run(args, **kwargs):  # noqa: ANN001, ANN202
        env = kwargs["env"]
        # The token travels as a git config env var, never on the command line.
        assert token not in " ".join(args)
        assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
        assert env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic ")
        stderr = f"fatal: unable to access (used {env['GIT_CONFIG_VALUE_0']} and {token})"
        return subprocess.CompletedProcess(args, 128, stdout="", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ResolverError) as raised:
        resolver.tag_commit("https://github.com/hegemony-sh/hegemony-step-plugins", "v0.3.1")
    assert token not in str(raised.value)
    assert "***" in str(raised.value)
