# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The check that every pinned plugin dependency has a wheel for the images' Python.

uv is replaced by a fake that knows which requirements have wheels, so these
tests need neither the network nor real plugin checkouts.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.release import wheels
from scripts.release.pins import Pin, ReleaseTrainError

SHA = "a" * 40
PIN = Pin(repo="hegemony-secret-plugins", ref="v0.3.8", commit=SHA)


class FakeUv:
    """Answer ``uv export`` with a lock and ``uv pip compile`` from a wheel list."""

    def __init__(self, locked: list[str], no_wheel: set[str]) -> None:
        self.locked = locked
        self.no_wheel = no_wheel
        self.compiles: list[tuple[list[str], list[str]]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["uv", "export"]:
            out = "".join(f"{line}\n" for line in self.locked)
            return subprocess.CompletedProcess(argv, 0, "-e ./plugins/x\n" + out, "")
        assert argv[:3] == ["uv", "pip", "compile"]
        lines = str(kwargs["input"]).split()
        self.compiles.append((argv, lines))
        missing = [line for line in lines if line.split("==")[0] in self.no_wheel]
        if missing:
            return subprocess.CompletedProcess(argv, 1, "", f"{missing[0]} has no usable wheels")
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture(autouse=True)
def _at_the_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wheels, "git_head", lambda root: SHA)


def test_passes_when_every_dependency_has_a_wheel(tmp_path: Path) -> None:
    uv = FakeUv(["pydantic==2.13.4", "hvac==2.4.0"], set())
    assert wheels.check([PIN], tmp_path, "3.14", uv, exceptions={}) == []
    ((argv, lines),) = uv.compiles
    assert lines == ["pydantic==2.13.4", "hvac==2.4.0"], "workspace members are not checked"
    for flag in ["--no-deps", "--no-config"]:
        assert flag in argv
    assert "--output-file" not in argv, "uv would replace the output file by renaming over it"
    assert argv[argv.index("--only-binary") + 1] == ":all:"
    assert argv[argv.index("--python-version") + 1] == "3.14"
    assert argv[argv.index("--python-platform") + 1] == wheels.PLATFORM


def test_fails_on_a_dependency_without_a_wheel(tmp_path: Path) -> None:
    uv = FakeUv(["pydantic==2.13.4", "onepassword-sdk==0.4.0"], {"onepassword-sdk"})
    (problem,) = wheels.check([PIN], tmp_path, "3.14", uv, exceptions={})
    assert "hegemony-secret-plugins (v0.3.8)" in problem
    assert "no wheel for Python 3.14" in problem
    assert "onepassword-sdk==0.4.0 has no usable wheels" in problem


def test_an_exception_skips_the_dependency_while_it_still_lacks_a_wheel(tmp_path: Path) -> None:
    uv = FakeUv(["pydantic==2.13.4", "Onepassword_SDK==0.4.0"], {"Onepassword_SDK"})
    exceptions = {("hegemony-secret-plugins", "onepassword-sdk"): "documented way round"}
    assert wheels.check([PIN], tmp_path, "3.14", uv, exceptions=exceptions) == []


def test_an_exception_that_is_no_longer_needed_fails(tmp_path: Path) -> None:
    exceptions = {("hegemony-secret-plugins", "onepassword-sdk"): "documented way round"}
    uv = FakeUv(["onepassword-sdk==0.6.0"], set())
    (problem,) = wheels.check([PIN], tmp_path, "3.14", uv, exceptions=exceptions)
    assert "now has a wheel for Python 3.14; remove its exception" in problem
    uv = FakeUv(["pydantic==2.13.4"], set())
    (problem,) = wheels.check([PIN], tmp_path, "3.14", uv, exceptions=exceptions)
    assert "no longer depends on; remove it" in problem
    other = {("hegemony-gone-plugins", "x"): "why"}
    (problem,) = wheels.check([PIN], tmp_path, "3.14", FakeUv([], set()), exceptions=other)
    assert "no such repository is pinned" in problem


def test_every_conditional_pin_of_an_exception_is_checked(tmp_path: Path) -> None:
    """uv picks the line whose marker applies; dropping one could hide the active pin."""
    exceptions = {("hegemony-secret-plugins", "onepassword-sdk"): "documented way round"}
    locked = [
        "onepassword-sdk==0.5.0 ; python_full_version >= '3.12'",
        "onepassword-sdk==0.4.0 ; python_full_version < '3.12'",
    ]
    uv = FakeUv(locked, {"onepassword-sdk"})
    assert wheels.check([PIN], tmp_path, "3.14", uv, exceptions=exceptions) == []
    (_, lines) = uv.compiles[-1]
    assert lines == [part for line in locked for part in line.split()]


def test_an_index_failure_does_not_keep_an_exception(tmp_path: Path) -> None:
    """Only a confirmed missing wheel keeps an exception; any other uv failure is reported."""
    exceptions = {("hegemony-secret-plugins", "onepassword-sdk"): "documented way round"}

    class Unreachable(FakeUv):
        def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "onepassword-sdk" in str(kwargs.get("input", "")):
                return subprocess.CompletedProcess(argv, 2, "", "error: Failed to fetch: timed out")
            return super().__call__(argv, **kwargs)

    uv = Unreachable(["pydantic==2.13.4", "onepassword-sdk==0.5.0"], set())
    (problem,) = wheels.check([PIN], tmp_path, "3.14", uv, exceptions=exceptions)
    assert "could not check the exception for onepassword-sdk" in problem
    assert "timed out" in problem


def test_a_checkout_off_the_pin_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wheels, "git_head", lambda root: "b" * 40)
    uv = FakeUv(["pydantic==2.13.4"], set())
    (problem,) = wheels.check([PIN], tmp_path, "3.14", uv, exceptions={})
    assert "not the pinned aaaaaaaaaaaa" in problem and "task siblings:checkout" in problem
    assert uv.compiles == []


def test_image_python_reads_the_plugin_loading_images(tmp_path: Path) -> None:
    for relative in wheels.DOCKERFILES:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("FROM golang:1.25 AS build\nFROM python:3.14-slim@sha256:abc\n")
    assert wheels.image_python(tmp_path) == "3.14"
    (tmp_path / wheels.DOCKERFILES[2]).write_text("FROM python:3.13-slim\n")
    with pytest.raises(ReleaseTrainError, match="disagree"):
        wheels.image_python(tmp_path)
    (tmp_path / wheels.DOCKERFILES[2]).write_text("FROM debian:trixie\n")
    with pytest.raises(ReleaseTrainError, match="no 'FROM python"):
        wheels.image_python(tmp_path)


def test_the_repository_s_images_agree_on_one_python() -> None:
    major, minor = wheels.image_python().split(".")
    assert major.isdigit() and minor.isdigit()
