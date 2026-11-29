#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Move one plugin pin to a release tag and refresh everything derived from it.

Thin entrypoint; the implementation lives in :mod:`scripts.release.bump`,
because a hyphenated filename is not importable and the tests exercise the
module directly. See that module for the steps and what is left for a human.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts.release.bump import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
