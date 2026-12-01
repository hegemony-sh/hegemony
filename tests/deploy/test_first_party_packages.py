# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the first-party distribution list the license gate skips.

``pip-licenses --allow-only`` would reject the first-party ``hegemony*``
distributions, which are AGPL like the platform itself, so they are excluded
with ``--ignore-packages``. How that exclusion is derived is the whole point:
``pip-licenses`` matches ``--ignore-packages`` by exact normalized name, so
selecting installed distributions with a ``hegemony*`` prefix match would hand
a permanent license exemption to any third-party distribution whose name merely
starts with ``hegemony``.

These tests pin the authoritative derivation -- ``[tool.uv.sources]`` local
path entries plus the exact names in ``[tool.hegemony] first-party`` -- and,
most importantly, that a prefix-sharing impostor is *not* exempted.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.license_policy import reviewed_packages

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "first-party-packages.py"
PYPROJECT = REPO_ROOT / "pyproject.toml"


def run_script(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the committed script, so the tests exercise what CI runs."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def pyproject(tmp_path: Path) -> Path:
    """A minimal pyproject declaring one project and two local path sources."""
    path = tmp_path / "pyproject.toml"
    path.write_text(
        "[project]\n"
        'name = "hegemony"\n'
        "\n"
        "[tool.uv.sources]\n"
        'hegemony-step-sdk = { path = "../hegemony-step-plugins/packages/step_sdk", editable = true }\n'
        'hegemony-secret-vault = { path = "../hegemony-secret-plugins/plugins/secret_vault", editable = true }\n'
    )
    return path


def test_lists_the_project_and_its_path_sources(pyproject: Path) -> None:
    """The list is the project itself plus every declared local path source."""
    result = run_script("--pyproject", str(pyproject))

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [
        "hegemony",
        "hegemony-secret-vault",
        "hegemony-step-sdk",
    ]


def test_a_prefix_sharing_third_party_package_is_not_exempted(pyproject: Path) -> None:
    """The finding this script exists to prevent.

    A distribution called ``hegemony-anything`` that nobody declared as a local
    source must stay subject to .licenses-allowed.txt. Under the old
    ``grep '^hegemony'`` over installed packages it would have been skipped
    silently.
    """
    result = run_script("--pyproject", str(pyproject))

    assert "hegemony-totally-not-ours" not in result.stdout
    assert "hegemony-secret-vault" in result.stdout


def test_non_path_sources_are_not_exempted(pyproject: Path) -> None:
    """A git or url source is fetched, not built from a checkout here.

    It should face the allowlist like any other third-party distribution, so
    only ``path`` entries qualify.
    """
    pyproject.write_text(
        pyproject.read_text()
        + 'hegemony-from-git = { git = "https://github.com/hegemony-sh/x", rev = "main" }\n'
        + 'hegemony-from-url = { url = "https://example.invalid/x.whl" }\n'
    )

    result = run_script("--pyproject", str(pyproject))

    assert result.returncode == 0, result.stderr
    assert "hegemony-from-git" not in result.stdout
    assert "hegemony-from-url" not in result.stdout


def test_separator_is_configurable_for_shell_argv(pyproject: Path) -> None:
    """CI interpolates the output straight into a pip-licenses argv."""
    result = run_script("--pyproject", str(pyproject), "--sep", " ")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "hegemony hegemony-secret-vault hegemony-step-sdk"
    assert "\n" not in result.stdout.strip()


def test_a_conditional_path_source_is_not_exempted(pyproject: Path) -> None:
    """A marker makes a source conditional, so the resolved package is unknown.

    uv falls back to the registry when a marker does not apply, which would
    install a distribution nobody here reviewed. Rather than evaluate markers --
    which would make the answer depend on the machine asking -- anything
    conditional faces the allowlist.
    """
    pyproject.write_text(
        pyproject.read_text()
        + 'hegemony-conditional = { path = "../x", marker = "sys_platform == \'darwin\'" }\n'
    )

    result = run_script("--pyproject", str(pyproject))

    assert result.returncode == 0, result.stderr
    assert "hegemony-conditional" not in result.stdout


def test_a_marker_disambiguated_source_list_is_not_exempted(pyproject: Path) -> None:
    """uv also allows a LIST of sources, each selected by an environment marker.

    If any alternative is a registry, Git or URL source, the distribution that
    actually installs may be third party, so the name must not be exempted.
    """
    pyproject.write_text(
        pyproject.read_text()
        + "hegemony-multi = [\n"
        + '  { path = "../x", marker = "sys_platform == \'linux\'" },\n'
        + '  { git = "https://github.com/hegemony-sh/x", marker = "sys_platform == \'darwin\'" },\n'
        + "]\n"
    )

    result = run_script("--pyproject", str(pyproject))

    assert result.returncode == 0, result.stderr
    assert "hegemony-multi" not in result.stdout


def test_real_pyproject_covers_every_declared_uv_source() -> None:
    """Every local path source in the real pyproject must be listed."""
    import tomllib

    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    declared = {
        name
        for name, spec in data["tool"]["uv"]["sources"].items()
        if isinstance(spec, dict) and "path" in spec
    }

    listed = set(run_script().stdout.split())

    assert declared <= listed, f"missing from the list: {sorted(declared - listed)}"
    assert data["project"]["name"] in listed


def test_published_first_party_names_are_exempted_exactly(tmp_path: Path) -> None:
    """A name on ``[tool.hegemony] first-party`` is listed; a prefix-sharer is not."""
    path = tmp_path / "pyproject.toml"
    path.write_text(
        '[project]\nname = "hegemony"\n[tool.hegemony]\nfirst-party = ["hegemony-steps-general"]\n',
        encoding="utf-8",
    )
    listed = set(run_script("--pyproject", str(path)).stdout.split())
    assert listed == {"hegemony", "hegemony-steps-general"}


def test_a_malformed_first_party_list_is_an_error(tmp_path: Path) -> None:
    """A string instead of a list must fail loudly, not exempt its characters."""
    path = tmp_path / "pyproject.toml"
    path.write_text(
        '[project]\nname = "hegemony"\n[tool.hegemony]\nfirst-party = "hegemony-x"\n',
        encoding="utf-8",
    )
    assert run_script("--pyproject", str(path)).returncode != 0


def test_first_party_list_matches_the_locked_hegemony_registry_packages() -> None:
    """Every ``hegemony-*`` package uv.lock takes from PyPI is listed, and nothing else.

    A missing name would put an AGPL first-party plugin in front of the
    allowlist (and into the third-party notices); a stale name would keep an
    exemption for a package nothing installs any more.
    """
    import tomllib

    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    listed = set(data["tool"]["hegemony"]["first-party"])
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    from_registry = {
        package["name"]
        for package in lock["package"]
        if package["name"].startswith("hegemony-") and "registry" in package["source"]
    }
    assert listed == from_registry, (
        f"not listed: {sorted(from_registry - listed)}, stale: {sorted(listed - from_registry)}"
    )


def test_every_alternative_marked_means_not_exempted(pyproject: Path) -> None:
    """A list whose every alternative carries a marker resolves to none of them.

    uv requires the markers of a multi-entry source list to be disjoint, so on
    a platform none of them match there is no source at all and uv falls back
    to the registry. Local paths on both arms do not make that fallback local.
    """
    pyproject.write_text(
        pyproject.read_text()
        + "hegemony-both-marked = [\n"
        + '  { path = "../x", marker = "sys_platform == \'linux\'" },\n'
        + '  { path = "../y", marker = "sys_platform == \'darwin\'" },\n'
        + "]\n"
    )

    result = run_script("--pyproject", str(pyproject))

    assert result.returncode == 0, result.stderr
    assert "hegemony-both-marked" not in result.stdout


def test_a_single_unmarked_path_in_a_list_is_exempted(pyproject: Path) -> None:
    """A one-entry list with no marker is the table form spelled differently.

    An unmarked source always applies, and uv rejects a multi-entry list whose
    markers overlap -- so a list can hold at most one unmarked entry, and that
    entry is the source under every environment. Exempting it is the same
    decision as for `{ path = "..." }`, which is why the check is written as
    "every alternative is an unconditional local path" rather than "not a
    list": rejecting the list form outright would push a distribution built
    from a local checkout at the allowlist, and the fix for that noise is to
    add a first-party AGPL entry to `.licenses-allowed.txt` -- which would
    then exempt that licence for genuinely third-party packages too.
    """
    pyproject.write_text(pyproject.read_text() + 'hegemony-single = [{ path = "../x" }]\n')

    result = run_script("--pyproject", str(pyproject))

    assert result.returncode == 0, result.stderr
    assert "hegemony-single" in result.stdout.split()


def _reviewed_fixture(tmp_path: Path, map_entries: dict, lock_versions: dict) -> tuple:
    """Write a lock, a licence map and an allowlist; return their paths."""
    lock = tmp_path / "uv.lock"
    lock.write_text(
        "".join(
            f'[[package]]\nname = "{name}"\nversion = "{version}"\n\n'
            for name, versions in lock_versions.items()
            for version in versions
        )
    )
    license_map = tmp_path / "licenses.json"
    license_map.write_text(json.dumps({"packages": map_entries}))
    allowlist = tmp_path / "allowed.txt"
    allowlist.write_text("# comment\nBSD-2-Clause\nMIT\n")
    return lock, license_map, allowlist


def test_reviewed_package_with_allowed_licence_is_skipped(tmp_path: Path) -> None:
    """A distribution with no licence metadata, read by hand, passes the gate."""
    paths = _reviewed_fixture(
        tmp_path,
        {"pysnmp==7.1.33": {"license": "BSD-2-Clause", "source": "reviewed"}},
        {"pysnmp": ["7.1.33"]},
    )
    assert reviewed_packages(*paths) == ["pysnmp"]


@pytest.mark.parametrize(
    ("entries", "versions"),
    [
        # A bump to an unreviewed release drops the exemption, because
        # pip-licenses ignores by name and would otherwise skip it unseen.
        ({"pysnmp==7.1.33": {"license": "BSD-2-Clause", "source": "reviewed"}}, ["7.1.34"]),
        # One reviewed version is not enough when the lock pins two.
        (
            {"pysnmp==7.1.33": {"license": "BSD-2-Clause", "source": "reviewed"}},
            ["7.1.32", "7.1.33"],
        ),
        # A reviewed licence outside the allowlist is not exempted.
        ({"pysnmp==7.1.33": {"license": "GPL-3.0-only", "source": "reviewed"}}, ["7.1.33"]),
        # Only hand-reviewed entries count, not ones read from metadata.
        ({"pysnmp==7.1.33": {"license": "BSD-2-Clause", "source": "declared"}}, ["7.1.33"]),
    ],
)
def test_reviewed_exemption_needs_every_locked_version_reviewed_and_allowed(
    tmp_path: Path, entries: dict, versions: list[str]
) -> None:
    """Anything short of a full, allowed review leaves the gate checking it."""
    paths = _reviewed_fixture(tmp_path, entries, {"pysnmp": versions})
    assert reviewed_packages(*paths) == []


def test_with_reviewed_adds_reviewed_packages_only_on_request() -> None:
    """Plain output stays first-party only; the gate asks for the reviewed ones."""
    plain = run_script().stdout.split()
    gate = run_script("--with-reviewed").stdout.split()
    assert "pysnmp" not in plain
    assert "pysnmp" in gate
    assert set(plain) <= set(gate)
