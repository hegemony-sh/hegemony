#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Check every pinned plugin dependency has a wheel for the images' Python.

Thin entrypoint; the implementation lives in :mod:`scripts.release.wheels`,
because a hyphenated filename is not importable and the tests exercise the
module directly.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts.release.wheels import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
