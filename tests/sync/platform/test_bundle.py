# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from apps.api.services.sync._shared.canonical import stable_hash
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.platform.manifest import (
    MANIFEST_SCHEMA_VERSION,
    ResourceFile,
    manifest_for_resources,
    normalize_relative_path,
    read_manifest,
    safe_join,
    write_bundle_files,
)


def _write_files(root: Path, file_map: dict[str, bytes]) -> None:
    for rel_path, content in file_map.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


@pytest.mark.parametrize("unsafe", ["/abs/path", "../traversal", "a/../../b", "a\\b", "\x00bad"])
def test_bundle_path_normalization_rejects_unsafe_paths(unsafe: str) -> None:
    with pytest.raises(PlatformSyncError) as excinfo:
        normalize_relative_path(unsafe)
    assert excinfo.value.code == "PATH_UNSAFE"


def test_bundle_safe_join_rejects_escape(tmp_path: Path) -> None:
    with pytest.raises(PlatformSyncError) as excinfo:
        safe_join(tmp_path, "../escape.yaml")
    assert excinfo.value.code == "PATH_UNSAFE"


def test_read_manifest_rejects_symlinked_manifest(tmp_path: Path) -> None:
    """The previous manifest comes from a branch others can push to; a link is refused."""
    base = tmp_path / "bundle"
    base.mkdir(parents=True)
    (tmp_path / "elsewhere.yaml").write_text(
        yaml.safe_dump(manifest_for_resources([]), sort_keys=True),
        encoding="utf-8",
    )
    (base / "manifest.yaml").symlink_to("../elsewhere.yaml")

    with pytest.raises(PlatformSyncError) as excinfo:
        read_manifest(tmp_path, "bundle")
    assert excinfo.value.code == "PATH_UNSAFE"


def test_read_manifest_returns_none_when_the_bundle_has_none(tmp_path: Path) -> None:
    assert read_manifest(tmp_path, "bundle") is None


_ALIAS_CHAIN = "a0: &a0 [x, x]\n" + "".join(
    f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}, *a{i - 1}, *a{i - 1}]\n" for i in range(1, 12)
)


@pytest.mark.parametrize("content", ["- not\n- a mapping\n", "files: [unclosed\n", _ALIAS_CHAIN])
def test_read_manifest_rejects_a_manifest_that_is_not_a_yaml_mapping(
    tmp_path: Path, content: str
) -> None:
    base = tmp_path / "bundle"
    base.mkdir(parents=True)
    (base / "manifest.yaml").write_text(content, encoding="utf-8")

    with pytest.raises(PlatformSyncError) as excinfo:
        read_manifest(tmp_path, "bundle")
    assert excinfo.value.code == "BUNDLE_INVALID"


def test_manifest_bundle_hash_changes_when_payload_changes_with_same_resource_set() -> None:
    resources_v1 = [
        ResourceFile(
            family="variable",
            natural_key="VAR1",
            relative_path="variables/var1.yaml",
            payload={"name": "VAR1", "value": {"v": 1}},
        )
    ]
    resources_v2 = [
        ResourceFile(
            family="variable",
            natural_key="VAR1",
            relative_path="variables/var1.yaml",
            payload={"name": "VAR1", "value": {"v": 2}},
        )
    ]

    manifest_v1 = manifest_for_resources(resources_v1)
    manifest_v2 = manifest_for_resources(resources_v2)

    assert manifest_v1["files"][0]["path"] == manifest_v2["files"][0]["path"]
    assert manifest_v1["bundle_hash"] != manifest_v2["bundle_hash"]


def test_written_bundle_reads_back_its_manifest(tmp_path: Path) -> None:
    """The manifest an export writes is the one the next export reads its paths from."""
    payload = {"name": "VAR1", "value": "ok"}
    resources = [
        ResourceFile(
            family="variable",
            natural_key="VAR1",
            relative_path="variables/var1.yaml",
            payload=payload,
        )
    ]

    file_map = write_bundle_files("bundle/", resources)
    assert set(file_map) == {"bundle/variables/var1.yaml", "bundle/manifest.yaml"}
    _write_files(tmp_path, file_map)

    manifest = read_manifest(tmp_path, "bundle")

    assert manifest is not None
    assert manifest["schema_version"] == MANIFEST_SCHEMA_VERSION
    assert manifest["files"] == [
        {
            "path": "variables/var1.yaml",
            "family": "variable",
            "natural_key": "VAR1",
            "sha256": stable_hash(payload),
        }
    ]
    assert manifest["bundle_hash"] == stable_hash(manifest["files"])
    assert yaml.safe_load((tmp_path / "bundle/variables/var1.yaml").read_text()) == payload


def test_write_bundle_files_rejects_a_resource_path_that_escapes_the_bundle() -> None:
    resource = ResourceFile(
        family="variable",
        natural_key="VAR1",
        relative_path="../../outside.yaml",
        payload={"name": "VAR1", "value": "ok"},
    )

    with pytest.raises(PlatformSyncError) as excinfo:
        write_bundle_files("bundle", [resource])
    assert excinfo.value.code == "PATH_UNSAFE"
