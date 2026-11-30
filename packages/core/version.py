# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared runtime version metadata for Hegemony.

``__version__`` is the release number. scripts/bump-version.sh rewrites the
line on every release, so keep it in this exact form.

The commit and build date are not known to the source tree: the image build
stamps them into the environment (``HEGEMONY_BUILD_COMMIT`` and
``HEGEMONY_BUILD_DATE``, see deploy/compose/Dockerfile.*). They describe the
image, not the deployment, so they are not settings and are not in
packages/core/settings.py. A process started outside such an image (tests, a
local ``uv run``) reports them as ``unknown``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

__version__ = "1.0.0-rc.24"
HEGEMONY_VERSION = __version__

UNKNOWN = "unknown"
BUILD_COMMIT_ENV = "HEGEMONY_BUILD_COMMIT"
BUILD_DATE_ENV = "HEGEMONY_BUILD_DATE"


@dataclass(frozen=True)
class BuildInfo:
    """Which release and which build of it this process runs."""

    version: str
    commit: str
    build_date: str

    def log_fields(self) -> dict[str, str]:
        """Structured-log fields that name this build, for a process's start-up line."""
        return {
            "hegemony_version": self.version,
            "build_commit": self.commit,
            "build_date": self.build_date,
        }


def _build_value(name: str) -> str:
    value = os.environ.get(name, "").strip()  # noqa: TID251 - build metadata baked into the image, not a setting
    return value or UNKNOWN


def get_build_info() -> BuildInfo:
    """The version of this process, with the commit and date its image was built from."""
    return BuildInfo(
        version=HEGEMONY_VERSION,
        commit=_build_value(BUILD_COMMIT_ENV),
        build_date=_build_value(BUILD_DATE_ENV),
    )
