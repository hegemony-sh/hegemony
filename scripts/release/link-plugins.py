#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Install the sibling plugin checkouts into ``.venv``, editable.

Thin entrypoint; the implementation lives in :mod:`scripts.release.plugin_link`,
because a hyphenated filename is not importable and the tests exercise the
module directly.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts.release.plugin_link import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
