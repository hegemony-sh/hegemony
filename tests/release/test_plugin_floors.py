# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The version floors in ``pyproject.toml`` against the pinned plugin versions.

``--check`` is what turns a Renovate pin bump that crosses a floor red; the
rewrite is what a maintainer runs to move the floors. Both read the sibling
checkouts the workspace fixture builds.
"""

from __future__ import annotations

import subprocess

import pytest

from scripts.release import floors as floors_module
from scripts.release.floors import check_floors, lock_mismatches, main, rewrite_floors
from scripts.release.pins import (
    ReleaseTrainError,
    Requirement,
    floor_violations,
    hegemony_requirements,
    in_repo_versions,
    next_minor,
    parse_requirement,
    parse_version,
)
from tests.release.conftest import Workspace

PINNED = {
    "hegemony-step-sdk": ("0.3.1", "hegemony-step-plugins @ v0.3.1"),
    "hegemony-steps-general": ("0.3.1", "hegemony-step-plugins @ v0.3.1"),
    "hegemony-inventory-sdk": ("0.4.0", "hegemony-inventory-plugins @ v0.4.0"),
}


# --- requirement parsing ------------------------------------------------------------


def test_parse_requirement_reads_the_floor_shape() -> None:
    requirement = parse_requirement("hegemony-step-sdk>=0.3.0,<0.4.0")
    assert requirement.name == "hegemony-step-sdk"
    assert requirement.specifiers == ((">=", "0.3.0"), ("<", "0.4.0"))
    assert requirement.is_one_minor_window()
    assert requirement.admits("0.3.0") and requirement.admits("0.3.9")
    assert not requirement.admits("0.2.9") and not requirement.admits("0.4.0")


def test_parse_requirement_handles_extras_spaces_and_other_operators() -> None:
    requirement = parse_requirement("hegemony-steps-general[extra] >= 0.3.0, != 0.3.2, ~= 0.3.1")
    assert requirement.key == "hegemony-steps-general"
    assert requirement.admits("0.3.1") and requirement.admits("0.3.3")
    assert not requirement.admits("0.3.2") and not requirement.admits("0.4.0")
    assert not requirement.is_one_minor_window()
    assert not parse_requirement("hegemony-step-sdk>=0.3.0,<0.5.0").is_one_minor_window()
    assert not parse_requirement("hegemony-step-sdk").is_one_minor_window()


@pytest.mark.parametrize(
    "text",
    [
        "hegemony-step-sdk>=0.3",
        "hegemony-step-sdk>=0.3.0rc1",
        "hegemony-step-sdk @ file:///x",
        "x; y",
    ],
)
def test_parse_requirement_rejects_what_the_floors_never_use(text: str) -> None:
    with pytest.raises(ReleaseTrainError):
        parse_requirement(text)


def test_versions() -> None:
    assert parse_version("0.3.1") == (0, 3, 1)
    assert parse_version("10.20.30") < parse_version("10.20.31")
    assert next_minor("0.3.1") == "0.4.0"
    assert next_minor("1.9.7") == "1.10.0"
    with pytest.raises(ReleaseTrainError, match="not a version"):
        parse_version("v0.3.1")


def test_hegemony_requirements_reads_every_section(workspace: Workspace) -> None:
    found = hegemony_requirements(workspace.pyproject)
    assert [(where, r.name) for where, r in found] == [
        ("project.dependencies", "hegemony-inventory-sdk"),
        ("project.dependencies", "hegemony-step-sdk"),
        ("project.optional-dependencies.api", "hegemony-steps-general"),
        ("project.optional-dependencies.api", "hegemony-probe-net"),
        ("project.optional-dependencies.api", "hegemony-transport-netmiko"),
        ("dependency-groups.dev", "hegemony-steps-general"),
    ]


# --- violations -----------------------------------------------------------------------


def test_floor_violations_name_the_crossing_and_the_unknown(workspace: Workspace) -> None:
    workspace.write_pyproject(
        {
            "dependencies": [
                "hegemony-step-sdk>=0.2.0,<0.3.0",
                "hegemony-steps-nowhere>=0.1.0,<0.2.0",
            ],
        }
    )
    problems = floor_violations(workspace.pyproject, PINNED)
    assert problems == [
        (
            "pyproject.toml [project.dependencies] 'hegemony-step-sdk>=0.2.0,<0.3.0' does not admit "
            + "the pinned hegemony-step-sdk 0.3.1 (hegemony-step-plugins @ v0.3.1)"
        ),
        (
            "pyproject.toml [project.dependencies] requires 'hegemony-steps-nowhere>=0.1.0,<0.2.0' "
            + "but no pinned sibling ships that package"
        ),
    ]


def _ship_in_repo(workspace: Workspace, version: str) -> None:
    """Make ``hegemony-registry`` a package this repository ships, at ``version``."""
    workspace.write_pyproject({"api": ["hegemony-registry>=0.1.0,<0.2.0"]})
    with workspace.pyproject.open("a", encoding="utf-8") as handle:
        handle.write(
            "\n[tool.uv.sources]\n"
            'hegemony-registry = { path = "extensions/registry", editable = true }\n'
            'hegemony-step-sdk = { path = "../hegemony-step-plugins/packages/step_sdk" }\n'
        )
    package = workspace.root / "extensions" / "registry"
    package.mkdir(parents=True, exist_ok=True)
    (package / "pyproject.toml").write_text(
        f'[project]\nname = "hegemony-registry"\nversion = "{version}"\n', encoding="utf-8"
    )


def test_a_package_this_repository_ships_is_held_to_its_own_version(
    workspace: Workspace,
) -> None:
    _ship_in_repo(workspace, "0.1.0")
    # Only paths inside the repository count; a sibling's stays the pins' business.
    assert in_repo_versions(workspace.pyproject) == {
        "hegemony-registry": ("0.1.0", "this repository: extensions/registry")
    }
    assert floor_violations(workspace.pyproject, PINNED) == []

    _ship_in_repo(workspace, "0.2.0")
    assert floor_violations(workspace.pyproject, PINNED) == [
        "pyproject.toml [project.optional-dependencies.api] 'hegemony-registry>=0.1.0,<0.2.0' "
        "does not admit the pinned hegemony-registry 0.2.0 (this repository: extensions/registry)"
    ]


def test_check_floors_also_enforces_the_window_shape(workspace: Workspace) -> None:
    workspace.write_pyproject({"dependencies": ["hegemony-step-sdk>=0.3.0,<0.5.0"]})
    [problem] = check_floors(workspace.pyproject, PINNED)
    assert "is not a one-minor window" in problem


# --- rewrite ----------------------------------------------------------------------------


def test_rewrite_moves_floors_and_keeps_everything_around_them() -> None:
    text = (
        "dependencies = [\n"
        '    "pydantic>=2.7",\n'
        "    # the SDK\n"
        '    "hegemony-step-sdk>=0.3.0,<0.4.0",\n'
        '    "hegemony-inventory-sdk>=0.4.0,<0.5.0",  # already there\n'
        '    "hegemony-steps-general[all]>=0.2.0,<0.3.0"\n'
        '    "hegemony-steps-unknown>=0.1.0,<0.2.0",\n'
        "]\n"
    )
    rewritten, changes = rewrite_floors(text, PINNED)
    assert rewritten == (
        "dependencies = [\n"
        '    "pydantic>=2.7",\n'
        "    # the SDK\n"
        '    "hegemony-step-sdk>=0.3.1,<0.4.0",\n'
        '    "hegemony-inventory-sdk>=0.4.0,<0.5.0",  # already there\n'
        '    "hegemony-steps-general[all]>=0.3.1,<0.4.0"\n'
        '    "hegemony-steps-unknown>=0.1.0,<0.2.0",\n'
        "]\n"
    )
    assert changes == [
        "hegemony-step-sdk>=0.3.0,<0.4.0 -> hegemony-step-sdk>=0.3.1,<0.4.0",
        "hegemony-steps-general>=0.2.0,<0.3.0 -> hegemony-steps-general>=0.3.1,<0.4.0",
    ]
    # Idempotent.
    assert rewrite_floors(rewritten, PINNED) == (rewritten, [])


# --- the CLI against the workspace --------------------------------------------------------


def test_check_passes_when_the_floors_admit_the_pins(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    # conftest: floors at 0.3.0 with the step plugins pinned at 0.3.1 -- a patch
    # release of a plugin must land green, only a crossed floor is red.
    assert main(["--check", "--root", str(workspace.root)]) == 0
    assert "admit every pinned plugin version" in capsys.readouterr().out


def test_check_fails_when_a_pin_bump_crosses_a_floor(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace.write_pyproject(
        {
            "dependencies": [
                "hegemony-inventory-sdk>=0.3.0,<0.4.0",
                "hegemony-step-sdk>=0.3.0,<0.4.0",
            ]
        }
    )
    assert main(["--check", "--root", str(workspace.root)]) == 1
    err = capsys.readouterr().err
    assert (
        "'hegemony-inventory-sdk>=0.3.0,<0.4.0' does not admit the pinned hegemony-inventory-sdk 0.4.0"
        in err
    )
    assert "task release:floors:sync" in err
    # Nothing was rewritten.
    assert "hegemony-inventory-sdk>=0.3.0,<0.4.0" in workspace.pyproject.read_text(encoding="utf-8")


def test_sync_rewrites_the_floors_from_the_pins(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace.write_pyproject(
        {
            "dependencies": [
                "hegemony-inventory-sdk>=0.3.0,<0.4.0",
                "hegemony-step-sdk>=0.3.0,<0.4.0",
            ]
        }
    )
    assert main(["--root", str(workspace.root)]) == 0
    out = capsys.readouterr().out
    assert "rewrote 2 floor(s)" in out and "run `uv lock`" in out
    text = workspace.pyproject.read_text(encoding="utf-8")
    assert '"hegemony-inventory-sdk>=0.4.0,<0.5.0"' in text
    assert '"hegemony-step-sdk>=0.3.1,<0.4.0"' in text
    assert main(["--check", "--root", str(workspace.root)]) == 0

    assert main(["--root", str(workspace.root)]) == 0
    assert "already match" in capsys.readouterr().out


def test_sync_with_lock_holds_the_lock_to_each_pinned_version(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain `uv lock` keeps a newer patch (0.59.2 against a 0.59.1 pin); the
    recovery the check names must move the lock to the pinned version."""
    calls: list[tuple[list[str], object]] = []
    real_run = subprocess.run

    def fake_run(argv, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        # Reading the sibling checkouts runs git; anything else but the lock
        # would leave the test's sandbox, so it fails the test.
        if list(argv[:1]) == ["git"]:
            return real_run(argv, *args, **kwargs)
        assert list(argv[:2]) == ["uv", "lock"], f"unexpected command: {argv}"
        calls.append((list(argv), kwargs.get("cwd")))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(floors_module.subprocess, "run", fake_run)
    assert main(["--lock", "--root", str(workspace.root)]) == 0
    assert len(calls) == 1
    argv, cwd = calls[0]
    assert cwd == workspace.root.resolve()
    assert argv[:2] == ["uv", "lock"]
    held = {argv[i + 1] for i, arg in enumerate(argv) if arg == "--upgrade-package"}
    assert "hegemony-step-sdk==0.3.1" in held
    assert "hegemony-inventory-sdk==0.4.0" in held


def test_sync_refuses_a_sibling_that_is_not_at_its_pin(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace.pin("hegemony-step-plugins", commit="e" * 40)
    original = workspace.pyproject.read_text(encoding="utf-8")
    assert main(["--root", str(workspace.root)]) == 1
    assert "hegemony-step-plugins: the checkout at" in capsys.readouterr().err
    assert workspace.pyproject.read_text(encoding="utf-8") == original


def test_requirement_dataclass_is_hashable_and_keyed() -> None:
    requirement = Requirement(
        raw="Hegemony_Step.SDK>=0.3.0,<0.4.0",
        name="Hegemony_Step.SDK",
        specifiers=((">=", "0.3.0"),),
    )
    assert requirement.key == "hegemony-step-sdk"
    assert hash(requirement)


_PINNED = {"hegemony-step-sdk": ("1.1.1", "hegemony-step-plugins @ v0.59.1")}


def _lock(tmp_path, body: str):
    lock = tmp_path / "uv.lock"
    lock.write_text("version = 1\n" + body, encoding="utf-8")
    return lock


def test_the_lock_takes_each_pinned_package_from_pypi_at_its_version(tmp_path) -> None:
    lock = _lock(
        tmp_path,
        '[[package]]\nname = "hegemony-step-sdk"\nversion = "1.1.1"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        '[[package]]\nname = "httpx"\nversion = "0.28.1"\n'
        'source = { registry = "https://pypi.org/simple" }\n',
    )
    assert lock_mismatches(lock, _PINNED) == []


def test_a_newer_patch_in_the_lock_is_reported(tmp_path) -> None:
    lock = _lock(
        tmp_path,
        '[[package]]\nname = "hegemony_step_sdk"\nversion = "1.1.2"\n'
        'source = { registry = "https://pypi.org/simple" }\n',
    )
    (problem,) = lock_mismatches(lock, _PINNED)
    assert "1.1.2 differs from the pinned 1.1.1" in problem


def test_a_package_left_on_a_local_path_is_reported(tmp_path) -> None:
    lock = _lock(
        tmp_path,
        '[[package]]\nname = "hegemony-step-sdk"\nversion = "1.1.1"\n'
        'source = { editable = "../hegemony-step-plugins/packages/step_sdk" }\n',
    )
    (problem,) = lock_mismatches(lock, _PINNED)
    assert "not taken from a package index" in problem


def test_a_package_from_another_index_is_reported(tmp_path) -> None:
    lock = _lock(
        tmp_path,
        '[[package]]\nname = "hegemony-step-sdk"\nversion = "1.1.1"\n'
        'source = { registry = "https://mirror.example.invalid/simple" }\n',
    )
    (problem,) = lock_mismatches(lock, _PINNED)
    assert "comes from https://mirror.example.invalid/simple, not from PyPI" in problem


def test_no_lock_means_nothing_to_check(tmp_path) -> None:
    assert lock_mismatches(tmp_path / "uv.lock", _PINNED) == []
