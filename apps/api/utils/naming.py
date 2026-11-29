# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unique name generation for API-created entities."""

import random
import string
from datetime import UTC, datetime


def generate_unique_name(prefix: str = "item") -> str:
    """Generate a unique name with timestamp and random suffix.

    Format: <prefix>-YYYYMMDD-HHMMSS-XXXXXXXX

    The 8-char base-36 suffix (~2.8e12 values) keeps same-second collisions
    negligible; a 4-char suffix collided ~0.3% of the time when many names were
    minted within one second.

    Args:
        prefix: The prefix for the name (e.g., 'run', 'flow')

    Returns:
        A unique name string like 'run-20260131-143052-AB3C9XY2'
    """
    now = datetime.now(UTC)
    timestamp = now.strftime("%Y%m%d-%H%M%S")
    random_suffix = "".join(random.choices(string.ascii_uppercase + string.digits, k=8))
    return f"{prefix}-{timestamp}-{random_suffix}"
