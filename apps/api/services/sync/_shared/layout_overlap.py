# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from dataclasses import dataclass

from .errors import LayoutPathError


@dataclass(slots=True, frozen=True)
class LayoutOwnerPath:
    owner_id: str
    path: str
    is_dir: bool


def _split_path(path: str) -> list[str]:
    value = path.strip()
    if "\x00" in value:
        raise LayoutPathError("Path contains null byte")
    if "\\" in value:
        raise LayoutPathError("Backslashes are not allowed")

    if value == "/":
        return []

    if value.startswith("/"):
        raise LayoutPathError("Absolute owner paths are not allowed (except '/')")

    parts = [part for part in value.split("/") if part not in {"", "."}]
    if any(part == ".." for part in parts):
        raise LayoutPathError("Path traversal is not allowed")
    return parts


def normalize_owner_dir_path(path: str) -> str:
    parts = _split_path(path)
    if not parts:
        return "/"
    return "/".join(parts) + "/"


def normalize_owner_file_path(path: str) -> str:
    value = path.strip()
    if value.endswith("/"):
        raise LayoutPathError("File owner path must not end with '/'")
    parts = _split_path(value)
    if not parts:
        raise LayoutPathError("File owner path must not be root")
    return "/".join(parts)


def normalize_owner_path(record: LayoutOwnerPath) -> LayoutOwnerPath:
    normalized_path = (
        normalize_owner_dir_path(record.path)
        if record.is_dir
        else normalize_owner_file_path(record.path)
    )
    return LayoutOwnerPath(owner_id=record.owner_id, path=normalized_path, is_dir=record.is_dir)


def paths_overlap(left: LayoutOwnerPath, right: LayoutOwnerPath) -> bool:
    a = normalize_owner_path(left)
    b = normalize_owner_path(right)

    return paths_overlap_normalized(a, b)


def paths_overlap_normalized(left: LayoutOwnerPath, right: LayoutOwnerPath) -> bool:
    a = left
    b = right

    if a.is_dir and b.is_dir:
        if a.path == "/" or b.path == "/":
            return True
        return a.path.startswith(b.path) or b.path.startswith(a.path)

    if a.is_dir and not b.is_dir:
        if a.path == "/":
            return True
        return b.path.startswith(a.path)

    if not a.is_dir and b.is_dir:
        if b.path == "/":
            return True
        return a.path.startswith(b.path)

    return a.path == b.path


def find_overlaps(
    candidate: LayoutOwnerPath, owners: list[LayoutOwnerPath]
) -> list[LayoutOwnerPath]:
    normalized_candidate = normalize_owner_path(candidate)
    overlaps: list[LayoutOwnerPath] = []
    for owner in owners:
        normalized_owner = normalize_owner_path(owner)
        if normalized_owner.owner_id == normalized_candidate.owner_id:
            continue
        if paths_overlap_normalized(normalized_candidate, normalized_owner):
            overlaps.append(normalized_owner)
    return overlaps
