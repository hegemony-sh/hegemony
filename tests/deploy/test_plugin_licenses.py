# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the plugin-repository side of the licence process.

``scripts/check-plugin-licenses.py`` holds every pinned plugin repository to the
platform's licence rules: first-party code only under the project's licences,
and every image a plugin builds or defaults to reviewed by that repository's own
gate, run here against the pinned checkout. These tests run the real script
against sibling trees built in a temporary directory, the failure paths
included.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check-plugin-licenses.py"
PINS = REPO_ROOT / ".github" / "plugin-pins.json"


def _run(siblings: Path, pins: dict, *args: str) -> subprocess.CompletedProcess[str]:
    pins_file = siblings / "pins.json"
    pins_file.write_text(json.dumps(pins))
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--siblings", str(siblings), "--pins", str(pins_file), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _plugin(siblings: Path, name: str, *licences: str) -> Path:
    repo = siblings / name
    (repo / "LICENSES").mkdir(parents=True)
    for licence in licences:
        (repo / "LICENSES" / f"{licence}.txt").write_text(licence)
    return repo


def _gate(repo: Path, exit_code: int, message: str = "") -> None:
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "check_image_licenses.py").write_text(
        "import sys\n"
        "assert sys.argv[1:3] == ['--root', " + repr(str(repo)) + "]\n"
        f"print({message!r}, file=sys.stderr)\n"
        "print('Image licence check passed: stub')\n"
        f"sys.exit({exit_code})\n"
    )


def _images(repo: Path) -> None:
    (repo / "images" / "runner").mkdir(parents=True)
    (repo / "images" / "runner" / "Dockerfile").write_text("FROM python:3.12\n")


PIN = {"ref": "v1.0.0", "commit": "0" * 40}


def test_plugins_that_build_no_images_pass_on_their_licences(tmp_path):
    _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later")
    _plugin(tmp_path, "plugin-b", "AGPL-3.0-or-later", "MIT")
    result = _run(tmp_path, {"plugin-a": PIN, "plugin-b": PIN})
    assert result.returncode == 0, result.stderr
    assert "plugin-b: AGPL-3.0-or-later, MIT; builds no images" in result.stdout


def test_a_missing_checkout_or_a_foreign_licence_fails(tmp_path):
    _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later", "GPL-2.0-only")
    result = _run(tmp_path, {"plugin-a": PIN, "plugin-missing": PIN})
    assert result.returncode == 1
    assert "plugin-a: LICENSES/GPL-2.0-only.txt is not a licence first-party code may use" in (
        result.stderr
    )
    assert "plugin-missing: not checked out" in result.stderr


def test_images_without_a_gate_fail_unless_allowed(tmp_path):
    repo = _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later")
    _images(repo)
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 1
    assert "builds images under images/ but has no scripts/check_image_licenses.py" in (
        result.stderr
    )

    allowed = _run(tmp_path, {"plugin-a": PIN}, "--allow-missing-gate", "plugin-a")
    assert allowed.returncode == 0, allowed.stderr
    assert "with no licence gate at its pinned ref" in allowed.stderr


def test_the_plugin_gate_runs_against_the_checkout(tmp_path):
    repo = _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later")
    _images(repo)
    _gate(repo, 1, "  - os 'foo' is not in images/.os-packages-allowed.txt")
    failed = _run(tmp_path, {"plugin-a": PIN})
    assert failed.returncode == 1
    assert "its image licence gate failed at the pinned ref" in failed.stderr
    assert "os 'foo' is not in" in failed.stderr

    _gate(repo, 0, "warning: image 'vendor/tool' is BUSL-1.1: operator's choice")
    passed = _run(tmp_path, {"plugin-a": PIN})
    assert passed.returncode == 0, passed.stderr
    assert "warning: plugin-a: image 'vendor/tool' is BUSL-1.1" in passed.stderr
    assert "plugin-a: AGPL-3.0-or-later; Image licence check passed: stub" in passed.stdout


def test_an_allowance_ends_when_its_pin_moves(tmp_path):
    """ALLOW_MISSING_GATE names a pinned ref; any other pin makes it stale."""
    pins = json.loads(PINS.read_text(encoding="utf-8"))
    for name in pins:
        _plugin(tmp_path, name, "AGPL-3.0-or-later")
    step = tmp_path / "hegemony-step-plugins"
    _images(step)
    _gate(step, 0)
    if "hegemony-step-plugins" not in _script_namespace()["ALLOW_MISSING_GATE"]:
        return  # The allowance is already gone: nothing to expire.
    moved = {name: dict(pin) for name, pin in pins.items()}
    moved["hegemony-step-plugins"]["ref"] = "v999.0.0"
    result = _run(tmp_path, moved)
    assert "ALLOW_MISSING_GATE in scripts/check-plugin-licenses.py is for" in result.stderr
    assert "but the pin is v999.0.0" in result.stderr


def _script_namespace() -> dict:
    namespace: dict = {"__file__": str(SCRIPT), "__name__": "check_plugin_licenses"}
    exec(compile(SCRIPT.read_text(encoding="utf-8"), str(SCRIPT), "exec"), namespace)
    return namespace


def test_every_allowance_names_a_pinned_repository():
    namespace = _script_namespace()
    pins = json.loads(PINS.read_text(encoding="utf-8"))
    assert set(namespace["ALLOW_MISSING_GATE"]) <= set(pins)
    assert set(namespace["TEMPLATE_HEADERS_AT_REF"]) <= set(pins)


# REUSE-IgnoreStart


def _conduct(repo: Path) -> None:
    (repo / "CODE_OF_CONDUCT.md").write_text(
        "<!--\nSPDX-License-Identifier: CC-BY-4.0\n-->\nContributor Covenant\n"
    )


def test_contributor_covenant_license_is_a_documentation_exception(tmp_path):
    repo = _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later", "CC-BY-4.0")
    _conduct(repo)
    (repo / "README.md").write_text("The Code of Conduct retains CC-BY-4.0.\n")
    passed = _run(tmp_path, {"plugin-a": PIN})
    assert passed.returncode == 0, passed.stderr
    (repo / "CODE_OF_CONDUCT.md").unlink()
    failed = _run(tmp_path, {"plugin-a": PIN})
    assert failed.returncode == 1
    assert "requires CODE_OF_CONDUCT.md" in failed.stderr


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("plugin.py", "# SPDX-License-Identifier: CC-BY-4.0\n"),
        ("plugin.py", "# SPDX-License-Identifier: AGPL-3.0-or-later AND CC-BY-4.0\n"),
        ("pyproject.toml", '[project]\nlicense = "CC-BY-4.0"\n'),
        ("pyproject.toml", '[project.license]\ntext = "CC-BY-4.0"\n'),
        (
            "REUSE.toml",
            'version = 1\n[[annotations]]\npath = "**"\nSPDX-License-Identifier = "CC-BY-4.0"\n',
        ),
    ],
)
def test_conduct_exception_cannot_relicense_plugin_code(tmp_path, path, content):
    repo = _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later", "CC-BY-4.0")
    _conduct(repo)
    (repo / path).write_text(content)
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 1
    assert f"plugin-a: {path}: CC-BY-4.0" in result.stderr


def test_conduct_license_does_not_replace_the_code_license(tmp_path):
    repo = _plugin(tmp_path, "plugin-a", "CC-BY-4.0")
    _conduct(repo)
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 1
    assert "no approved first-party code licence text" in result.stderr


def _third_party_test(repo: Path, path: str = "tests/integration/compose.yml") -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "# SPDX-FileCopyrightText: 2025 Upstream Ltd\n# SPDX-License-Identifier: Apache-2.0\n"
    )


def test_a_third_party_test_file_may_keep_its_licence(tmp_path):
    repo = _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later", "Apache-2.0")
    _third_party_test(repo)
    (repo / "LICENSING.md").write_text("tests/integration/compose.yml keeps Apache-2.0.\n")
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 0, result.stderr
    assert "plugin-a: AGPL-3.0-or-later, Apache-2.0; builds no images" in result.stdout


@pytest.mark.parametrize(
    ("reuse_toml", "pattern"),
    [
        ("REUSE.toml", "tests/fixtures/**"),
        ("tests/REUSE.toml", "fixtures/*.json"),
    ],
)
def test_a_test_licence_annotated_in_reuse_toml_passes(tmp_path, reuse_toml, pattern):
    repo = _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later", "Apache-2.0")
    (repo / "tests" / "fixtures").mkdir(parents=True)
    (repo / "tests" / "fixtures" / "data.json").write_text("{}\n")
    (repo / reuse_toml).write_text(
        f'version = 1\n[[annotations]]\npath = ["{pattern}"]\n'
        'SPDX-License-Identifier = "Apache-2.0"\n'
    )
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 0, result.stderr


def test_an_annotation_that_covers_no_file_does_not_count_as_use(tmp_path):
    repo = _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later", "Apache-2.0")
    (repo / "tests" / "fixtures").mkdir(parents=True)
    (repo / "tests" / "fixtures" / "data.json").write_text("{}\n")
    (repo / "REUSE.toml").write_text(
        'version = 1\n[[annotations]]\npath = ["tests/fixtures/*.yml"]\n'
        'SPDX-License-Identifier = "Apache-2.0"\n'
    )
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 1
    assert "LICENSES/Apache-2.0.txt is used by no third-party file under tests/" in (result.stderr)


def test_an_unused_test_licence_fails(tmp_path):
    _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later", "Apache-2.0")
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 1
    assert "LICENSES/Apache-2.0.txt is used by no third-party file under tests/" in (result.stderr)


@pytest.mark.parametrize(
    ("path", "content", "message"),
    [
        (
            "plugins/a/plugin.py",
            "# SPDX-License-Identifier: Apache-2.0\n",
            "plugins/a/plugin.py: Apache-2.0 is allowed only for third-party files under tests/",
        ),
        (
            "plugins/a/plugin.py",
            "# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0\n",
            "plugins/a/plugin.py: Apache-2.0 is allowed only for third-party files under tests/",
        ),
        (
            "plugins/a/tests/helper.py",
            "# SPDX-License-Identifier: Apache-2.0\n",
            "plugins/a/tests/helper.py: Apache-2.0 is allowed only",
        ),
        (
            "plugins/a/README.md",
            "<!-- SPDX-License-Identifier: Apache-2.0 -->\n",
            "plugins/a/README.md: Apache-2.0 is allowed only for third-party files under tests/",
        ),
        (
            "pyproject.toml",
            '[project]\nlicense = "Apache-2.0"\n',
            "pyproject.toml: Apache-2.0 is not a plugin package licence",
        ),
        (
            "REUSE.toml",
            'version = 1\n[[annotations]]\npath = "**"\nSPDX-License-Identifier = "Apache-2.0"\n',
            "REUSE.toml: an annotation for Apache-2.0 must cover only paths under tests/",
        ),
        (
            "tests/REUSE.toml",
            'version = 1\n[[annotations]]\npath = "../plugins/**"\nSPDX-License-Identifier = "Apache-2.0"\n',
            "tests/REUSE.toml: an annotation for Apache-2.0 must cover only paths under tests/",
        ),
        (
            "REUSE.toml",
            'version = 1\n[[annotations]]\npath = ["tests/**", "plugins/**"]\n'
            'SPDX-License-Identifier = "Apache-2.0"\n',
            "REUSE.toml: an annotation for Apache-2.0 must cover only paths under tests/",
        ),
    ],
)
def test_the_test_licence_cannot_reach_shipped_code(tmp_path, path, content, message):
    repo = _plugin(tmp_path, "plugin-a", "AGPL-3.0-or-later", "Apache-2.0")
    _third_party_test(repo)
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 1
    assert f"plugin-a: {message}" in result.stderr


def test_a_test_licence_does_not_replace_the_code_license(tmp_path):
    repo = _plugin(tmp_path, "plugin-a", "Apache-2.0")
    _third_party_test(repo)
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 1
    assert "no approved first-party code licence text" in result.stderr


STEPS = "hegemony-step-plugins"
GNMI = "plugins/steps_gnmi"
GNMI_SRC = f"{GNMI}/src/hegemony_steps_gnmi"
# Spelled in pieces so this file's own REUSE-Ignore region stays whole.
IGNORE_START, IGNORE_END = "REUSE-Ignore" + "Start", "REUSE-Ignore" + "End"
# The pinned ref, so an allowance keyed to it (TEMPLATE_HEADERS_AT_REF) holds.
STEPS_PIN = {**PIN, "ref": json.loads(PINS.read_text(encoding="utf-8"))[STEPS]["ref"]}


def _vendored_gnmi(siblings: Path, name: str = STEPS) -> Path:
    """A step-plugins tree laid out as 0.72.0 ships the gNMI protocol files."""
    repo = _plugin(siblings, name, "AGPL-3.0-or-later", "Apache-2.0")
    (repo / GNMI_SRC / "proto").mkdir(parents=True)
    (repo / GNMI / "pyproject.toml").write_text(
        '[project]\nlicense = "AGPL-3.0-or-later AND Apache-2.0"\n'
    )
    for proto in ("gnmi.proto", "gnmi_ext.proto"):
        (repo / GNMI_SRC / "proto" / proto).write_text("// Copyright Google Inc.\n")
    (repo / "REUSE.toml").write_text(
        "version = 1\n"
        + "".join(
            f'[[annotations]]\npath = "{GNMI_SRC}/proto/{proto}"\n'
            'SPDX-License-Identifier = "Apache-2.0"\n'
            for proto in ("gnmi.proto", "gnmi_ext.proto")
        )
    )
    (repo / GNMI_SRC / "_descriptors.py").write_text("# SPDX-License-Identifier: Apache-2.0\n")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "gen_gnmi_descriptors.py").write_text(
        "# SPDX-License-Identifier: AGPL-3.0-or-later\n"
        f"# {IGNORE_START}\n"
        "HEADER = '''\\\n# SPDX-License-Identifier: Apache-2.0\n'''\n"
        f"# {IGNORE_END}\n"
    )
    return repo


def test_a_listed_vendored_file_may_keep_its_licence_in_a_shipped_package(tmp_path):
    _vendored_gnmi(tmp_path)
    result = _run(tmp_path, {STEPS: STEPS_PIN})
    assert result.returncode == 0, result.stderr
    assert f"{STEPS}: AGPL-3.0-or-later, Apache-2.0; builds no images" in result.stdout


def test_the_vendored_list_is_per_repository(tmp_path):
    _vendored_gnmi(tmp_path, "plugin-a")
    result = _run(tmp_path, {"plugin-a": PIN})
    assert result.returncode == 1
    assert f"plugin-a: {GNMI}/pyproject.toml: Apache-2.0 is not a plugin package licence" in (
        result.stderr
    )
    assert f"plugin-a: {GNMI_SRC}/_descriptors.py: Apache-2.0 is allowed only" in result.stderr


@pytest.mark.parametrize(
    ("path", "content", "message"),
    [
        (
            f"{GNMI_SRC}/client.py",
            "# SPDX-License-Identifier: Apache-2.0\n",
            f"{GNMI_SRC}/client.py: Apache-2.0 is allowed only",
        ),
        (
            "plugins/steps_other/pyproject.toml",
            '[project]\nlicense = "AGPL-3.0-or-later AND Apache-2.0"\n',
            "plugins/steps_other/pyproject.toml: Apache-2.0 is not a plugin package licence",
        ),
        (
            "pyproject.toml",
            '[project]\nlicense = "Apache-2.0"\n',
            "pyproject.toml: Apache-2.0 is not a plugin package licence",
        ),
        (
            f"{GNMI}/pyproject.toml",
            '[project]\nlicense = "Apache-2.0"\n',
            f"{GNMI}/pyproject.toml: a package that ships vendored Apache-2.0 files must declare",
        ),
        (
            f"{GNMI}/pyproject.toml",
            '[project]\nlicense = "AGPL-3.0-or-later OR Apache-2.0"\n',
            f"{GNMI}/pyproject.toml: a package that ships vendored Apache-2.0 files must declare",
        ),
        (
            f"{GNMI}/REUSE.toml",
            'version = 1\n[[annotations]]\npath = "src/**"\nSPDX-License-Identifier = "Apache-2.0"\n',
            f"{GNMI}/REUSE.toml: an annotation for Apache-2.0 must cover only paths under tests/",
        ),
        (
            "scripts/gen_other.py",
            f"# {IGNORE_START}\n# {IGNORE_END}\n# SPDX-License-Identifier: Apache-2.0\n",
            "scripts/gen_other.py: Apache-2.0 is allowed only",
        ),
    ],
)
def test_the_vendored_list_reaches_only_the_files_it_names(tmp_path, path, content, message):
    repo = _vendored_gnmi(tmp_path)
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    result = _run(tmp_path, {STEPS: STEPS_PIN})
    assert result.returncode == 1
    assert f"{STEPS}: {message}" in result.stderr


def test_a_vendored_licence_without_its_text_fails(tmp_path):
    """Removing the licence text must not switch the vendored checks off."""
    repo = _vendored_gnmi(tmp_path)
    (repo / "LICENSES" / "Apache-2.0.txt").unlink()
    (repo / GNMI_SRC / "_descriptors.py").unlink()
    result = _run(tmp_path, {STEPS: STEPS_PIN})
    assert result.returncode == 1
    assert "VENDORED_FILES lists Apache-2.0 files, but LICENSES/Apache-2.0.txt is missing" in (
        result.stderr
    )
    assert f"{GNMI_SRC}/_descriptors.py: is listed in VENDORED_FILES" in result.stderr


def test_a_listed_vendored_file_that_is_gone_fails(tmp_path):
    repo = _vendored_gnmi(tmp_path)
    (repo / GNMI_SRC / "_descriptors.py").unlink()
    result = _run(tmp_path, {STEPS: STEPS_PIN})
    assert result.returncode == 1
    assert f"{GNMI_SRC}/_descriptors.py: is listed in VENDORED_FILES" in result.stderr


def test_a_template_header_is_allowed_only_at_its_pinned_ref(tmp_path):
    """TEMPLATE_HEADERS_AT_REF skips a template's tag only while the pin names that ref."""
    namespace = _script_namespace()
    if STEPS not in namespace["TEMPLATE_HEADERS_AT_REF"]:
        return  # The allowance is already gone: nothing to expire.
    ref, paths = namespace["TEMPLATE_HEADERS_AT_REF"][STEPS]
    repo = _vendored_gnmi(tmp_path)
    for path in paths:
        (repo / path).write_text(
            "# SPDX-License-Identifier: AGPL-3.0-or-later\n"
            "HEADER = '''\\\n# SPDX-License-Identifier: Apache-2.0\n'''\n"
        )
    at_ref = _run(tmp_path, {STEPS: {**PIN, "ref": ref}})
    assert at_ref.returncode == 0, at_ref.stderr

    moved = _run(tmp_path, {STEPS: {**PIN, "ref": "v999.0.0"}})
    assert moved.returncode == 1
    assert "TEMPLATE_HEADERS_AT_REF in scripts/check-plugin-licenses.py is for" in moved.stderr
    for path in paths:
        assert f"{STEPS}: {path}: Apache-2.0 is allowed only" in moved.stderr


# REUSE-IgnoreEnd
