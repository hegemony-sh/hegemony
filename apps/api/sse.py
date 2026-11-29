# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared helpers for Server-Sent Events endpoints."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

SSE_MEDIA_TYPE = "text/event-stream"
SSE_RESPONSE_SCHEMA: dict[str, Any] = {
    "description": "Successful Response",
    "content": {
        SSE_MEDIA_TYPE: {
            "schema": {
                "type": "string",
            }
        }
    },
}
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def format_sse_event(event: str, data: Any) -> str:
    """Serialize an SSE event payload."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def utc_now_iso() -> str:
    """Return a valid ISO 8601 UTC timestamp."""
    return datetime.now(UTC).isoformat()


def heartbeat_sse_event() -> str:
    """Build a heartbeat event payload."""
    return format_sse_event("heartbeat", {"ts": utc_now_iso()})


def stream_error_sse_event(message: str, *, detail: str | None = None) -> str:
    """Build a retryable stream error event payload."""
    payload: dict[str, Any] = {"message": message}
    if detail:
        payload["detail"] = detail
    return format_sse_event("stream_error", payload)
