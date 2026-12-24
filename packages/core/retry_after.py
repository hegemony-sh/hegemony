# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ``Retry-After`` header (RFC 9110, section 10.2.3): writing it and reading it."""

from __future__ import annotations

import email.utils
import math
import time
from collections.abc import Mapping
from datetime import UTC
from typing import Any

#: The longest wait a caller sits out. Asked for more, it gives up instead of
#: retrying early: a request sent before the server allows one is refused again.
MAX_RETRY_AFTER_SECONDS = 30.0

#: A year. No more is ever reported, so that any wait fits a ``timedelta``.
_LONGEST_WAIT_SECONDS = 365 * 86400.0


def retry_after_headers(seconds: float) -> dict[str, str]:
    """The header asking a caller to wait ``seconds``, rounded up to at least one."""
    return {"Retry-After": str(max(1, math.ceil(seconds)))}


def parse_retry_after(value: str | None) -> float | None:
    """Seconds a ``Retry-After`` value (seconds or an HTTP date) asks for; None if unusable."""
    text = (value or "").strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(text)
        except (OverflowError, TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = when.timestamp() - time.time()
    if math.isnan(seconds):
        return None
    return min(max(seconds, 0.0), _LONGEST_WAIT_SECONDS)


def rate_limit_wait(response: Any) -> float | None:
    """Seconds an HTTP 429 ``response`` asks to wait; None for other answers or no header."""
    if getattr(response, "status_code", None) != 429:
        return None
    headers: Mapping[str, str] = getattr(response, "headers", None) or {}
    return parse_retry_after(headers.get("Retry-After"))
