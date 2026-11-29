# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import pytest

from apps.api.services.sync._shared.errors import LayoutPathError
from apps.api.services.sync._shared.layout_overlap import (
    LayoutOwnerPath,
    find_overlaps,
    normalize_owner_dir_path,
    normalize_owner_file_path,
    paths_overlap,
)


def test_normalize_owner_dir_path_root_and_trailing() -> None:
    assert normalize_owner_dir_path("/") == "/"
    assert normalize_owner_dir_path(" configs/site1 ") == "configs/site1/"


def test_normalize_owner_dir_path_rejects_absolute_non_root() -> None:
    with pytest.raises(LayoutPathError):
        normalize_owner_dir_path("/configs/site1")


def test_normalize_owner_file_path_rejects_trailing_slash() -> None:
    with pytest.raises(LayoutPathError):
        normalize_owner_file_path("configs/site1/")


def test_normalize_owner_file_path_rejects_root() -> None:
    with pytest.raises(LayoutPathError):
        normalize_owner_file_path("/")


def test_normalize_owner_file_path_rejects_absolute_non_root() -> None:
    with pytest.raises(LayoutPathError):
        normalize_owner_file_path("/configs/site1/router.yaml")


def test_paths_overlap_for_dirs_by_prefix() -> None:
    assert paths_overlap(
        LayoutOwnerPath(owner_id="a", path="configs/", is_dir=True),
        LayoutOwnerPath(owner_id="b", path="configs/site1/", is_dir=True),
    )


def test_paths_overlap_for_dir_and_file_prefix() -> None:
    assert paths_overlap(
        LayoutOwnerPath(owner_id="a", path="configs/site1/", is_dir=True),
        LayoutOwnerPath(owner_id="b", path="configs/site1/router.yaml", is_dir=False),
    )


def test_paths_overlap_for_file_exact_only() -> None:
    assert paths_overlap(
        LayoutOwnerPath(owner_id="a", path="configs/site1/router.yaml", is_dir=False),
        LayoutOwnerPath(owner_id="b", path="configs/site1/router.yaml", is_dir=False),
    )
    assert not paths_overlap(
        LayoutOwnerPath(owner_id="a", path="configs/site1/router-a.yaml", is_dir=False),
        LayoutOwnerPath(owner_id="b", path="configs/site1/router-b.yaml", is_dir=False),
    )


def test_paths_overlap_allows_siblings() -> None:
    assert not paths_overlap(
        LayoutOwnerPath(owner_id="a", path="configs/site1/", is_dir=True),
        LayoutOwnerPath(owner_id="b", path="configs/site2/", is_dir=True),
    )


def test_find_overlaps_excludes_same_owner() -> None:
    candidate = LayoutOwnerPath(owner_id="owner-1", path="configs/site1/", is_dir=True)
    owners = [
        LayoutOwnerPath(owner_id="owner-1", path="configs/site1/router.yaml", is_dir=False),
        LayoutOwnerPath(owner_id="owner-2", path="configs/site1/router.yaml", is_dir=False),
        LayoutOwnerPath(owner_id="owner-3", path="configs/site2/router.yaml", is_dir=False),
    ]

    overlaps = find_overlaps(candidate, owners)
    assert [item.owner_id for item in overlaps] == ["owner-2"]
