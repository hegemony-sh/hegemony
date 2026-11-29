#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Regenerate the generated reference docs under ``docs/reference/``.

Thin entrypoint; the implementation lives in :mod:`scripts.docs_gen.cli` so
tests can import it. See ``docs/development/documentation-system.md``.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts.docs_gen.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
