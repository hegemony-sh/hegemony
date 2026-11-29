# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Reading request bodies with a size limit."""

import asyncio
from typing import BinaryIO

from fastapi import HTTPException, Request

#: Bytes gathered before a spooled body is written out, so the disk write
#: (in a worker thread) happens per mebibyte, not per network chunk.
_SPOOL_WRITE_BYTES = 1024 * 1024


def _too_large(max_bytes: int, detail: str | None) -> HTTPException:
    return HTTPException(
        status_code=413, detail=detail or f"Payload too large (max {max_bytes} bytes)"
    )


def _declared_length(request: Request) -> int | None:
    content_length = request.headers.get("content-length")
    if content_length is None:
        return None
    try:
        return int(content_length)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid Content-Length header") from None


async def read_bounded_body(
    request: Request, max_bytes: int, *, detail: str | None = None
) -> bytes:
    """The request body, or 413 once it passes ``max_bytes``.

    A declared Content-Length is checked first; a chunked body is refused as
    soon as it grows past the limit, not after it was buffered whole.
    ``detail`` replaces the default 413 message.
    """

    def too_large() -> HTTPException:
        return _too_large(max_bytes, detail)

    declared = _declared_length(request)
    if declared is not None and declared > max_bytes:
        raise too_large()

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise too_large()
        chunks.append(chunk)
    return b"".join(chunks)


async def spool_bounded_body(
    request: Request, max_bytes: int, target: BinaryIO, *, detail: str | None = None
) -> int:
    """Write the request body to ``target`` and return its size, or 413 past ``max_bytes``.

    For bodies too large to hold in memory (an image archive): the body goes
    to the file as it arrives, the size checked on the way exactly as
    :func:`read_bounded_body` does, and the disk writes run in a worker
    thread. The caller owns ``target`` and removes it when this raises.
    """
    declared = _declared_length(request)
    if declared is not None and declared > max_bytes:
        raise _too_large(max_bytes, detail)

    total = 0
    pending: list[bytes] = []
    pending_bytes = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise _too_large(max_bytes, detail)
        pending.append(chunk)
        pending_bytes += len(chunk)
        if pending_bytes >= _SPOOL_WRITE_BYTES:
            await asyncio.to_thread(target.write, b"".join(pending))
            pending, pending_bytes = [], 0
    if pending:
        await asyncio.to_thread(target.write, b"".join(pending))
    await asyncio.to_thread(target.flush)
    return total
