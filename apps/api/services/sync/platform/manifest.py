# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Writing a bundle's files, and the manifest that describes them.

An export reads the previous manifest in the branch to find the files it no
longer writes. That manifest comes from a branch others can push to, so every
path is normalized and joined under the bundle root, and symlinks are refused -
a bundle must not be able to make the platform read or write outside it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .._shared.canonical import canonical_yaml_bytes, stable_hash
from .._shared.errors import UnsafePathError
from .._shared.path_safety import (
    ensure_not_symlink as _cx_ensure_not_symlink,
    normalize_relative_path as _cx_normalize_relative_path,
    safe_join as _cx_safe_join,
)
from .._shared.yaml_safe import YamlLimitError, load_bounded
from .errors import PlatformSyncError

MANIFEST_SCHEMA_VERSION = 1
MAX_MANIFEST_BYTES = 8 * 1024 * 1024


@dataclass(slots=True)
class ResourceFile:
    """One record's file in a bundle: its family, natural key, path, and payload."""

    family: str
    natural_key: str
    relative_path: str
    payload: dict[str, Any]


def _platform_path_error(exc: UnsafePathError) -> PlatformSyncError:
    return PlatformSyncError("PATH_UNSAFE", str(exc))


def normalize_relative_path(path: str) -> str:
    """Normalize a bundle-relative path, collapsing empty and ``.`` segments.

    Raises:
        PlatformSyncError: ``PATH_UNSAFE`` for an empty, absolute, or
            traversing path, or one containing backslashes or null bytes.
    """
    try:
        return _cx_normalize_relative_path(path)
    except UnsafePathError as exc:
        raise _platform_path_error(exc) from exc


def safe_join(root: Path, relative_path: str) -> Path:
    """Join a normalized ``relative_path`` under ``root``, resolved.

    Raises:
        PlatformSyncError: ``PATH_UNSAFE`` when the path is invalid, is a
            symlink, or resolves outside ``root``.
    """
    try:
        return _cx_safe_join(root, relative_path)
    except UnsafePathError as exc:
        raise _platform_path_error(exc) from exc


def manifest_for_resources(resources: list[ResourceFile]) -> dict[str, Any]:
    """Build the manifest mapping for ``resources``.

    File entries are sorted by relative path and carry each payload's stable
    hash; the manifest itself carries ``schema_version`` and a ``bundle_hash``
    over the file entries, so any change to the set is detectable.
    """
    files: list[dict[str, str]] = []
    for resource in sorted(resources, key=lambda item: item.relative_path):
        payload_sha = stable_hash(resource.payload)
        files.append(
            {
                "path": resource.relative_path,
                "family": resource.family,
                "natural_key": resource.natural_key,
                "sha256": payload_sha,
            }
        )
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "files": files,
        "bundle_hash": stable_hash(files),
    }


def read_manifest(workdir: Path, base_path: str) -> dict[str, Any] | None:
    """Read ``manifest.yaml`` under ``base_path`` inside ``workdir``.

    Returns:
        The manifest mapping, or ``None`` when no manifest file exists.

    Raises:
        PlatformSyncError: ``BUNDLE_INVALID`` when the file cannot be read or
            is not a YAML mapping; ``PATH_UNSAFE`` for an unsafe path or a
            symlinked manifest.
    """
    manifest_path = safe_join(workdir, f"{normalize_relative_path(base_path)}/manifest.yaml")
    try:
        if not manifest_path.exists():
            return None
        _ensure_not_symlink(manifest_path)
        if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                f"Manifest file is larger than {MAX_MANIFEST_BYTES} bytes",
            )
        raw = load_bounded(manifest_path.read_text(encoding="utf-8"), max_bytes=MAX_MANIFEST_BYTES)
    except (OSError, UnicodeDecodeError, YamlLimitError, yaml.YAMLError) as exc:
        raise PlatformSyncError(
            "BUNDLE_INVALID",
            f"Manifest file could not be read: {manifest_path.name}",
        ) from exc
    if not isinstance(raw, dict):
        raise PlatformSyncError("BUNDLE_INVALID", "Manifest must be a mapping")
    return raw


def write_bundle_files(
    base_path: str,
    resources: list[ResourceFile],
) -> dict[str, bytes]:
    """Render ``resources`` and their manifest as canonical YAML bytes.

    Returns:
        Bundle-relative file paths (under ``base_path``, including
        ``manifest.yaml``) mapped to the bytes to write there.
    """
    normalized_base = normalize_relative_path(base_path)
    file_map: dict[str, bytes] = {}
    for resource in resources:
        rel = normalize_relative_path(f"{normalized_base}/{resource.relative_path}")
        file_map[rel] = canonical_yaml_bytes(resource.payload)
    manifest = manifest_for_resources(resources)
    file_map[f"{normalized_base}/manifest.yaml"] = canonical_yaml_bytes(manifest)
    return file_map


def _ensure_not_symlink(path: Path) -> None:
    try:
        _cx_ensure_not_symlink(path)
    except UnsafePathError as exc:
        raise _platform_path_error(exc) from exc
