#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Build ``hegemony-release.json`` (``build``) or gate the pins offline (``--check``).

Thin entrypoint; the implementation lives in :mod:`scripts.release.manifest`,
because a hyphenated filename is not importable and the tests exercise the
module directly. See that module for the modes and the checks each performs.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts.release.manifest import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
