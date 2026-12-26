# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from pathlib import Path

import pytest

from apps.api.services.sync._shared import path_safety
from apps.api.services.sync._shared.canonical import (
    canonical_json,
    canonical_yaml_bytes,
    stable_hash,
)
from apps.api.services.sync._shared.errors import UnsafePathError
from apps.api.services.sync._shared.path_safety import (
    normalize_relative_path,
    safe_join,
)


@pytest.mark.parametrize(
    "unsafe",
    ["", " ", "/abs/path", "../traversal", "a/../../b", "a\\b", "\x00bad"],
)
def test_normalize_relative_path_rejects_unsafe_inputs(unsafe: str) -> None:
    with pytest.raises(UnsafePathError):
        normalize_relative_path(unsafe)


def test_normalize_relative_path_collapses_dots() -> None:
    assert normalize_relative_path("./a//b/./c.yaml") == "a/b/c.yaml"


def test_safe_join_rejects_escape(tmp_path: Path) -> None:
    with pytest.raises(UnsafePathError):
        safe_join(tmp_path, "../escape.yaml")


def test_safe_join_accepts_a_path_removed_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Git cache replaces an entry's tree while other requests resolve its path."""
    entry = tmp_path / "entry"
    entry.mkdir()
    ensure_not_symlink = path_safety.ensure_not_symlink

    def removed_then_checked(path: Path) -> None:
        if path == entry:
            entry.rmdir()
        ensure_not_symlink(path)

    monkeypatch.setattr(path_safety, "ensure_not_symlink", removed_then_checked)
    assert safe_join(tmp_path, "entry") == tmp_path.resolve() / "entry"
    assert not entry.exists()


def test_safe_join_rejects_a_dangling_symlink(tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to(tmp_path / "missing")

    with pytest.raises(UnsafePathError, match="Symlink"):
        safe_join(tmp_path, "link/file.yaml")


def test_safe_join_rejects_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real.yaml"
    real.write_text("k: v\n", encoding="utf-8")
    link = tmp_path / "link.yaml"
    link.symlink_to(real)

    with pytest.raises(UnsafePathError):
        safe_join(tmp_path, "link.yaml")


def test_canonical_yaml_bytes_always_ends_with_newline() -> None:
    rendered = canonical_yaml_bytes({"b": 2, "a": 1}).decode("utf-8")
    assert rendered.endswith("\n")


def test_stable_hash_is_key_order_independent() -> None:
    left = {"a": 1, "b": {"x": 2, "y": 3}}
    right = {"b": {"y": 3, "x": 2}, "a": 1}
    assert canonical_json(left) == canonical_json(right)
    assert stable_hash(left) == stable_hash(right)
