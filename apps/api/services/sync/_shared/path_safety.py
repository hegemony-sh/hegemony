# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from pathlib import Path

from .errors import UnsafePathError


def normalize_relative_path(path: str) -> str:
    value = path.strip()
    if not value:
        raise UnsafePathError("Path is empty")
    if "\\" in value:
        raise UnsafePathError("Backslashes are not allowed in bundle paths")
    if value.startswith("/"):
        raise UnsafePathError("Absolute paths are not allowed")
    if "\x00" in value:
        raise UnsafePathError("Path contains null byte")

    parts = [part for part in value.split("/") if part not in {"", "."}]
    if any(part == ".." for part in parts):
        raise UnsafePathError("Path traversal is not allowed")

    normalized = "/".join(parts)
    if not normalized:
        raise UnsafePathError("Path is empty")
    return normalized


def safe_join(root: Path, relative_path: str) -> Path:
    normalized = normalize_relative_path(relative_path)
    candidate = root.joinpath(normalized)
    # Every component, not just the last: a symlinked *ancestor* pointing back
    # inside the root still resolves to a path that passes the containment
    # check below, so `a/link/main` would reach whatever `a/link` points at.
    # Walking down from the root also covers components that do not exist yet.
    partial = root
    for part in Path(normalized).parts:
        partial = partial / part
        ensure_not_symlink(partial)
    resolved = candidate.resolve()
    root_resolved = root.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise UnsafePathError("Resolved path escapes base path")
    return resolved


def ensure_not_symlink(path: Path) -> None:
    """Raise if ``path`` is a symlink, a dangling one included; a missing path passes.

    One look, not "does it exist" and then "what is it": the Git cache replaces
    trees while other requests resolve paths in them.
    """
    if path.is_symlink():
        raise UnsafePathError(f"Symlink path is not allowed: {path.name}")
