# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that discards expired resumable file uploads.

An upload no chunk reached for ``HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS`` is
abandoned: its multipart upload is aborted in the object store, so its parts
stop taking space, and its row goes. A finished upload's row only records
which file it stored; it goes after the same time. An upload whose store
cannot be reached stays for the next pass.

Each pass also sweeps every repository's staging prefix for multipart uploads
older than the expiry that no row names: an upload whose row was never saved
(the database failed as it started) and whose abort failed then. Nothing is
committed here; the maintenance runner commits the pass.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ....models import FileRepository, FileUpload
from ...s3_client import abort_multipart_upload, list_multipart_uploads
from ...storage.connections import resolve_repository_connection
from .. import JobResult

logger = logging.getLogger(__name__)

#: Uploads handled per pass; the rest wait for the next one.
BATCH_SIZE = 200
#: Staged multipart uploads read from the store per request.
PAGE_SIZE = 1000


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Abort and delete expired unfinished uploads; delete old finished ones."""
    from ....routers.file_uploads import discard_staging_object, discard_upload_parts

    # The columns are timestamptz: compare with an aware UTC time.
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    hours = get_settings().file_upload_expiry_hours
    rows = (
        await db.execute(
            select(FileUpload, FileRepository)
            .join(FileRepository, FileRepository.id == FileUpload.file_repository_id)
            .where(
                or_(
                    FileUpload.completed_at.is_(None) & (FileUpload.expires_at < now),
                    FileUpload.completed_at < now - timedelta(hours=hours),
                )
            )
            .order_by(FileUpload.expires_at.asc())
            .limit(BATCH_SIZE)
            # A PATCH holding an upload's row is renewing it: skip it. A
            # PATCH that comes after waits, then finds the upload gone.
            .with_for_update(of=FileUpload, skip_locked=True)
        )
    ).all()
    discarded = 0
    kept = 0
    for upload, file_repository in rows:
        try:
            conn = await resolve_repository_connection(db, file_repository)
            if upload.completed_at is None:
                await discard_upload_parts(file_repository, upload, conn)
            else:
                # Its staging object was deleted when it finished, unless the
                # store refused then.
                await discard_staging_object(file_repository, upload, conn)
        except Exception as exc:
            # Kept for the next pass: its parts are still in the store. Moved
            # to the back of the queue (still expired), so uploads behind it
            # are not starved by one that keeps failing.
            logger.warning(
                "Expired file upload not discarded",
                extra={
                    "action": "file_upload_expiry",
                    "upload_id": str(upload.id),
                    "file_repository_id": str(file_repository.id),
                    "error_type": type(exc).__name__,
                },
            )
            upload.expires_at = now
            kept += 1
            continue
        if upload.completed_at is None:
            discarded += 1
        await db.delete(upload)
    untracked = await _abort_untracked(db, now - timedelta(hours=hours))
    return JobResult(
        scanned=len(rows),
        affected=len(rows) - kept + untracked,
        notes={
            "expiry_hours": hours,
            "unfinished_discarded": discarded,
            "kept": kept,
            "untracked_aborted": untracked,
        },
    )


async def _abort_untracked(db: AsyncSession, before: datetime) -> int:
    """Abort staged multipart uploads started before *before* that no row names.

    Every repository's staging prefix is read to its end, a page at a time, so
    an untracked upload is reached however many others come before it; only
    the aborts are limited (BATCH_SIZE a pass).
    """
    from ....routers.file_uploads import staging_prefix

    aborted = 0
    for file_repository in (await db.execute(select(FileRepository))).scalars().all():
        if aborted >= BATCH_SIZE:
            break
        try:
            conn = await resolve_repository_connection(db, file_repository)
            after: tuple[str, str] | None = None
            while aborted < BATCH_SIZE:
                page, after = await asyncio.to_thread(
                    list_multipart_uploads,
                    file_repository.bucket,
                    staging_prefix(file_repository.prefix),
                    conn=conn,
                    after=after,
                    page_size=PAGE_SIZE,
                )
                aborted += await _abort_page(db, file_repository, page, before, conn, aborted)
                if after is None:
                    break
        except Exception as exc:
            # Tried again on the next pass.
            logger.warning(
                "Staged uploads not swept",
                extra={
                    "action": "file_upload_expiry",
                    "file_repository_id": str(file_repository.id),
                    "error_type": type(exc).__name__,
                },
            )
    return aborted


async def _abort_page(
    db: AsyncSession,
    file_repository: FileRepository,
    page: list[dict[str, Any]],
    before: datetime,
    conn: Any,
    aborted: int,
) -> int:
    """Abort the page's stale uploads no row names; how many were aborted."""
    stale = [item for item in page if item["Initiated"] < before]
    if not stale:
        return 0
    # Any repository's row counts: two repositories may share a bucket and
    # prefix, and one's sweep must not abort the other's upload.
    known = set(
        (
            await db.execute(
                select(FileUpload.multipart_upload_id).where(
                    FileUpload.multipart_upload_id.in_([item["UploadId"] for item in stale])
                )
            )
        ).scalars()
    )
    done = 0
    for item in stale:
        if aborted + done >= BATCH_SIZE:
            break
        if item["UploadId"] in known:
            continue
        # A refused abort is skipped; the next pass tries it again.
        if await asyncio.to_thread(
            abort_multipart_upload,
            file_repository.bucket,
            item["Key"],
            item["UploadId"],
            conn=conn,
        ):
            done += 1
    return done
