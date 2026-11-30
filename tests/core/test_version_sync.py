# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Guard release metadata against runtime/API/UI version drift."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

from packaging.version import Version

from packages.core.settings import reset_settings
from packages.core.version import HEGEMONY_VERSION, __version__

REPO_ROOT = Path(__file__).resolve().parents[2]


def _read_json(relative_path: str) -> dict[str, Any]:
    return json.loads((REPO_ROOT / relative_path).read_text(encoding="utf-8"))


def _read_toml(relative_path: str) -> dict[str, Any]:
    return tomllib.loads((REPO_ROOT / relative_path).read_text(encoding="utf-8"))


def _uv_project_version() -> str:
    uv_lock = _read_toml("uv.lock")
    packages = uv_lock.get("package", [])
    for package in packages:
        if isinstance(package, dict) and package.get("name") == "hegemony":
            version = package.get("version")
            assert isinstance(version, str)
            return version

    raise AssertionError("uv.lock does not contain the hegemony package")


def test_release_metadata_versions_are_in_sync() -> None:
    """Package, runtime, OpenAPI, and UI versions all share one release value."""
    expected = __version__

    package_lock = _read_json("apps/ui/package-lock.json")

    assert expected == HEGEMONY_VERSION
    assert _read_toml("pyproject.toml")["project"]["version"] == expected
    # uv writes the version in its normalised Python form (PEP 440): a release
    # candidate 1.0.0-rc.1 is locked as 1.0.0rc1. Compare what it means.
    assert Version(_uv_project_version()) == Version(expected)
    assert _read_json("apps/api/openapi.json")["info"]["version"] == expected
    assert _read_json("apps/ui/package.json")["version"] == expected
    assert package_lock["version"] == expected
    assert package_lock["packages"][""]["version"] == expected


def test_fastapi_openapi_version_uses_core_version(monkeypatch) -> None:
    """The runtime FastAPI app and generated OpenAPI schema use the shared version."""
    monkeypatch.setenv("HEGEMONY_DATABASE_URL", "postgresql+asyncpg://x:x@localhost/x")
    monkeypatch.setenv("HEGEMONY_TEMPORAL_HOST", "localhost:7233")
    monkeypatch.setenv("HEGEMONY_AUTH_DISABLED", "true")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")

    reset_settings()

    from apps.api.main import app

    app.openapi_schema = None

    assert app.version == HEGEMONY_VERSION
    assert app.openapi()["info"]["version"] == HEGEMONY_VERSION


def test_lock_version_comparison_accepts_release_candidates() -> None:
    """semantic-release cuts 1.0.0-rc.1 from next; uv locks it as 1.0.0rc1."""
    assert Version("1.0.0rc1") == Version("1.0.0-rc.1")
    assert Version("1.0.0rc2") != Version("1.0.0-rc.1")
    assert Version("1.0.0") != Version("1.0.0-rc.1")
